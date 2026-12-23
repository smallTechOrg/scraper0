"""Live smoke of the local runner (spec/roadmap.md, Phase 1 gate step 4): the documented commands against a real
server process, with content asserted.

    uv run python tests/smoke_local_runner.py          # prints SMOKE OK, exit 0; or the failed step, exit 1

What it runs, all as child processes with an environment this script sets itself (it never reads `.env`):
  uv run alembic upgrade head                    a fresh SQLite database in a temporary directory
  uv run scraper0 create-tenant | create-api-key | create-runner-pairing
  uv run scraper0 agent demo-page --port N       the harmless local test page (127.0.0.1 only)
  uv run scraper0 serve                          on a free port
  uv run scraper0 agent pair CODE --server URL --home TMP
  uv run scraper0 agent status --home TMP
  uv run scraper0 agent run --once --headless --browser chromium --long-poll --allow-host 127.0.0.1:N --home TMP
then, over HTTP with the API key: POST /v2/sites/{site}/actions/render_page/read with `run_as`.

The site, the render action and its lock are set up through the service functions (an API key cannot administer
actions, and dashboard sign-in needs Zer0). No request leaves this machine: the only page rendered is the demo page.
Every child process is stopped on the way out, whatever happened."""
from __future__ import annotations

import json
import os
import re
import shutil
import signal
import socket
import stat
import subprocess
import sys
import tempfile
import time
from pathlib import Path

import httpx
from cryptography.fernet import Fernet

REPO = Path(__file__).resolve().parents[1]
TENANT = "smoke"
EMAIL = "runner@smoke.test"
ACTION = "render_page"
DEMO_TEXT = "scraper0 local runner demo"
DEMO_BODY = {"hello": "runner"}
ONLINE_WINDOW_S = 2
CLAIM_TIMEOUT_S = 15
CODE_RE = re.compile(r"^[ABCDEFGHJKLMNPQRSTUVWXYZ23456789]{5}-[ABCDEFGHJKLMNPQRSTUVWXYZ23456789]{5}$")
OVERALL_BUDGET_S = 180          # a hard stop for the whole run (a healthy run takes well under 90 s)

SETUP = """
import sys
from scraper0.services import sites
data, _ = sites.create_site(sys.argv[1], None)
sites.create_action(data["site_id"], {"name": sys.argv[2], "implementation": "render"}, None)
sites.lock_version(data["site_id"], sys.argv[2], 1, "smoke")
print(data["site_id"])
"""


class SmokeFailure(Exception):
    def __init__(self, step: str, detail: str):
        super().__init__(f"{step}: {detail}")
        self.step, self.detail = step, detail


