"""An in-memory runner protocol v1 server (spec/local-runner.md "Runner protocol v1") behind httpx.MockTransport,
for testing the agent without scraper0's server. It keeps every request it saw (`calls`) so a test can assert what
went over the wire."""
from __future__ import annotations

import json
import threading

import httpx

BASE_URL = "https://scraper0.test"
TOKEN = "s0r_faketoken0123456789abcdefghij"
CODE = "K7M2Q-9XPTD"
SETTINGS = {"poll_interval_s": 3, "heartbeat_interval_s": 10, "online_window_s": 45, "protocol": 1}
TENANT = {"id": "t1", "slug": "smalltech", "name": "smallTech"}
ACCOUNT = {"email": "asha@smalltech.in", "name": "Asha"}


def render_job(job_id: str = "job1", url: str = "https://example.com/", **over) -> dict:
    job = {"id": job_id, "kind": "site_lookup", "type": "render", "site_id": "example-com", "action": "render_page",
           "version": 1, "input": {"url": url}, "options": {"timeout_s": 75, "block_resources": True},
           "deadline_s": 120}
    job.update(over)
    return job


def _err(status: int, code: str, message: str = "") -> httpx.Response:
    return httpx.Response(status, json={"error": {"code": code, "message": message or code}})


class FakeRunnerServer:
    def __init__(self):
        self.lock = threading.Lock()
        self.code: str | None = CODE            # the unused pairing code
        self.token: str | None = None           # set by pair (or by paired())
        self.revoked = False
        self.min_protocol = 1
        self.queue: list[dict] = []             # RunnerJobs waiting to be claimed
        self.jobs: dict[str, dict] = {}         # id → {"status", "cancel", "result", "error", "progress": [...]}
        self.calls: list[dict] = []             # every request: {"method", "path", "auth", "body"}
        self.network_down = 0                   # this many next requests raise a connection error
        self.status_next: list[tuple[str, int, str]] = []   # (path suffix, status, code) answered once each
        self.paired_body: dict | None = None
        self.hooks: dict[str, object] = {}      # path suffix → callable run before that request is handled (no lock)

    # ---------------------------------------------------------------- test helpers
    def paired(self) -> FakeRunnerServer:
        self.code, self.token = None, TOKEN
        return self

    def add_job(self, job: dict | None = None) -> dict:
        job = job or render_job()
        self.queue.append(job)
        self.jobs[job["id"]] = {"status": "queued", "cancel": False, "result": None, "error": None, "progress": []}
        return job

    def http(self) -> httpx.Client:
        return httpx.Client(transport=httpx.MockTransport(self.handler), base_url=BASE_URL)

    def paths(self) -> list[str]:
        return [f"{c['method']} {c['path']}" for c in self.calls]

    def bodies(self, suffix: str) -> list[dict]:
        return [c["body"] for c in self.calls if c["path"].endswith(suffix)]

    # ---------------------------------------------------------------- the server
    def handler(self, request: httpx.Request) -> httpx.Response:
        for suffix, hook in list(self.hooks.items()):
            if request.url.path.endswith(suffix):
                hook()
        with self.lock:
            return self._handle(request)

    def _handle(self, request: httpx.Request) -> httpx.Response:
        path, method = request.url.path, request.method
        body = json.loads(request.content) if request.content else {}
        self.calls.append({"method": method, "path": path, "auth": request.headers.get("authorization"), "body": body})
        if self.network_down > 0:
            self.network_down -= 1
            raise httpx.ConnectError("connection refused", request=request)
        for i, (suffix, status, code) in enumerate(self.status_next):
            if path.endswith(suffix):
                del self.status_next[i]
                return _err(status, code)

        if (method, path) == ("POST", "/v1/runner/pair"):
            code = str(body.get("code") or "").upper().replace("-", "")
            if self.code is None or code != self.code.replace("-", ""):
                return _err(404, "pairing_code_invalid", "this pairing code is not valid (unknown, used or expired)")
            self.code, self.token, self.paired_body = None, TOKEN, body
            return httpx.Response(201, json={"data": {
                "runner_id": "r1", "token": TOKEN, "name": body.get("name") or "Local runner", "tenant": TENANT,
                "account": ACCOUNT, "settings": SETTINGS}})

        # every other call is authenticated
        if int(body.get("protocol") or 1) < self.min_protocol:
            return _err(426, "agent_upgrade_required", "update the agent")
        if self.token is None or request.headers.get("authorization") != f"Bearer {self.token}":
            return _err(401, "invalid_runner_token", "unknown runner token")
        if self.revoked:
            return _err(401, "runner_revoked", "this runner was revoked")

        if (method, path) == ("GET", "/v1/runner/me"):
            return httpx.Response(200, json={"data": {
                "runner_id": "r1", "name": "Asha's MacBook", "status": "online", "tenant": TENANT, "account": ACCOUNT,
                "settings": SETTINGS, "server_time": "2026-12-22T10:00:00+00:00"}})
        if (method, path) == ("DELETE", "/v1/runner/me"):
            self.revoked = True
            return httpx.Response(204)
        if (method, path) == ("POST", "/v1/runner/claim"):
            running = any(j["status"] == "running" for j in self.jobs.values())
            job = self.queue.pop(0) if self.queue and not running else None
            if job is not None:
                self.jobs[job["id"]]["status"] = "running"
            # ASCII JSON, as a server may send it: a "\ud800" in a URL reaches the agent as a lone surrogate
            return httpx.Response(200, content=json.dumps({"data": {"job": job}}).encode("ascii"),
                                  headers={"content-type": "application/json"})

        parts = path.strip("/").split("/")          # v1 runner jobs {id} {verb}
        if method == "POST" and len(parts) == 5 and parts[:3] == ["v1", "runner", "jobs"]:
            job = self.jobs.get(parts[3])
            if job is None:
                return _err(404, "not_found", "no such job")
            if job["status"] != "running":
                return _err(409, "job_not_running", "the job already ended")
            if parts[4] == "progress":
                job["progress"].append(body)
                return httpx.Response(200, json={"data": {"cancel": job["cancel"]}})
            if parts[4] == "complete":
                job["status"], job["result"] = "succeeded", body.get("result")
                return httpx.Response(200, json={"data": {"status": "succeeded"}})
            if parts[4] == "fail":
                error = body.get("error") or {}
                job["error"] = error
                job["status"] = "cancelled" if error.get("code") == "cancelled" and job["cancel"] else "failed"
                return httpx.Response(200, json={"data": {"status": job["status"]}})
        return _err(404, "not_found", "no such route")
