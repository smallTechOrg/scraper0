"""Live smoke of local plans (spec/roadmap.md, Phase 2 gate step 4): the documented commands against a real server
process and a real headless Chromium, reading a synthetic LinkedIn-like site, with content asserted.

    uv run python tests/smoke_local_plans.py          # prints SMOKE OK, exit 0; or the failed step, exit 1

What it runs, all as child processes with an environment this script sets itself (it never reads `.env`, and its
database is a fresh SQLite file in a temporary directory, never data/scraper0.db):
  uv run alembic upgrade head; uv run scraper0 migrate
  uv run scraper0 create-tenant | create-api-key | create-runner-pairing
  uv run python tests/fake_linkedin.py --port N --autologin      the synthetic site (127.0.0.1 only)
  uv run scraper0 serve                                          on a free port (never 5001 or 3000)
  uv run scraper0 agent pair CODE --server URL --home TMP
  uv run scraper0 agent login SITE --headless --browser chromium --allow-host 127.0.0.1:N --home TMP
  uv run scraper0 agent run --headless --browser chromium --long-poll --pace-scale 0.01 --allow-host 127.0.0.1:N
      --home TMP                                               (the Phase 3 plans pace 3-9 s; 0.01 of that here)
then, over HTTP with the API key, `/v2` reads with `run_as`: read_profile, read_company at once (429), read_company
after the wait, search_people, and read_profile after the fixture forgot every session (503 runner_needs_login).

The site (at the fixture's base URL), its three plans from the shipped JSON files (`run_on: local`), their locks and
a 3 s pacing interval are set up through the service functions (an API key cannot administer actions). No request
leaves this machine: the only site opened is the fixture. Every child process is stopped on the way out."""
from __future__ import annotations

import json
import re
import sys
import time
from pathlib import Path

import httpx
from smoke_local_runner import CODE_RE, Smoke, SmokeFailure, error_code, free_port, last_line, log_events, read, tail

REPO = Path(__file__).resolve().parents[1]
TENANT = "smoke"
EMAIL = "runner@smoke.test"
PACE_S = 3
PLANS = (("read_profile", "profile"), ("read_company", "company"), ("search_people", "person"))
OVERALL_BUDGET_S = 300           # a hard stop for the whole run (a healthy run takes well under 120 s)

SETUP = """
import sys
from scraper0 import site_plans
from scraper0.services import sites
data, _ = sites.create_site(sys.argv[1], None)
site_id = data["site_id"]
for name, entity in (("read_profile", "profile"), ("read_company", "company"), ("search_people", "person")):
    plan = site_plans.load("linkedin-com", name)          # the shipped file, unchanged
    made = sites.create_action(site_id, {"name": name, "entity": entity, "plan": plan, "run_on": "local"}, None)
    assert made["run_on"] == "local", made
    sites.lock_version(site_id, name, 1, "smoke")
sites.patch_site(site_id, {"pacing": {"min_interval_s": int(sys.argv[2])}})
print(site_id)
"""

# the shapes of the fixture's session values (li_at, JSESSIONID / CSRF), for a session this script never sees: the
# runner's own, made by `agent login` inside the runner's profile
SESSION_SHAPES = (re.compile(r"AQEDA[A-Za-z0-9_-]{40}"), re.compile(r"ajax(?::|%3A|&#58;|&#x3a;)\d{19}", re.I))