class Smoke:
    def __init__(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="scraper0-smoke-"))
        self.children: list[tuple[str, subprocess.Popen]] = []
        self.step = "start"
        self.started = time.monotonic()
        self.server_log = self.tmp / "server.log"
        self.agent_log = self.tmp / "agent.log"
        self.home = self.tmp / "agent-home"
        self.env = self._env()

    # ---------------------------------------------------------------- plumbing
    def _env(self) -> dict:
        """The children's environment: nothing of the caller's SCRAPER0_* settings, and every setting this run
        depends on given explicitly (environment variables win over the repo's `.env`, which is not read here)."""
        env = {k: v for k, v in os.environ.items() if not k.startswith("SCRAPER0_") and k != "PORT"}
        self.port, self.demo_port = free_port(), free_port()
        env.update({
            "SCRAPER0_ENV": "test",
            "SCRAPER0_DATABASE_URL": f"sqlite:///{self.tmp / 'smoke.db'}",
            "SCRAPER0_SECRET_KEY": Fernet.generate_key().decode(),      # generated here, never stored
            "SCRAPER0_HOST": "127.0.0.1",
            "SCRAPER0_PORT": str(self.port),
            "SCRAPER0_PUBLIC_BASE_URL": f"http://127.0.0.1:{self.port}",
            "SCRAPER0_LOG_FORMAT": "json",
            "SCRAPER0_LOG_LEVEL": "INFO",
            "SCRAPER0_AUTO_MIGRATE": "true",
            "SCRAPER0_JOB_MODE": "thread",
            "SCRAPER0_RENDER_JS": "never",
            "SCRAPER0_RECIPE_EXPORT_DIR": str(self.tmp / "recipes"),
            "SCRAPER0_RUNNER_ONLINE_WINDOW_S": str(ONLINE_WINDOW_S),
            "SCRAPER0_RUNNER_CLAIM_TIMEOUT_S": str(CLAIM_TIMEOUT_S),
            "SCRAPER0_RUNNER_LOST_S": "30",
            "SCRAPER0_RUNNER_PAIRING_TTL_S": "300",
            "SCRAPER0_AGENT_HOME": str(self.home),                      # never the person's real ~/.scraper0
            "PYTHONUNBUFFERED": "1",
        })
        return env

    def at(self, step: str) -> None:
        self.step = step
        if time.monotonic() - self.started > OVERALL_BUDGET_S:
            raise SmokeFailure(step, f"the smoke passed its {OVERALL_BUDGET_S}s budget")
        print(f"[smoke {time.monotonic() - self.started:5.1f}s] {step}", flush=True)

    def fail(self, detail: str):
        raise SmokeFailure(self.step, detail)

    def check(self, ok, detail: str) -> None:
        if not ok:
            self.fail(detail)

    def run(self, *args: str, timeout: float = 90) -> subprocess.CompletedProcess:
        """One documented command, run to its end."""
        try:
            return subprocess.run(["uv", "run", *args], cwd=REPO, env=self.env, capture_output=True, text=True,
                                  timeout=timeout)
        except subprocess.TimeoutExpired:
            self.fail(f"`uv run {' '.join(args[:3])} …` did not finish within {timeout:g}s")

    def must(self, *args: str, timeout: float = 90) -> subprocess.CompletedProcess:
        done = self.run(*args, timeout=timeout)
        self.check(done.returncode == 0, f"`uv run {' '.join(args[:3])} …` exited {done.returncode}\n"
                                         f"{tail(done.stdout)}\n{tail(done.stderr)}")
        return done

    def spawn(self, name: str, log: Path, *args: str) -> subprocess.Popen:
        """A long-running child in its own process group, so that it and everything it starts can be stopped."""
        out = open(log, "ab")       # noqa: SIM115 - the child owns it for its lifetime
        proc = subprocess.Popen(["uv", "run", *args], cwd=REPO, env=self.env, stdout=out, stderr=subprocess.STDOUT,
                                stdin=subprocess.DEVNULL, start_new_session=True)
        out.close()
        self.children.append((name, proc))
        return proc

    def stop_all(self) -> None:
        """Terminate every child that is still running, with its process group (uv, the Python it runs, Chromium);
        kill what does not leave in time. A child that has already exited is left alone: its pid is no longer
        ours to signal."""
        live = [proc for _, proc in reversed(self.children) if proc.poll() is None]
        for proc in live:
            signal_group(proc, signal.SIGTERM)
        deadline = time.monotonic() + 10
        for proc in live:
            try:
                proc.wait(timeout=max(0.1, deadline - time.monotonic()))
            except subprocess.TimeoutExpired:
                signal_group(proc, signal.SIGKILL)
                try:
                    proc.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    print(f"could not stop pid {proc.pid}", file=sys.stderr, flush=True)

    def wait_for(self, what: str, probe, within_s: float, every_s: float = 0.2):
        deadline = time.monotonic() + within_s
        last = None
        while time.monotonic() < deadline:
            for name, proc in self.children:
                if name in ("server", "demo-page") and proc.poll() is not None:
                    self.fail(f"the {name} process exited ({proc.returncode}) while waiting for {what}")
            try:
                got = probe()
                if got:
                    return got
            except httpx.HTTPError as e:
                last = type(e).__name__
            time.sleep(every_s)
        self.fail(f"{what} did not happen within {within_s:g}s" + (f" (last error: {last})" if last else ""))

    # ---------------------------------------------------------------- the journey
    def main(self) -> None:
        base = f"http://127.0.0.1:{self.port}"
        demo_url = f"http://127.0.0.1:{self.demo_port}"
        demo_host = f"127.0.0.1:{self.demo_port}"

        self.at("migrate a fresh database (alembic upgrade head)")
        self.must("alembic", "upgrade", "head")
        self.check((self.tmp / "smoke.db").is_file(), "the temporary database was not created")
        self.check("migrated" in self.must("scraper0", "migrate").stdout, "`scraper0 migrate` did not print migrated")

        self.at("create-tenant and create-api-key")
        self.must("scraper0", "create-tenant", TENANT, "Smoke Workspace")
        key = last_line(self.must("scraper0", "create-api-key", TENANT, "smoke").stdout)
        self.check(len(key) >= 20 and " " not in key, "create-api-key did not print a key")

        self.at("create-runner-pairing")
        made = self.must("scraper0", "create-runner-pairing", TENANT, EMAIL, "--name", "Smoke machine")
        code = last_line(made.stdout)
        self.check(bool(CODE_RE.match(code)), f"create-runner-pairing did not print a pairing code: {tail(made.stdout)}")

        self.at("start the demo page (scraper0 agent demo-page)")
        self.spawn("demo-page", self.tmp / "demo.log", "scraper0", "agent", "demo-page", "--port", str(self.demo_port))
        page = self.wait_for("the demo page", lambda: ok_text(httpx.get(demo_url + "/", timeout=2)), 30)
        self.check(DEMO_TEXT in page, "the demo page does not show its marker text")

        self.at("set up the site, the render action and its lock (service functions)")
        site_id = last_line(self.must("python", "-c", SETUP, demo_url, ACTION).stdout)
        self.check(site_id == f"127-0-0-1-{self.demo_port}", f"unexpected site id {site_id!r}")

        self.at("start the server (scraper0 serve)")
        self.spawn("server", self.server_log, "scraper0", "serve")
        self.wait_for("the server's health check", lambda: httpx.get(base + "/api/health", timeout=2).status_code == 200,
                      45)

        api = httpx.Client(base_url=base, headers={"X-API-Key": key}, timeout=90)
        try:
            self.journey(api, base, demo_url, demo_host, site_id, code)
        finally:
            api.close()

    def journey(self, api: httpx.Client, base: str, demo_url: str, demo_host: str, site_id: str, code: str) -> None:
        read_path = f"/v2/sites/{site_id}/actions/{ACTION}/read"
        body = {"input": {"url": demo_url + "/"}, "run_as": EMAIL, "timeout_s": 60}

        def runner() -> dict:
            got = api.get("/v1/runners")
            self.check(got.status_code == 200, f"GET /v1/runners answered {got.status_code}: {got.text[:300]}")
            rows = got.json()["data"]
            self.check(len(rows) == 1, f"expected one runner, got {len(rows)}")
            return rows[0]

        self.at("the contract of the locked action is published")
        contract = api.get(f"/v2/sites/{site_id}/actions/{ACTION}/contract")
        self.check(contract.status_code == 200 and contract.json()["data"]["run_on"] == "local",
                   f"contract: {contract.status_code} {contract.text[:300]}")
        self.check(runner()["status"] == "pending", f"before pairing the runner is {runner()['status']}, not pending")

        self.at("scraper0 agent pair")
        paired = self.must("scraper0", "agent", "pair", code, "--server", base, "--name", "Smoke machine",
                           "--home", str(self.home))
        self.check(EMAIL in paired.stdout and TENANT in paired.stdout, f"pair did not print the account: {paired.stdout}")
        config = self.home / "config.json"
        self.check(config.is_file() and stat.S_IMODE(config.stat().st_mode) == 0o600, "config.json is not a 0600 file")
        token = json.loads(config.read_text())["token"]
        self.check(token.startswith("s0r_") and token not in paired.stdout + paired.stderr, "the token was printed")
        self.check(runner()["status"] == "offline", "a paired runner that has not run yet should be offline")
        status = self.must("scraper0", "agent", "status", "--home", str(self.home))
        self.check(EMAIL in status.stdout, f"agent status did not print the account: {status.stdout}")

        self.at("a call before the agent runs fails fast (runner_offline)")
        early = api.post(read_path, json=body)
        self.check(early.status_code == 503 and error_code(early) == "runner_offline",
                   f"expected 503 runner_offline, got {early.status_code} {early.text[:300]}")
        self.check(api.get("/v1/jobs").json()["data"] == [], "a job was created for an offline runner")

        self.at("scraper0 agent run --once --headless (long-poll)")
        # --long-poll keeps the claim request open, so the runner stays online inside the 2 s window this smoke
        # sets (a 3 s short poll would drop out of it between polls)
        agent = self.spawn("agent", self.agent_log, "scraper0", "agent", "run", "--once", "--headless", "--browser",
                           "chromium", "--long-poll", "--allow-host", demo_host, "--home", str(self.home))

        def online():
            if agent.poll() is not None:
                self.fail(f"the agent exited ({agent.returncode}) before it went online:\n{tail(read(self.agent_log))}")
            return runner()["status"] == "online"
        self.wait_for("the runner going online", online, 60)

        self.at("POST /v2 read with run_as, rendered by the runner")
        t0 = time.monotonic()
        got = api.post(read_path, json=body)
        self.check(got.status_code == 200, f"the read answered {got.status_code}: {got.text[:500]}\n"
                                           f"agent:\n{tail(read(self.agent_log))}")
        data = got.json()["data"]
        out, job_id = data["output"], data["job_id"]
        self.check(data["run_as"] == EMAIL and data["version"] == 1, f"unexpected answer: {str(data)[:200]}")
        self.check(DEMO_TEXT in out["html"], "the rendered HTML does not contain the demo page's text")
        self.check('{"hello":"runner"}' in out["html"], "the page's script did not run (its data is not in the DOM)")
        calls = [c for c in out["requests"] if c["url"] == demo_url + "/data.json"]
        self.check(len(calls) == 1 and len(out["requests"]) == 1, f"expected one captured call: {out['requests']}")
        call = calls[0]
        self.check((call["method"], call["status"]) == ("GET", 200) and json.loads(call["response"]) == DEMO_BODY,
                   f"the captured /data.json call is wrong: {call}")
        names = {k.lower() for k in call["headers"]} | {k.lower() for k in call["response_headers"]}
        self.check(not names & {"cookie", "authorization", "set-cookie"}, f"a credential header was sent: {names}")
        self.check(token not in got.text, "the runner token is in the answer")
        print(f"[smoke] rendered {len(out['html'])} chars and {len(out['requests'])} call in "
              f"{time.monotonic() - t0:.1f}s", flush=True)

        self.at("the job is the normal job (GET /v1/jobs/{id})")
        job = api.get(f"/v1/jobs/{job_id}").json()["data"]
        self.check((job["kind"], job["status"], job["error_code"]) == ("site_lookup", "succeeded", None),
                   f"job: {job['kind']} {job['status']} {job['error_code']}")
        self.check(job["result"]["data"] == out and job["result"]["runner"]["runner_id"],
                   "the job result is not the returned output")
        self.check(not (job["result"].get("ai") or {}).get("calls"), "an AI call was recorded on the local run path")

        self.at("the agent exits after its one job (--once)")
        try:
            rc = agent.wait(timeout=30)
        except subprocess.TimeoutExpired:
            self.fail("the agent did not exit after --once")
        agent_out = read(self.agent_log)
        self.check(rc == 0, f"the agent exited {rc}:\n{tail(agent_out)}")
        for word in ("agent_started", "agent_claimed", "agent_job_done", f"--allow-host {demo_host}"):
            self.check(word in agent_out, f"the agent did not print {word!r}:\n{tail(agent_out)}")
        self.check(token not in agent_out, "the runner token is in the agent's output")

        self.at("observability: the server logged the run")
        lines = self.wait_for("the runner_job_done log line", lambda: log_events(self.server_log, job_id), 10)
        done = next((e for e in lines if e.get("event") == "runner_job_done"), None)
        self.check(done is not None, f"no runner_job_done line for job {job_id}")
        self.check(done.get("status") == "succeeded" and done.get("runner_id") == job["result"]["runner"]["runner_id"]
                   and isinstance(done.get("result_bytes"), int) and done["result_bytes"] > 0,
                   f"the runner_job_done line is incomplete: {done}")
        self.check(any(e.get("event") == "runner_claimed" for e in lines), "no runner_claimed line for the job")
        server_out = read(self.server_log)
        self.check('"runner_paired"' in server_out, "no runner_paired line in the server log")
        self.check(token not in server_out and DEMO_TEXT not in server_out,
                   "the server log contains the runner token or page content")

        self.at("the stopped runner goes offline; the same call answers runner_offline with no job")
        jobs_before = len(api.get("/v1/jobs").json()["data"])
        self.wait_for("the runner going offline", lambda: runner()["status"] == "offline", ONLINE_WINDOW_S + 10)
        t0 = time.monotonic()
        late = api.post(read_path, json=body)
        took = time.monotonic() - t0
        self.check(late.status_code == 503 and error_code(late) == "runner_offline",
                   f"expected 503 runner_offline, got {late.status_code} {late.text[:300]}")
        self.check("job_id" not in late.json()["error"], "a refused call carries a job id")
        self.check(took < 1.0, f"runner_offline took {took:.2f}s; it must answer within 1 s")
        self.check(len(api.get("/v1/jobs").json()["data"]) == jobs_before, "a job was created for an offline runner")
        refused = [e for e in log_events(self.server_log) if e.get("event") == "local_call_refused"]
        self.check(any(e.get("code") == "runner_offline" for e in refused), "no local_call_refused line was logged")

    def report_failure(self, e: BaseException) -> None:
        print(f"\nSMOKE FAILED at step: {self.step}\n{e}", file=sys.stderr, flush=True)
        for name, path in (("server", self.server_log), ("agent", self.agent_log)):
            if path.is_file():
                print(f"--- last lines of the {name} output ---\n{tail(read(path), 25)}", file=sys.stderr, flush=True)


