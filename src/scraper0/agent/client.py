"""Runner protocol v1 client (spec/local-runner.md "Runner protocol v1"). The agent calls scraper0; scraper0 never
calls the agent. The token travels only in the Authorization header and is never put in an error or a log line.

This client is the agent's door to the outside (spec/local-runner.md P2.1): every body of a job call (`progress`,
`complete`, `fail`) passes `core.redact.GENERIC` here, whatever its caller already did, so a login token or session
value never leaves the machine even when a caller forgot its own redaction pass."""
from __future__ import annotations

import time
from urllib.parse import quote

import httpx

from scraper0 import __version__
from scraper0.agent import PROTOCOL
from scraper0.agent.evidence import scrub_capture
from scraper0.core.redact import GENERIC

_RENDER_CALL_TEXT = ("method", "content_type")

MAX_MESSAGE = 500
MAX_CODE = 64
PLAN_LEVEL = 3            # the plan language this agent runs (P3.8, P5.3): level 3 adds the local-write steps
COMMIT_TRIES = 3          # the commit handshake (P5.6): tried this many times over a network error or a 5xx …
COMMIT_WITHIN_S = 10.0    # … within this long
COMMIT_RETRY_S = 0.5      # the wait before the second try; doubled before the third
_clock = time.monotonic   # the handshake's clock (tests replace it)
USAGE_KEYS = ("page_loads", "scrolls", "expands", "menus")


def _usage(value) -> dict | None:
    """The `usage` of a report: the four counters as non-negative ints (anything else: the key is left out)."""
    if not isinstance(value, dict):
        return None
    return {k: v for k, v in value.items()
            if k in USAGE_KEYS and isinstance(v, int) and not isinstance(v, bool) and v >= 0}


def _output(v):
    """An output through GENERIC.output (P3.9): as GENERIC.value, with `outer_html` and `*_html` strings as HTML."""
    return GENERIC.output(v)


class AgentError(Exception):
    """The server answered with an error that is neither "stop" nor "drop this job"."""
    def __init__(self, status: int, code: str, message: str):
        super().__init__(message)
        self.status, self.code, self.message = status, code, message


class AgentAuthError(AgentError):
    """401 / 426: the token was rejected or this agent is too old. Stop."""


class JobGone(AgentError):
    """404 / 409 on a job call: the job is not this runner's any more, or already ended. Drop it."""


def _error_of(resp: httpx.Response) -> tuple[str, str]:
    try:
        err = resp.json().get("error") or {}
        return str(err.get("code") or f"http_{resp.status_code}"), str(err.get("message") or "")[:MAX_MESSAGE]
    except Exception:  # noqa: BLE001 — a proxy's HTML error page, an empty body
        return f"http_{resp.status_code}", ""


def _strings(v):
    """Every string leaf through GENERIC.text; keys kept (structure the protocol defines, like step ids)."""
    if isinstance(v, dict):
        return {k: _strings(x) for k, x in v.items()}
    if isinstance(v, list):
        return [_strings(x) for x in v]
    return GENERIC.text(v) if isinstance(v, str) else v


def _scrub_call(c) -> dict:
    """One captured call of a RenderWire or a PlanWire: every value through GENERIC; header NAMES are kept."""
    if not isinstance(c, dict):
        return GENERIC.value(c)
    out = {}
    headers = c.get("headers") if isinstance(c.get("headers"), dict) else {}
    request_type = str(next((v for k, v in headers.items() if str(k).lower() == "content-type"), "") or "")
    for k, v in c.items():
        if k == "url":
            out[k] = GENERIC.url(v) if isinstance(v, str) else GENERIC.value(v)
        elif k == "body":
            out[k] = GENERIC.body(v, request_type) if isinstance(v, str) else GENERIC.value(v)
        elif k == "response":
            out[k] = GENERIC.body(v, str(c.get("content_type") or "")) if isinstance(v, str) else GENERIC.value(v)
        elif k in ("headers", "response_headers"):
            out[k] = GENERIC.headers(v) if isinstance(v, dict) else GENERIC.value(v)
        elif k == "secret_headers":         # header names only (never values): which credentials were dropped
            out[k] = [GENERIC.text(str(n)) for n in v] if isinstance(v, list) else []
        elif k == "status" or k in _RENDER_CALL_TEXT:
            out[k] = v if not isinstance(v, str) else GENERIC.text(v)
        else:
            out[k] = GENERIC.value(v)
    return out


