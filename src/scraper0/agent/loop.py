"""The agent's loop: claim → run → complete/fail, one job at a time (spec/local-runner.md "The agent", P2.2, P2.8).

A heartbeat thread posts `progress` while a job runs; when it reads `cancel: true` the loop stops at its next
checkpoint and reports `cancelled`. No AI is called here or anywhere in the agent.

What leaves the machine (P2.1): every job gets its own `Redactor` (the profile's session cookie values for the job's
site as exact values, from `browser.cookie_secrets` when the browser has it). The job's result, its failure message
and evidence, and its progress messages pass through it here; `AgentClient` makes a second, generic pass at the
door; and every stderr line passes the job's redactor (inside a job) and `GENERIC` (`emit`).

Phase 3 (P3.8): a plan job's page budget (`budget.page_loads`) reaches `run_plan`; every `complete` and `fail` of a
plan job reports `usage`; a failure whose RenderError carries the output gathered before a stop sends it as
`partial` (redacted with the job's redactor, `Redactor.output`); a safety stop prints its message as a hint; and
`agent_job_done` names the page loads.

Phase 5 (P5.6, P5.10): a plan job of kind `site_write` goes to `_handle_write`: `_handle_plan` plus the commit
handshake as the run's `on_commit` (on the browser thread, which waits for the answer while the heartbeat thread
keeps beating; the click happens only after `commit: true`), `committed` and the evidence `capture` (P5.9) on its
`fail`, the capture on a dry run's `complete`, and a cancel seen after the commit click is not reported as
`cancelled`: the run's real end is. `agent_job_done` names `committed`."""
from __future__ import annotations

import inspect
import sys
import threading
import time

import httpx

from scraper0.agent.browser import NEEDS_LOGIN, RenderError, printable
from scraper0.agent.client import AgentAuthError, AgentClient, AgentError, JobGone
from scraper0.agent.evidence import scrub_capture
from scraper0.agent.plans import (check_plan_job, has_collect, is_write_job, to_partial_wire, to_plan_wire, usage_of,
                                  write_of)
from scraper0.agent.wire import to_wire
from scraper0.core.redact import GENERIC, Redactor

BACKOFF_START_S = 1.0
BACKOFF_MAX_S = 30.0
LONG_POLL_S = 25.0
REPORT_TRIES = 4                  # a result or a failure report is tried this many times over a transient error
REPORT_RETRY_S = 1.0              # the wait before the second try; doubled before each later one
PLAN_TIMEOUT_S = 90.0             # a plan job's own limit when its options do not say (A54)
MAX_NOTES = 50                    # step notes of a plan waiting to be posted; older ones are dropped
# a result the agent could build but not turn into JSON or send (a browser bug, not the page): a fixed message, so
# nothing of the result (which may hold page content) is in the failure report
UNSENDABLE = "the agent could not encode the job's result to send it; update the agent"
# P3.5's stops: their message (written by the runner) is printed as a hint, as runner_needs_login's is
STOP_HINT_CODES = ("runner_session_missing", "site_rate_limited", "site_captcha", "site_checkpoint", "site_http_error",
                   "page_budget")
NOT_CONFIRMED = "the server did not confirm the commit step; nothing was clicked"
SESSION_MISSING = ("{site_id}: the runner's Chrome profile has no session for this site, so nothing was opened. Stop "
                   "the runner and run: uv run scraper0 agent login {site_id}")


def emit(event: str, _red=None, **fields) -> None:
    """One line per event on stderr. Never the token, a header value or page content; every field passes the job's
    redactor (`_red`, inside a job) and `core.redact.GENERIC` (rule 5 covers the `url=` fields)."""
    parts = [event]
    for k, v in fields.items():
        if v is None:
            continue
        text = printable(v)
        if _red is not None:
            text = _red.text(text) or ""
        parts.append(f"{k}={GENERIC.text(text) or ''}")
    print(" ".join(parts), file=sys.stderr, flush=True)


def say(message: str, red=None) -> None:
    """A hint line on stderr (not an event), redacted like `emit`."""
    text = printable(message)
    if red is not None:
        text = red.text(text) or ""
    print(GENERIC.text(text) or "", file=sys.stderr, flush=True)