# ------------------------------------------------------------------ helpers

def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def signal_group(proc: subprocess.Popen, sig: int) -> None:
    try:
        os.killpg(proc.pid, sig)        # start_new_session: the child's pid is its process group id
    except (ProcessLookupError, PermissionError):
        pass


def read(path: Path) -> str:
    return path.read_text(errors="replace") if path.is_file() else ""


def tail(text: str | None, lines: int = 12) -> str:
    return "\n".join((text or "").strip().splitlines()[-lines:])


def last_line(text: str) -> str:
    rows = [line.strip() for line in (text or "").splitlines() if line.strip()]
    return rows[-1] if rows else ""


def ok_text(resp: httpx.Response) -> str | None:
    return resp.text if resp.status_code == 200 else None


def error_code(resp: httpx.Response) -> str | None:
    try:
        return (resp.json().get("error") or {}).get("code")
    except ValueError:
        return None


def log_events(path: Path, job_id: str | None = None) -> list[dict]:
    """The server's structured log lines (one JSON object each), optionally only those of one job."""
    out = []
    for line in read(path).splitlines():
        if not line.startswith("{"):
            continue
        try:
            event = json.loads(line)
        except ValueError:
            continue
        if job_id is None or event.get("job_id") == job_id:
            out.append(event)
    if job_id is not None and not any(e.get("event") == "runner_job_done" for e in out):
        return []
    return out


def main() -> int:
    smoke = Smoke()
    ok = False
    try:
        smoke.main()
        ok = True
    except SmokeFailure as e:
        smoke.report_failure(e)
    except KeyboardInterrupt:
        print("\nSMOKE INTERRUPTED", file=sys.stderr, flush=True)
    except Exception as e:  # noqa: BLE001 - whatever went wrong, name the step and clean up
        smoke.report_failure(RuntimeError(f"{type(e).__name__}: {e}"))
    finally:
        smoke.stop_all()
        if ok:
            shutil.rmtree(smoke.tmp, ignore_errors=True)
        else:
            print(f"(logs kept in {smoke.tmp})", file=sys.stderr, flush=True)
    if ok:
        print("SMOKE OK", flush=True)
        return 0
    return 1


if __name__ == "__main__":
    sys.exit(main())
