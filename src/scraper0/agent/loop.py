"""The agent's loop: claim → run → complete/fail, one job at a time (spec/local-runner.md "The agent").

A heartbeat thread posts `progress` while a job runs; when it reads `cancel: true` the loop stops at its next
checkpoint and reports `cancelled`. No AI is called here or anywhere in the agent."""
from __future__ import annotations

import sys
import threading
import time

import httpx

from scraper0.agent.browser import RenderError, printable
from scraper0.agent.client import AgentAuthError, AgentClient, AgentError, JobGone
from scraper0.agent.wire import to_wire

BACKOFF_START_S = 1.0
BACKOFF_MAX_S = 30.0
LONG_POLL_S = 25.0
REPORT_TRIES = 4                  # a result or a failure report is tried this many times over a transient error
REPORT_RETRY_S = 1.0              # the wait before the second try; doubled before each later one


def emit(event: str, **fields) -> None:
    """One line per event on stderr. Never the token, a header value or page content."""
    parts = [event] + [f"{k}={printable(v)}" for k, v in fields.items() if v is not None]
    print(" ".join(parts), file=sys.stderr, flush=True)


class _Heartbeat:
    """Posts `progress` every `interval_s` on its own thread while a job runs, and remembers what it was told."""
    def __init__(self, client: AgentClient, job_id: str, interval_s: float):
        self.client, self.job_id, self.interval_s = client, job_id, max(0.05, float(interval_s))
        self.cancel = False
        self.gone = False
        self.auth_error: AgentAuthError | None = None
        self.beats = 0
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._run, name="agent-heartbeat", daemon=True)

    def start(self) -> None:
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        if self._thread.is_alive():
            self._thread.join(timeout=15)

    def _run(self) -> None:
        while not self._stop.wait(self.interval_s):
            try:
                if self.client.progress(self.job_id):
                    self.cancel = True
                self.beats += 1
            except AgentAuthError as e:
                self.auth_error = e
                return
            except JobGone:
                self.gone = True
                return
            except Exception:  # noqa: BLE001 — a network error: the next beat tries again
                pass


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


def _fail(client: AgentClient, job: dict, t0: float, code: str, message: str, step: str | None = None,
          evidence: dict | None = None) -> None:
    _report(client.fail, job["id"], code, message, step=step, evidence=evidence, duration_ms=_ms(t0))
    emit("agent_job_done", job=job["id"], url=(job.get("input") or {}).get("url"), ms=_ms(t0), error_code=code)


def _handle(client: AgentClient, browser, job: dict, heartbeat_s: float) -> None:
    t0 = time.monotonic()
    job_id = job["id"]
    url = (job.get("input") or {}).get("url")
    options = job.get("options") or {}
    emit("agent_claimed", job=job_id, type=job.get("type"), url=url)
    if job.get("type") != "render":
        return _fail(client, job, t0, "unsupported_job",
                     f"this agent does not know the job type {printable(str(job.get('type'))[:40])!r}; "
                     "update the agent")
    if not isinstance(url, str) or not url:
        return _fail(client, job, t0, "render_failed", "the job has no input.url", step="input")
    try:
        timeout_s = float(options.get("timeout_s") or 75)
        if job.get("deadline_s"):
            timeout_s = min(timeout_s, float(job["deadline_s"]))
    except (TypeError, ValueError):
        timeout_s = 75.0
    try:
        cancelled = client.progress(job_id, message=f"rendering {printable(url)}")
    except (AgentAuthError, JobGone):
        raise
    except (httpx.HTTPError, AgentError, OSError) as e:               # a missed beat, not a lost job: render anyway
        emit("agent_retry", error=getattr(e, "code", None) or type(e).__name__, at="progress", job=job_id)
        cancelled = False
    if cancelled:                                                     # checkpoint 1: cancelled before it started
        return _fail(client, job, t0, "cancelled", "the job was cancelled before the page was opened")

    hb = _Heartbeat(client, job_id, heartbeat_s)
    hb.start()                        # beats until the report is in: a slow upload of a large result is not a lost runner
    try:
        wire, error = None, None
        try:
            result = browser.render(url, timeout_s=timeout_s, block_resources=bool(options.get("block_resources", True)))
            wire = to_wire(result)
        except RenderError as e:
            error = e
        except KeyboardInterrupt:
            hb.stop()
            try:
                client.fail(job_id, "render_failed", "the agent was stopped while the job was running",
                            duration_ms=_ms(t0))
            except Exception:  # noqa: BLE001 — best effort on the way out
                pass
            raise
        except Exception as e:  # noqa: BLE001 — a job must always get an answer
            error = RenderError("render_failed", f"{type(e).__name__}: {printable(str(e)[:300])}",
                                {"url": printable(url)})

        # what the heartbeat learned while the page rendered; a beat that fails after the report below is not news
        if hb.auth_error is not None:
            raise hb.auth_error
        if hb.gone:
            raise JobGone(409, "job_not_running", "the job ended while it was running")
        if hb.cancel:                                                 # checkpoint 2: cancelled while rendering
            return _fail(client, job, t0, "cancelled", "the job was cancelled while the page was rendering")
        if error is not None:
            step = {"job_timeout": "render", "url_blocked": "goto", "render_failed": "goto",
                    "off_site_redirect": "goto"}.get(error.code)
            return _fail(client, job, t0, error.code, error.message, step=step, evidence=error.evidence)
        try:
            _report(client.complete, job_id, wire, _ms(t0))
        except AgentAuthError:
            raise
        except JobGone:
            raise
        except AgentError as e:
            if e.status == 413:       # the server's hard limit: say so, or the job would wait for runner_lost
                return _fail(client, job, t0, "result_too_large", "the server refused the result as too large")
            emit("agent_job_done", job=job_id, url=url, ms=_ms(t0), error_code=e.code)     # e.g. invalid_result
            return None
        emit("agent_job_done", job=job_id, url=url, html_chars=len(wire["html"]), calls=len(wire["requests"]),
             ms=_ms(t0))
        return None
    finally:
        hb.stop()


def run_once(client: AgentClient, browser, wait_s: float = 0, heartbeat_s: float = 10.0) -> str | None:
    """Claim at most one job and run it to its report. → the job id handled, or None when there was nothing to
    claim. `browser` is anything with `render(url, timeout_s, block_resources) -> RenderResult`.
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