def cookie_secrets(browser, url: str | None) -> list[str]:
    """The profile's session cookie values for `url`'s site (rule 4 of P2.1), when the browser can read them
    (`cookie_secrets` is optional: a fake browser without it → none). In memory only: never sent or logged."""
    fn = getattr(browser, "cookie_secrets", None)
    if not callable(fn) or not isinstance(url, str) or not url:
        return []
    try:
        return [str(v) for v in (fn(url) or []) if v]
    except Exception:  # noqa: BLE001 — no cookie values: the generic rules still apply
        return []


def _clipped(e: BaseException, red, n: int = 300) -> str:
    """An unexpected exception as a job error message: redacted with the job's redactor first, then cut."""
    return printable(red.text(f"{type(e).__name__}: {e}") or "")[:n]


class _Heartbeat:
    """Posts `progress` every `interval_s` on its own thread while a job runs, and remembers what it was told.
    A plan's step notes (`note`) are posted by this thread too, as soon as they come: the browser thread that
    reports them never waits on the network."""
    def __init__(self, client: AgentClient, job_id: str, interval_s: float, red=None):
        self.client, self.job_id, self.interval_s = client, job_id, max(0.05, float(interval_s))
        self.red = red
        self.cancel = False
        self.gone = False
        self.auth_error: AgentAuthError | None = None
        self.beats = 0
        self._notes: list[tuple[str, dict]] = []
        self._notes_lock = threading.Lock()
        self._wake = threading.Event()
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._run, name="agent-heartbeat", daemon=True)

    def start(self) -> None:
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        self._wake.set()
        if self._thread.is_alive():
            self._thread.join(timeout=15)

    def note(self, message, data=None) -> bool:
        """A plan's progress callback (browser thread): queue the note, redacted with the job's redactor, for the
        heartbeat thread to post. → whether the run should stop (cancelled, or the job is gone)."""
        red = self.red or GENERIC
        try:
            text = (red.text(printable(message)) or "") if message is not None else None
            payload = red.value(dict(data)) if isinstance(data, dict) and data else None
        except Exception:  # noqa: BLE001 — a note is never worth a failed plan
            text, payload = None, None
        if text or payload:
            with self._notes_lock:
                self._notes.append((text, payload))
                del self._notes[:-MAX_NOTES]
            self._wake.set()
        return self.should_stop()

    def should_stop(self) -> bool:
        """Whether the running job must stop: the server cancelled it, the job is gone (expired, reassigned) or
        the token was rejected. Set by this thread at each beat (every `interval_s`); read by the plan engine on the
        browser thread at its every check, so a run stops within a beat even when it emits no note (P3.7)."""
        return self.cancel or self.gone or self.auth_error is not None

    def flush(self) -> None:
        """Post the notes still waiting, from the calling thread: before the job's report, which ends the job."""
        with self._notes_lock:
            notes, self._notes = self._notes, []
        for message, data in notes:
            if not self._send(message, data):
                return

    def _send(self, message=None, data=None) -> bool:
        """One progress call → False when the thread must stop (token rejected, job gone)."""
        try:
            if self.client.progress(self.job_id, message=message, data=data):
                self.cancel = True
            self.beats += 1
        except AgentAuthError as e:
            self.auth_error = e
            return False
        except JobGone:
            self.gone = True
            return False
        except Exception:  # noqa: BLE001 — a network error: the next beat tries again
            pass
        return True

    def _run(self) -> None:
        next_beat = time.monotonic() + self.interval_s
        while not self._stop.is_set():
            self._wake.wait(max(0.0, next_beat - time.monotonic()))
            self._wake.clear()
            if self._stop.is_set():
                return
            with self._notes_lock:
                notes, self._notes = self._notes, []
            for message, data in notes:
                if not self._send(message, data):
                    return
            if notes:
                next_beat = time.monotonic() + self.interval_s
            elif time.monotonic() >= next_beat:
                if not self._send():
                    return
                next_beat = time.monotonic() + self.interval_s


def _takes(fn, name: str) -> bool:
    """Whether `fn` has a parameter called `name` by that name (not just **kwargs): an older browser is not handed
    an argument it does not know."""
    try:
        param = inspect.signature(fn).parameters.get(name)
    except (TypeError, ValueError):
        return False
    return param is not None and param.kind in (param.POSITIONAL_OR_KEYWORD, param.KEYWORD_ONLY)