def scrub_result(result):
    """The second, generic pass over a job result (RenderWire or PlanWire). Field-aware, so the protocol's own
    structure survives (`session: "ok"`, `secret_headers`, the stats' step ids); anything it does not know goes
    through `GENERIC.value` (fail closed)."""
    if not isinstance(result, dict):
        return GENERIC.value(result)
    out = {}
    for k, v in result.items():
        if k == "html":
            out[k] = GENERIC.html(v) if isinstance(v, str) else GENERIC.value(v)
        elif k == "final_url":
            out[k] = GENERIC.url(v) if isinstance(v, str) else GENERIC.value(v)
        elif k in ("requests", "calls"):
            out[k] = [_scrub_call(c) for c in v] if isinstance(v, list) else GENERIC.value(v)
        elif k == "session":
            out[k] = v if v in ("ok", None) else GENERIC.value(v)
        elif k == "stats":
            out[k] = _strings(v) if isinstance(v, dict) else GENERIC.value(v)   # numbers and the plan's step ids
        elif k == "dropped_responses" and isinstance(v, int):
            out[k] = v
        elif k == "output":
            out[k] = _output(v)
        else:                                                          # anything else
            out[k] = GENERIC.value(v)
    return out


class AgentClient:
    def __init__(self, server_url: str, token: str | None = None, http: httpx.Client | None = None):
        """With `http` given (tests: a Starlette TestClient), requests use path-only URLs on that client."""
        self.server_url = (server_url or "").rstrip("/")
        self._token = token
        self._base = "" if http is not None else self.server_url
        self._http = http if http is not None else httpx.Client(
            timeout=httpx.Timeout(60.0, connect=10.0), follow_redirects=False,
            headers={"User-Agent": f"scraper0-agent/{__version__}"})

    def __repr__(self) -> str:      # never the token
        return f"AgentClient({self.server_url!r})"

    def close(self) -> None:
        self._http.close()

    # ---------------------------------------------------------------- transport
    def _call(self, method: str, path: str, body: dict | None = None, auth: bool = True, job: bool = False,
              timeout: float | None = None) -> dict:
        headers = {"Accept": "application/json"}
        if auth:
            headers["Authorization"] = f"Bearer {self._token or ''}"
        kwargs: dict = {"headers": headers}
        if body is not None:
            kwargs["json"] = body
        if timeout is not None:
            kwargs["timeout"] = timeout
        resp = self._http.request(method, self._base + path, **kwargs)
        status = resp.status_code
        if status < 300:
            if status == 204 or not resp.content:
                return {}
            try:
                data = resp.json().get("data")
            except Exception:  # noqa: BLE001 — not scraper0 answering (a proxy, a captive portal)
                raise AgentError(status, "bad_response", "the server did not answer with JSON") from None
            return data if isinstance(data, dict) else {}
        code, message = _error_of(resp)
        if status in (401, 426):
            raise AgentAuthError(status, code, message or "the server rejected this runner")
        if job and status in (404, 409):
            raise JobGone(status, code, message or "the job is gone")
        raise AgentError(status, code, message or f"the server answered {status}")

    # ---------------------------------------------------------------- protocol
    def pair(self, code: str, name: str, platform: str, agent_version: str) -> dict:
        return self._call("POST", "/v1/runner/pair", {"code": code, "name": name, "platform": platform,
                                                      "agent_version": agent_version, "protocol": PROTOCOL}, auth=False)

    def me(self) -> dict:
        return self._call("GET", "/v1/runner/me")

    def claim(self, wait_s: float = 0) -> dict | None:
        wait_s = max(0.0, min(float(wait_s), 25.0))
        data = self._call("POST", "/v1/runner/claim", {"wait_s": wait_s, "agent_version": __version__,
                                                       "protocol": PROTOCOL, "plan_level": PLAN_LEVEL},
                          timeout=wait_s + 30.0)
        job = data.get("job")
        return job if isinstance(job, dict) else None

    def progress(self, job_id: str, message: str | None = None, data: dict | None = None) -> bool:
        body: dict = {}
        if message is not None:
            body["message"] = (GENERIC.text(str(message)) or "")[:MAX_MESSAGE]
        if data is not None:
            body["data"] = GENERIC.value(data)
        return bool(self._call("POST", f"/v1/runner/jobs/{job_id}/progress", body, job=True).get("cancel"))

    def commit_answer(self, job_id: str) -> dict | None:
        """The commit handshake (P5.6): `POST …/progress {"message": "submitting", "data": {"submit_started": true}}`,
        tried up to 3 times within 10 s over a network error or a 5xx. → {"cancel": bool, "commit": bool} of the
        first answer, or None when none came. Raises AgentAuthError / JobGone (drop the job) and AgentError for
        any other refusal, as `progress` does: in every one of those cases nothing may be clicked."""
        deadline = _clock() + COMMIT_WITHIN_S
        body = {"message": "submitting", "data": {"submit_started": True}}
        for attempt in range(COMMIT_TRIES):
            left = deadline - _clock()
            if left <= 0:
                break
            try:
                data = self._call("POST", f"/v1/runner/jobs/{job_id}/progress", body, job=True,
                                  timeout=max(0.5, left))
                return {"cancel": data.get("cancel") is True, "commit": data.get("commit") is True}
            except (AgentAuthError, JobGone):
                raise
            except AgentError as e:
                if e.status < 500 and e.code != "bad_response":
                    raise
            except (httpx.TransportError, OSError):
                pass
            if attempt + 1 < COMMIT_TRIES:
                time.sleep(max(0.0, min(COMMIT_RETRY_S * 2 ** attempt, deadline - _clock())))
        return None

    def commit(self, job_id: str) -> bool:
        """The handshake → the answer's `commit` (False when no answer came). Raises as `progress`."""
        answer = self.commit_answer(job_id)
        return bool(answer and answer["commit"])

    def complete(self, job_id: str, result: dict, duration_ms: int, usage: dict | None = None,
                 capture: dict | None = None) -> None:
        """`capture` (a dry run's evidence, P5.9) passes `evidence.scrub_capture` with GENERIC; one over 1 MB
        encoded is left out."""
        body: dict = {"result": scrub_result(result), "duration_ms": int(duration_ms)}
        usage = _usage(usage)
        if usage is not None:
            body["usage"] = usage
        capture = scrub_capture(capture, GENERIC) if capture is not None else None
        if capture is not None:
            body["capture"] = capture
        self._call("POST", f"/v1/runner/jobs/{job_id}/complete", body, job=True, timeout=120.0)

    def fail(self, job_id: str, code: str, message: str, step: str | None = None, evidence: dict | None = None,
             duration_ms: int = 0, usage: dict | None = None, partial: dict | None = None,
             committed: bool | None = None, capture: dict | None = None) -> None:
        """`partial` is {"output": {…}} (the output a stopped run had gathered, P3.8), sent through GENERIC.output.
        A write job's failure says whether the commit click was started (`committed`, P5.6) and carries its
        evidence (`capture`, P5.9: through `evidence.scrub_capture` with GENERIC; over 1 MB encoded it is left out)."""
        error = {"code": str(code)[:MAX_CODE], "message": (GENERIC.text(str(message or "")) or "")[:MAX_MESSAGE],
                 "step": GENERIC.text(str(step))[:200] if step is not None else None,
                 "evidence": GENERIC.value(evidence) if evidence is not None else None}
        body: dict = {"error": error, "duration_ms": int(duration_ms)}
        usage = _usage(usage)
        if usage is not None:
            body["usage"] = usage
        if isinstance(partial, dict) and isinstance(partial.get("output"), dict):
            body["partial"] = {"output": _output(partial["output"])}
        if isinstance(committed, bool):
            body["committed"] = committed
        capture = scrub_capture(capture, GENERIC) if capture is not None else None
        if capture is not None:
            body["capture"] = capture
        self._call("POST", f"/v1/runner/jobs/{job_id}/fail", body, job=True,
                   timeout=120.0 if "partial" in body or "capture" in body else None)

    def unpair(self) -> None:
        self._call("DELETE", "/v1/runner/me")

    def sign_in_info(self, site_id: str) -> dict:
        """GET /v1/runner/sites/{site_id}/sign-in → SignIn (where a person signs in, and the check)."""
        return self._call("GET", f"/v1/runner/sites/{quote(str(site_id), safe='')}/sign-in")

    def report_session(self, site_id: str, state: str) -> dict:
        """POST /v1/runner/sessions/{site_id}: only the site id and "ok" | "logged_out" are sent."""
        return self._call("POST", f"/v1/runner/sessions/{quote(str(site_id), safe='')}", {"state": state})