class PlanSmoke(Smoke):
    def __init__(self):
        super().__init__()
        self.fixture_port = free_port()
        self.fixture_log = self.tmp / "fixture.log"
        self.login_log = self.tmp / "login.log"
        self.env["SCRAPER0_RUNNER_CLAIM_TIMEOUT_S"] = "20"
        self.tokens: list[str] = []

    def at(self, step: str) -> None:
        self.step = step
        if time.monotonic() - self.started > OVERALL_BUDGET_S:
            raise SmokeFailure(step, f"the smoke passed its {OVERALL_BUDGET_S}s budget")
        print(f"[smoke {time.monotonic() - self.started:5.1f}s] {step}", flush=True)

    def wait_for(self, what: str, probe, within_s: float, every_s: float = 0.2):
        deadline = time.monotonic() + within_s
        last = None
        while time.monotonic() < deadline:
            for name, proc in self.children:
                if name in ("server", "fixture") and proc.poll() is not None:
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
        fixture = f"http://127.0.0.1:{self.fixture_port}"
        fixture_host = f"127.0.0.1:{self.fixture_port}"
        self.check(self.port not in (5001, 3000) and self.fixture_port not in (5001, 3000), "a reserved port was picked")

        self.at("migrate a fresh database (alembic upgrade head, scraper0 migrate)")
        self.must("alembic", "upgrade", "head")
        self.check((self.tmp / "smoke.db").is_file(), "the temporary database was not created")
        self.check("migrated" in self.must("scraper0", "migrate").stdout, "`scraper0 migrate` did not print migrated")

        self.at("create-tenant, create-api-key, create-runner-pairing")
        self.must("scraper0", "create-tenant", TENANT, "Smoke Workspace")
        key = last_line(self.must("scraper0", "create-api-key", TENANT, "smoke").stdout)
        self.check(len(key) >= 20 and " " not in key, "create-api-key did not print a key")
        made = self.must("scraper0", "create-runner-pairing", TENANT, EMAIL, "--name", "Smoke machine")
        code = last_line(made.stdout)
        self.check(bool(CODE_RE.match(code)), f"create-runner-pairing did not print a pairing code: {tail(made.stdout)}")

        self.at("start the synthetic LinkedIn site (tests/fake_linkedin.py --autologin)")
        self.spawn("fixture", self.fixture_log, "python", "tests/fake_linkedin.py", "--port", str(self.fixture_port),
                   "--autologin")
        page = self.wait_for("the fixture's sign-in page",
                             lambda: ok_body(httpx.get(fixture + "/login", timeout=2)), 30)
        self.check("login__form" in page, "the fixture's /login is not a sign-in form")
        self.collect_tokens(fixture, page)

        self.at("set up the site, its three plans (shipped JSON, run_on local), the locks and 3 s pacing")
        site_id = last_line(self.must("python", "-c", SETUP, fixture, str(PACE_S)).stdout)
        self.check(site_id == f"127-0-0-1-{self.fixture_port}", f"unexpected site id {site_id!r}")

        self.at("start the server (scraper0 serve)")
        self.spawn("server", self.server_log, "scraper0", "serve")
        self.wait_for("the server's health check", lambda: httpx.get(base + "/api/health", timeout=2).status_code == 200,
                      45)

        api = httpx.Client(base_url=base, headers={"X-API-Key": key}, timeout=120)
        try:
            self.journey(api, base, fixture, fixture_host, site_id, code)
        finally:
            api.close()

    def collect_tokens(self, fixture: str, login_page: str) -> None:
        """The fixture's own secret values this script can see from outside: the sign-in form's CSRF value, and,
        after signing in with a client of its own, that session's cookies and the page token every signed-in page
        carries. The runner's session (made inside its profile) is covered by SESSION_SHAPES."""
        csrf = re.search(r'name="loginCsrfParam" value="([^"]+)"', login_page)
        self.check(csrf is not None, "no loginCsrfParam on the fixture's sign-in page")
        with httpx.Client(base_url=fixture, timeout=5, follow_redirects=True) as c:
            r = c.post("/checkpoint/lg/login-submit", data={"loginCsrfParam": csrf.group(1),
                                                             "session_key": "smoke@example.org",
                                                             "session_password": "not-a-real-password"})
            self.check(r.status_code == 200 and "global-nav" in r.text, f"the smoke's own sign-in failed: {r.status_code}")
            feed = c.get("/feed/").text
            page_token = re.search(r'name="trackingId" value="([^"]+)"', feed)
            self.check(page_token is not None, "no trackingId on the fixture's feed page")
            values = [csrf.group(1), page_token.group(1), *(v.strip('"') for v in c.cookies.values() if len(v) >= 16)]
        self.tokens = sorted({v for v in values} | {v.removeprefix("ajax:") for v in values if v.startswith("ajax:")})
        self.check(len(self.tokens) >= 4, f"expected the fixture's token values, got {len(self.tokens)}")

    def leaks(self, text: str) -> list[str]:
        """Every fixture secret found in `text`: an exact value this script saw, or a session value's shape."""
        found = [f"exact value #{i}" for i, t in enumerate(self.tokens) if t in text]
        found += [f"a {p.pattern[:12]}… shaped value" for p in SESSION_SHAPES if p.search(text)]
        return found

    def journey(self, api: httpx.Client, base: str, fixture: str, fixture_host: str, site_id: str, code: str):
        def runner() -> dict:
            got = api.get("/v1/runners")
            self.check(got.status_code == 200, f"GET /v1/runners answered {got.status_code}: {got.text[:300]}")
            rows = got.json()["data"]
            self.check(len(rows) == 1, f"expected one runner, got {len(rows)}")
            return rows[0]

        def call(action: str, data: dict) -> httpx.Response:
            return api.post(f"/v2/sites/{site_id}/actions/{action}/read",
                            json={"input": data, "run_as": EMAIL, "timeout_s": 90})

        def answer(resp: httpx.Response) -> dict:
            self.check(resp.status_code == 200, f"the read answered {resp.status_code}: {resp.text[:600]}\n"
                                                f"agent:\n{tail(read(self.agent_log))}")
            d = resp.json()["data"]
            self.check(d["run_as"] == EMAIL and d["version"] == 1 and "ai" not in d, f"unexpected answer: {str(d)[:300]}")
            return d

        jobs: list[str] = []

        self.at("the locked plans are local and published; the site has a sign-in")
        site = api.get(f"/v2/sites/{site_id}")
        self.check(site.status_code == 200, f"GET /v2/sites/{site_id}: {site.status_code} {site.text[:300]}")
        sd = site.json()["data"]
        self.check(sd["has_sign_in"] is True and sd["pacing"]["min_interval_s"] == PACE_S,
                   f"site: has_sign_in={sd.get('has_sign_in')} pacing={sd.get('pacing')}")
        got = {a["name"]: (a["run_on"], a["status"]) for a in sd["actions"]}
        self.check(got == {name: ("local", "locked") for name, _ in PLANS}, f"actions: {got}")

        self.at("scraper0 agent pair")
        paired = self.must("scraper0", "agent", "pair", code, "--server", base, "--name", "Smoke machine",
                           "--home", str(self.home))
        self.check(EMAIL in paired.stdout, f"pair did not print the account: {paired.stdout}")
        token = json.loads((self.home / "config.json").read_text())["token"]
        self.check(token.startswith("s0r_") and token not in paired.stdout + paired.stderr, "the token was printed")

        self.at("scraper0 agent login (headless; the fixture's sign-in page submits itself)")
        login = self.run("scraper0", "agent", "login", site_id, "--headless", "--browser", "chromium", "--timeout", "60",
                         "--allow-host", fixture_host, "--home", str(self.home), timeout=120)
        self.login_log.write_text(f"{login.stdout}\n--- stderr ---\n{login.stderr}")
        self.check(login.returncode == 0, f"agent login exited {login.returncode}:\n{tail(login.stdout)}\n"
                                          f"{tail(login.stderr)}")
        self.check(f"signed in: this runner will read {site_id} as you" in login.stdout
                   or f"already signed in to {site_id}" in login.stdout, f"agent login said: {tail(login.stdout)}")
        session = (runner().get("sessions") or {}).get(site_id) or {}
        self.check(session.get("state") == "ok", f"the runner's session for {site_id} is {session}, not ok")

        self.at("scraper0 agent run --headless --long-poll --pace-scale 0.01 (in the background)")
        agent = self.spawn("agent", self.agent_log, "scraper0", "agent", "run", "--headless", "--browser", "chromium",
                           "--long-poll", "--pace-scale", "0.01", "--allow-host", fixture_host,
                           "--home", str(self.home))

        def online():
            if agent.poll() is not None:
                self.fail(f"the agent exited ({agent.returncode}) before it went online:\n{tail(read(self.agent_log))}")
            return runner()["status"] == "online"
        self.wait_for("the runner going online", online, 60)

        self.at("read_profile through /v2 with run_as")
        t0 = time.monotonic()
        d = answer(call("read_profile", {"profile": "https://www.linkedin.com/in/williamhgates/"}))
        out = d["output"]
        self.check(out.get("name") == "Bill Gates", f"read_profile output: {str(out)[:400]}")
        self.check(out.get("handle") == "williamhgates" and out.get("profile_url") == f"{fixture}/in/williamhgates/",
                   f"read_profile did not read the fixture's profile: {str(out)[:400]}")
        self.check(out.get("headline") and out.get("location"), f"read_profile missed fields: {str(out)[:400]}")
        jobs.append(d["job_id"])
        print(f"[smoke] read_profile answered in {time.monotonic() - t0:.1f}s", flush=True)

        self.at(f"read_company at once: paced ({PACE_S} s), 429 runner_rate_limited with Retry-After")
        early = call("read_company", {"company": "microsoft"})
        self.check(early.status_code == 429 and error_code(early) == "runner_rate_limited",
                   f"expected 429 runner_rate_limited, got {early.status_code} {early.text[:300]}")
        e = early.json()["error"]
        wait = e.get("retry_after_s")
        self.check(isinstance(wait, int) and 1 <= wait <= PACE_S and early.headers.get("Retry-After") == str(wait)
                   and e.get("limit") == "interval" and "job_id" not in e,
                   f"the 429 is incomplete: {e} Retry-After={early.headers.get('Retry-After')}")

        self.at("read_company after the wait")
        time.sleep(wait + 0.3)
        d = answer(call("read_company", {"company": "https://www.linkedin.com/company/microsoft/"}))
        out = d["output"]
        self.check(out.get("name") == "Microsoft" and out.get("industry") == "Software Development",
                   f"read_company output: {str(out)[:400]}")
        self.check(out.get("founded") == "1975" and out.get("headquarters") == "Redmond, Washington",
                   f"read_company missed fields: {str(out)[:400]}")
        jobs.append(d["job_id"])

        self.at("search_people after the wait")
        time.sleep(PACE_S + 0.3)
        d = answer(call("search_people", {"keywords": "product manager bangalore"}))
        results = d["output"].get("results")
        self.check(isinstance(results, list) and len(results) == 3, f"search_people results: {str(results)[:400]}")
        names = [x.get("name") for x in results]
        self.check(names == ["Asha Rao", "Vikram Nair", "Meera Iyer"], f"search_people names: {names}")
        urls = [x.get("profile_url") or "" for x in results]
        self.check(all(u.startswith(f"{fixture}/in/") and "?" not in u for u in urls),
                   f"search_people profile URLs must be plain profile URLs: {urls}")
        jobs.append(d["job_id"])

        self.at("the fixture forgets every session; read_profile → 503 runner_needs_login")
        expired = httpx.post(fixture + "/__control/expire", timeout=5)
        self.check(expired.status_code == 200, f"POST /__control/expire answered {expired.status_code}")
        time.sleep(PACE_S + 0.3)
        out_r = call("read_profile", {"profile": "williamhgates"})
        self.check(out_r.status_code == 503 and error_code(out_r) == "runner_needs_login",
                   f"expected 503 runner_needs_login, got {out_r.status_code} {out_r.text[:400]}")
        e = out_r.json()["error"]
        self.check(f"uv run scraper0 agent login {site_id}" in e.get("message", ""), f"no login hint: {e}")
        self.check(e.get("job_id"), f"a needs-login answer carries its job id: {e}")
        jobs.append(e["job_id"])
        session = (runner().get("sessions") or {}).get(site_id) or {}
        self.check(session.get("state") == "logged_out", f"the runner's session is {session}, not logged_out")

        self.at("every job is stored with no AI and none of the fixture's token values (GET /v1/jobs/{id})")
        for job_id, want in zip(jobs, ("succeeded", "succeeded", "succeeded", "failed"), strict=True):
            got = api.get(f"/v1/jobs/{job_id}")
            self.check(got.status_code == 200, f"GET /v1/jobs/{job_id}: {got.status_code}")
            job = got.json()["data"]
            self.check(job["status"] == want and job["kind"] == "site_lookup", f"job {job_id}: {job['status']}")
            result = job.get("result") or {}
            self.check(not result.get("ai"), f"job {job_id} has an ai block")
            if want == "succeeded":
                stats = (result.get("plan_run") or {}).get("stats") or {}
                self.check(stats.get("ai_calls") == 0 and result["plan_run"].get("session") == "ok",
                           f"job {job_id}: plan_run {str(result.get('plan_run'))[:300]}")
                self.check(result["runner"]["runner_id"], f"job {job_id} has no runner_id")
            else:
                self.check(job["error_code"] == "runner_needs_login", f"job {job_id}: {job['error_code']}")
            leaked = self.leaks(got.text)
            self.check(not leaked, f"job {job_id} contains {', '.join(leaked)}")

        self.at("observability: a runner_job_done line per job; no secret in the server log or the agent's output")
        for job_id in jobs:
            lines = self.wait_for(f"the runner_job_done line of {job_id}", lambda j=job_id: log_events(self.server_log, j),
                                  10)
            self.check(any(x.get("event") == "runner_job_done" for x in lines), f"no runner_job_done for {job_id}")
        refused = [x for x in log_events(self.server_log) if x.get("event") == "local_call_refused"]
        self.check(any(x.get("code") == "runner_rate_limited" for x in refused), "no runner_rate_limited refusal logged")
        server_out, agent_out = read(self.server_log), read(self.agent_log) + read(self.login_log)
        for name, text in (("server log", server_out), ("agent output", agent_out)):
            leaked = self.leaks(text)
            self.check(not leaked, f"the {name} contains {', '.join(leaked)}")
            self.check(token not in text, f"the {name} contains the runner token")
        self.check("Bill Gates" not in server_out, "the server log contains page content")
        for word in ("agent_started", "agent_claimed", "agent_job_done"):
            self.check(word in agent_out, f"the agent did not print {word!r}:\n{tail(agent_out)}")
        self.check(f"--pace-scale 0.01 applies only to {fixture_host}" in agent_out,
                   f"the agent did not say which sites --pace-scale applies to:\n{tail(agent_out)}")
        self.check(agent.poll() is None, f"the agent exited ({agent.returncode}) during the journey")

    def report_failure(self, e: BaseException) -> None:
        print(f"\nSMOKE FAILED at step: {self.step}\n{e}", file=sys.stderr, flush=True)
        for name, path in (("server", self.server_log), ("agent", self.agent_log), ("agent login", self.login_log),
                           ("fixture", self.fixture_log)):
            if path.is_file():
                print(f"--- last lines of the {name} output ---\n{tail(read(path), 25)}", file=sys.stderr, flush=True)


def ok_body(resp: httpx.Response) -> str | None:
    return resp.text if resp.status_code == 200 else None


def main() -> int:
    import shutil
    smoke = PlanSmoke()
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