def _transient(e: Exception) -> bool:
    """A network error, or the server failing (5xx, or an answer that is not scraper0's): worth another try.
    Never a rejected token or a job that is gone."""
    if isinstance(e, (AgentAuthError, JobGone)):
        return False
    if isinstance(e, AgentError):
        return e.status >= 500 or e.code == "bad_response"
    return isinstance(e, (httpx.TransportError, OSError))


def _report(call, *args, **kwargs) -> None:
    """Send a result or a failure, retrying a transient error a few times with backoff: a finished job should not
    be lost to one dropped connection or one 503."""
    for attempt in range(1, REPORT_TRIES + 1):
        try:
            call(*args, **kwargs)
            return
        except Exception as e:  # noqa: BLE001 — re-raised unless it is transient and tries are left
            if attempt == REPORT_TRIES or not _transient(e):
                raise
            time.sleep(REPORT_RETRY_S * 2 ** (attempt - 1))


def _ms(t0: float) -> int:
    return int((time.monotonic() - t0) * 1000)


def _where(job: dict) -> dict:
    """What a job's log lines name: the URL of a render, the site and action of a plan."""
    if job.get("type") == "plan":
        return {"site": job.get("site_id"), "action": job.get("action")}
    return {"url": (job.get("input") or {}).get("url") if isinstance(job.get("input"), dict) else None}


def _fail(client: AgentClient, job: dict, t0: float, code: str, message: str, step: str | None = None,
          evidence: dict | None = None, red=None, usage: dict | None = None, partial: dict | None = None,
          committed: bool | None = None, capture: dict | None = None) -> None:
    """Report a failure, its message and evidence redacted with the job's redactor (the client adds GENERIC).
    `usage` (four counters) and `partial` ({"output"}, already redacted by `to_partial_wire`) go with it when
    given. A plan job that failed before any browser was touched reports zero usage (nothing was opened).
    A write job's failure says `committed` (P5.6) and carries its `capture` (P5.9), redacted again here with the
    job's redactor and naming the failure as reported; when the server refuses the body as too large, the
    partial output and then the capture are left out, so the failure itself still lands."""
    red = red or GENERIC
    message = red.text(printable(message)) or ""
    evidence = red.value(evidence) if isinstance(evidence, dict) else None
    step = red.text(printable(step)) if step is not None else None
    kwargs: dict = {}
    if usage is not None:
        kwargs["usage"] = usage_of(usage)
    if partial is not None:
        kwargs["partial"] = partial
    if committed is not None:
        kwargs["committed"] = bool(committed)
    if capture is not None:
        cap = scrub_capture(capture, red, step=step, code=code, message=message)
        if cap is not None:
            kwargs["capture"] = cap
    while True:
        try:
            _report(client.fail, job["id"], code, message, step=step, evidence=evidence, duration_ms=_ms(t0),
                    **kwargs)
            break
        except AgentError as e:
            if e.status != 413 or isinstance(e, (AgentAuthError, JobGone)):
                raise
            dropped = next((k for k in ("partial", "capture") if k in kwargs), None)
            if dropped is None:
                raise
            kwargs.pop(dropped)       # the server's size limit: the failure itself must still land
    loads = kwargs["usage"]["page_loads"] if "usage" in kwargs else None
    emit("agent_job_done", red, job=job["id"], **_where(job), ms=_ms(t0), page_loads=loads, committed=committed,
         error_code=code)


def _timeout_of(job: dict, default: float) -> float:
    try:
        timeout_s = float((job.get("options") or {}).get("timeout_s") or default)
        if job.get("deadline_s"):
            timeout_s = min(timeout_s, float(job["deadline_s"]))
        return timeout_s
    except (TypeError, ValueError, AttributeError):
        return default


def _start(client: AgentClient, job: dict, message: str, red) -> bool:
    """The first progress call after a claim → whether the job was cancelled before it started. A missed beat (a
    network error, a server error) is not a lost job: the job runs anyway."""
    try:
        return client.progress(job["id"], message=red.text(printable(message)))
    except (AgentAuthError, JobGone):
        raise
    except (httpx.HTTPError, AgentError, OSError) as e:
        emit("agent_retry", error=getattr(e, "code", None) or type(e).__name__, at="progress", job=job["id"])
        return False


