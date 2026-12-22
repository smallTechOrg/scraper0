"""Runner protocol v1 client (spec/local-runner.md "Runner protocol v1"). The agent calls scraper0; scraper0 never
calls the agent. The token travels only in the Authorization header and is never put in an error or a log line."""
from __future__ import annotations

import httpx

from scraper0 import __version__
from scraper0.agent import PROTOCOL

MAX_MESSAGE = 500
MAX_CODE = 64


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
                                                       "protocol": PROTOCOL}, timeout=wait_s + 30.0)
        job = data.get("job")
        return job if isinstance(job, dict) else None

    def progress(self, job_id: str, message: str | None = None, data: dict | None = None) -> bool:
        body: dict = {}
        if message is not None:
            body["message"] = message[:MAX_MESSAGE]
        if data is not None:
            body["data"] = data
        return bool(self._call("POST", f"/v1/runner/jobs/{job_id}/progress", body, job=True).get("cancel"))

    def complete(self, job_id: str, result: dict, duration_ms: int) -> None:
        self._call("POST", f"/v1/runner/jobs/{job_id}/complete", {"result": result, "duration_ms": int(duration_ms)},
                   job=True, timeout=120.0)

    def fail(self, job_id: str, code: str, message: str, step: str | None = None, evidence: dict | None = None,
             duration_ms: int = 0) -> None:
        error = {"code": str(code)[:MAX_CODE], "message": str(message or "")[:MAX_MESSAGE], "step": step,
                 "evidence": evidence}
        self._call("POST", f"/v1/runner/jobs/{job_id}/fail", {"error": error, "duration_ms": int(duration_ms)}, job=True)

    def unpair(self) -> None:
        self._call("DELETE", "/v1/runner/me")