def _handle(client: AgentClient, browser, job: dict, heartbeat_s: float) -> None:
    t0 = time.monotonic()
    job_id = job["id"]
    kind = job.get("type")
    url = _where(job).get("url")
    secrets = cookie_secrets(browser, url) if kind == "render" else []   # before the URL is logged
    emit("agent_claimed", Redactor(secrets), job=job_id, type=kind, **_where(job))
    if kind == "render":
        return _handle_render(client, browser, job, heartbeat_s, t0, secrets)
    if kind == "plan" and is_write_job(job):
        return _handle_write(client, browser, job, heartbeat_s, t0)
    if kind == "plan":
        return _handle_plan(client, browser, job, heartbeat_s, t0)
    return _fail(client, job, t0, "unsupported_job",
                 f"this agent does not know the job type {printable(str(kind)[:40])!r}; update the agent")


def _run_job(client: AgentClient, job: dict, t0: float, heartbeat_s: float, red, run, done_fields,
             extra: dict | None = None):
    """The part render and plan jobs share: the heartbeat, `run(hb)` → (wire, error, red), the checkpoints and the
    report. `done_fields(wire)` → the agent_job_done fields of a success. `extra` (a plan job's) is filled by `run`
    with the run's `usage` and `partial`, reported with the job's `complete` or `fail`."""
    job_id = job["id"]
    extra = extra if extra is not None else {}

    write = "committed" in extra                # a write job (P5.10): its reports say whether it clicked

    def committed() -> bool:
        return bool(extra.get("committed"))

    def report_kwargs() -> dict:
        kw = {}
        if extra.get("usage") is not None:
            kw["usage"] = extra["usage"]
        if extra.get("partial") is not None:
            kw["partial"] = extra["partial"]
        if write:
            kw["committed"] = committed()
            if extra.get("capture") is not None:
                kw["capture"] = extra["capture"]
        return kw
    failed_code = "plan_failed" if job.get("type") == "plan" else "render_failed"
    hb = _Heartbeat(client, job_id, heartbeat_s, red)
    hb.start()                        # beats until the report is in: a slow upload of a large result is not a lost runner
    try:
        try:
            wire, error, red = run(hb)
        except (AgentAuthError, JobGone):
            raise
        except Exception:  # noqa: BLE001 — building the wire form failed: the job still gets an answer
            wire, error = None, RenderError(failed_code, UNSENDABLE, step="result")
        except KeyboardInterrupt:
            hb.stop()
            try:
                client.fail(job_id, failed_code, "the agent was stopped while the job was running",
                            duration_ms=_ms(t0), **({"committed": committed()} if write else {}))
            except Exception:  # noqa: BLE001 — best effort on the way out
                pass
            raise

        hb.flush()
        # what the heartbeat learned while the job ran; a beat that fails after the report below is not news
        if hb.auth_error is not None:
            raise hb.auth_error
        if hb.gone:
            raise JobGone(409, "job_not_running", "the job ended while it was running")
        if error is not None and write and getattr(error, "committed", False):
            extra["committed"] = True             # the browser saw the click start (the handshake's flag aside)
        cancelled = (hb.cancel and not (write and committed())) or (error is not None and error.code == "cancelled")
        if cancelled:                             # checkpoint 2: cancelled while running (a write: before its click)
            what = "the page was rendering" if job.get("type") == "render" else "the plan was running"
            return _fail(client, job, t0, "cancelled", f"the job was cancelled while {what}", red=red,
                         **report_kwargs())
        if error is not None:
            step = error.step
            if step is None and job.get("type") == "render":
                step = {"job_timeout": "render", "url_blocked": "goto", "render_failed": "goto",
                        "off_site_redirect": "goto"}.get(error.code)
            message = error.message
            site_id = printable(job.get("site_id") or "this site")
            if error.code == "runner_needs_login":
                message = NEEDS_LOGIN.format(site_id=site_id)
                say(message, red)
            elif error.code == "runner_session_missing":
                # the safety guard's own message already says what to run (core/safety.py): print it once
                if message and "scraper0 agent login" in message:
                    say(message, red)
                else:
                    say(f"{message} {SESSION_MISSING.format(site_id=site_id)}" if message else
                        SESSION_MISSING.format(site_id=site_id), red)
            elif error.code in STOP_HINT_CODES:
                say(message, red)
            return _fail(client, job, t0, error.code, message, step=step, evidence=error.evidence, red=red,
                         **report_kwargs())
        usage_kw = {"usage": extra["usage"]} if extra.get("usage") is not None else {}
        done_kw = {"committed": committed()} if write else {}
        complete_kw = dict(usage_kw)
        if write and extra.get("capture") is not None:          # a dry run's evidence (P5.9)
            cap = scrub_capture(extra["capture"], red, code="dry_run")
            if cap is not None:
                complete_kw["capture"] = cap
        try:
            try:
                _report(client.complete, job_id, wire, _ms(t0), **complete_kw)
            except AgentError as e:
                if e.status != 413 or "capture" not in complete_kw or isinstance(e, (AgentAuthError, JobGone)):
                    raise
                _report(client.complete, job_id, wire, _ms(t0), **usage_kw)     # the result without its capture
        except (AgentAuthError, JobGone):
            raise
        except AgentError as e:
            if e.status == 413:       # the server's hard limit: say so, or the job would wait for runner_lost
                return _fail(client, job, t0, "result_too_large", "the server refused the result as too large",
                             red=red, **usage_kw, **done_kw)
            emit("agent_job_done", red, job=job_id, **_where(job), ms=_ms(t0), error_code=e.code)   # invalid_result
            return None
        except (httpx.HTTPError, OSError):
            raise                     # the network: run_forever retries with backoff
        except Exception:  # noqa: BLE001 — the result would not encode (bytes, a non-number count): say so
            return _fail(client, job, t0, failed_code, UNSENDABLE, step="result", red=red, **usage_kw, **done_kw)
        loads = extra["usage"]["page_loads"] if extra.get("usage") is not None else None
        emit("agent_job_done", red, job=job_id, **_where(job), **done_fields(wire), page_loads=loads, **done_kw,
             ms=_ms(t0))
        return None
    finally:
        hb.stop()


def _handle_render(client: AgentClient, browser, job: dict, heartbeat_s: float, t0: float, secrets: list[str]) -> None:
    url = _where(job).get("url")
    options = job.get("options") if isinstance(job.get("options"), dict) else {}
    if not isinstance(url, str) or not url:
        return _fail(client, job, t0, "render_failed", "the job has no input.url", step="input")
    timeout_s = _timeout_of(job, 75.0)
    red = Redactor(secrets)
    if _start(client, job, f"rendering {url}", red):                  # checkpoint 1: cancelled before it started
        return _fail(client, job, t0, "cancelled", "the job was cancelled before the page was opened", red=red)

    def run(hb):
        try:
            result = browser.render(url, timeout_s=timeout_s, block_resources=bool(options.get("block_resources", True)))
        except RenderError as e:
            result, error = None, e
        except KeyboardInterrupt:
            raise
        except Exception as e:  # noqa: BLE001 — a job must always get an answer
            result, error = None, e
        after = Redactor([*secrets, *cookie_secrets(browser, url)])     # and the cookies the page set meanwhile
        if result is None and not isinstance(error, RenderError):     # redacted by the job's redactor, then cut
            error = RenderError("render_failed", _clipped(error, after), {"url": printable(url)})
        if result is None:
            return None, error, after
        try:
            return to_wire(result, after), None, after
        except RenderError as e:
            return None, e, after

    return _run_job(client, job, t0, heartbeat_s, red, run,
                    lambda wire: {"html_chars": len(wire["html"]), "calls": len(wire["requests"])})


def budget_of(job: dict) -> int | None:
    """The job's page budget (`budget.page_loads`, P3.6) → a non-negative int, or None when the job has none (a job
    queued by a Phase 2 server). Raises RenderError("invalid_plan") when it is there but is not such a number."""
    budget = job.get("budget")
    if budget is None:
        return None
    n = budget.get("page_loads") if isinstance(budget, dict) else None
    if not isinstance(n, int) or isinstance(n, bool) or n < 0:
        raise RenderError("invalid_plan", "the job's page budget is not a non-negative whole number")
    return n


def _handle_write(client: AgentClient, browser, job: dict, heartbeat_s: float, t0: float) -> None:
    """A local write (P5.10): `_handle_plan` with the commit handshake, `committed` and the evidence capture."""
    return _handle_plan(client, browser, job, heartbeat_s, t0, write_job=True)


def _handle_plan(client: AgentClient, browser, job: dict, heartbeat_s: float, t0: float,
                 write_job: bool = False) -> None:
    nothing = usage_of({})                                            # before a browser is touched: zero page loads
    no_click = {"committed": False} if write_job else {}
    try:
        plan, data, base_url = check_plan_job(job)                    # before any browser is touched
        budget = budget_of(job)
        dry_run = write_of(job)["dry_run"] if write_job else False
    except RenderError as e:
        return _fail(client, job, t0, e.code, e.message, step=e.step, usage=nothing, **no_click)
    if not callable(getattr(browser, "run_plan", None)):
        return _fail(client, job, t0, "unsupported_job", "this browser cannot run plans; update the agent",
                     usage=nothing, **no_click)
    if write_job and not _takes(browser.run_plan, "write"):
        return _fail(client, job, t0, "unsupported_job", "this browser cannot run writes; update the agent",
                     usage=nothing, **no_click)
    timeout_s = _timeout_of(job, PLAN_TIMEOUT_S)
    collect = has_collect(plan)
    secrets = cookie_secrets(browser, base_url)
    red = Redactor(secrets)
    if _start(client, job, f"running {job.get('action') or 'the plan'} on {base_url}", red):
        return _fail(client, job, t0, "cancelled", "the job was cancelled before the plan started", red=red,
                     usage=nothing, **no_click)
    extra: dict = dict(no_click)

    def run(hb):
        kwargs = {"budget": budget} if budget is not None else {}     # a browser of Phase 2 takes no budget
        if _takes(browser.run_plan, "should_stop"):                   # P3.7: a cancel needs no note to stop the run
            kwargs["should_stop"] = hb.should_stop
        if write_job:
            kwargs["write"] = {"dry_run": dry_run, "on_commit": _handshake(client, job["id"], hb, extra, dry_run)}
        try:
            result = browser.run_plan(plan, data, base_url, timeout_s=timeout_s, progress=hb.note, **kwargs)
        except RenderError as e:
            result, error = None, e
        except KeyboardInterrupt:
            raise
        except Exception as e:  # noqa: BLE001 — a job must always get an answer
            result, error = None, e
        after = Redactor([*secrets, *cookie_secrets(browser, base_url)])   # and the cookies set during the run
        if result is None and _is_stop(error):                        # a runner stop a browser let through as is
            error = RenderError(error.code, error.message, getattr(error, "evidence", None),
                                step=getattr(error, "step", None), partial=getattr(error, "partial", None))
        if result is None and not isinstance(error, RenderError):     # redacted by the job's redactor, then cut
            error = RenderError("plan_failed", _clipped(error, after), {"url": base_url})
        if result is None:
            if isinstance(getattr(error, "usage", None), dict) and error.usage:    # none known: no report
                extra["usage"] = usage_of(error.usage)
            if write_job and isinstance(getattr(error, "capture", None), dict):
                extra["capture"] = error.capture                      # redacted again by _fail with `after`
            try:
                extra["partial"] = to_partial_wire(getattr(error, "partial", None), after, collect)
            except Exception:  # noqa: BLE001 — a partial that cannot be built is left out, the failure still goes
                extra["partial"] = None
            return None, error, after
        if isinstance(getattr(result, "usage", None), dict) and result.usage:  # none known: no report (no refund)
            extra["usage"] = usage_of(result.usage)
        if not getattr(result, "collect", False) and collect:
            result.collect = True                                     # the 6 MB limit follows the plan, not the browser
        if write_job and dry_run and isinstance(getattr(result, "capture", None), dict):
            extra["capture"] = result.capture
        try:
            return to_plan_wire(result, after), None, after
        except RenderError as e:
            return None, e, after

    return _run_job(client, job, t0, heartbeat_s, red, run,
                    lambda wire: {"session": wire.get("session"), "calls": len(wire.get("calls") or [])}, extra)


def _is_stop(e) -> bool:
    """Whether `e` is the plan engine's LocalStop (a runner code and its message), without importing the engine
    for jobs that never run it."""
    return (type(e).__name__ == "LocalStop" and isinstance(getattr(e, "code", None), str)
            and isinstance(getattr(e, "message", None), str))


def _handshake(client: AgentClient, job_id: str, hb: _Heartbeat, extra: dict, dry_run: bool):
    """The run's `on_commit` (P5.6): called on the browser thread after the commit target was found and the latch
    checked, right before the click. Returns only when the server answered `commit: true` (then the click may
    happen, and every later report says `committed: true`); otherwise it raises the plan engine's LocalStop and
    nothing is clicked: `cancelled` when the server cancelled the job, `commit_unconfirmed` when no confirmation
    came (refused, unanswered after 3 tries within 10 s, or a dry run, which never asks). A rejected token or a job
    that is gone is handed to the heartbeat, so the loop drops the job as for any other call."""
    from scraper0.core.action_plans import LocalStop

    def on_commit() -> None:
        if dry_run:                                  # never: a dry run stops before its commit step
            raise LocalStop("commit_unconfirmed", NOT_CONFIRMED)
        try:
            answer = client.commit_answer(job_id)
        except AgentAuthError as e:
            hb.auth_error = e
            raise LocalStop("commit_unconfirmed", NOT_CONFIRMED) from None
        except JobGone:
            hb.gone = True
            raise LocalStop("commit_unconfirmed", NOT_CONFIRMED) from None
        except Exception as e:  # noqa: BLE001 — refused (a 4xx) or broken: nothing is clicked
            emit("agent_retry", error=getattr(e, "code", None) or type(e).__name__, at="commit", job=job_id)
            answer = None
        if answer is not None and answer.get("commit") is True:
            extra["committed"] = True                # from here on the outcome is the server's to reconcile
            return
        if answer is not None and answer.get("cancel") is True:
            hb.cancel = True
            raise LocalStop("cancelled", "the job was cancelled at the commit step; nothing was clicked")
        raise LocalStop("commit_unconfirmed", NOT_CONFIRMED)
    return on_commit


def run_once(client: AgentClient, browser, wait_s: float = 0, heartbeat_s: float = 10.0) -> str | None:
    """Claim at most one job and run it to its report. → the job id handled, or None when there was nothing to
    claim. `browser` is anything with `render(url, timeout_s, block_resources) -> RenderResult` and, for plan jobs,
    `run_plan(plan, input, base_url, timeout_s, progress) -> PlanRun`; `cookie_secrets(url)` is optional.
    Raises AgentAuthError (stop), and network or server errors (the caller retries)."""
    job = client.claim(wait_s)
    if job is None:
        return None
    try:
        _handle(client, browser, job, heartbeat_s)
    except JobGone as e:
        emit("agent_job_dropped", job=job.get("id"), reason=e.code)
    return job.get("id")


def run_forever(client: AgentClient, browser, poll_s: float = 3.0, long_poll: bool = False, once: bool = False,
                stop: threading.Event | None = None, heartbeat_s: float = 10.0) -> None:
    """Poll until `stop` is set (or one job was handled, with `once`). Network and server errors are retried with
    backoff (1 s → 30 s); only AgentAuthError ends the loop."""
    stop = stop or threading.Event()
    backoff = BACKOFF_START_S
    while not stop.is_set():
        t0 = time.monotonic()
        try:
            job_id = run_once(client, browser, wait_s=LONG_POLL_S if long_poll else 0, heartbeat_s=heartbeat_s)
        except AgentAuthError:
            raise
        except (httpx.HTTPError, AgentError, OSError) as e:
            emit("agent_retry", error=getattr(e, "code", None) or type(e).__name__, in_s=f"{backoff:g}")
            stop.wait(backoff)
            backoff = min(backoff * 2, BACKOFF_MAX_S)
            continue
        backoff = BACKOFF_START_S
        if job_id is not None:
            if once:
                return
            continue                                  # look for the next job at once
        stop.wait(max(0.0, poll_s - (time.monotonic() - t0)))
