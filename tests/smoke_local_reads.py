"""Live smoke of the LinkedIn reads for sales0 (spec/roadmap.md Phase 3 gate step 4, slice E): the documented
commands against a real server process and a real headless Chromium, reading the synthetic LinkedIn site
(`tests/fake_linkedin.py`), driven over HTTP exactly as sales0's adapter does (spec/sales0-integration.md), with
content asserted. Never real LinkedIn: the only site the runner may open is the fixture on 127.0.0.1.

    uv run python tests/smoke_local_reads.py          # prints SMOKE OK, exit 0; or the failed step, exit 1

What it runs, all as child processes with an environment this script sets itself (it never reads `.env`; its
database is a fresh SQLite file in a temporary directory, never data/scraper0.db; its ports are free ones, never
5001 or 3000; the agent's home is a temporary `--home`, never ~/.scraper0/agent/):
  uv run alembic upgrade head; uv run scraper0 migrate
  uv run scraper0 create-tenant | create-api-key | create-runner-pairing
  uv run python tests/fake_linkedin.py --port N --autologin      the synthetic site (127.0.0.1 only)
  uv run scraper0 serve                                          on a free port
  uv run scraper0 agent pair CODE --server URL --home TMP
  uv run scraper0 agent login SITE --headless --browser chromium --allow-host 127.0.0.1:N --home TMP
  uv run scraper0 agent run --headless --browser chromium --long-poll --pace-scale 0.02 --allow-host 127.0.0.1:N
      --home TMP
then, with the API key, `run_as` and `timeout_s: 0` (202, then `GET /v1/jobs/{id}`):
  search_posts ("ai trainer", 6 posts, 2 permalinks) → 6 posts, a URN permalink, an lnkd.in copied_url, 1 page
  load, the page's clipboard never called; recent_activity (williamhgates) → 5 posts; company_page_text (microsoft)
  → "Software Development"; and, synchronously, each safety stop the fixture can show: a rate limit (503
  site_rate_limited with the posts read before it; the next call 429 `limit: "cooldown"` with Retry-After), a
  captcha (503 site_captcha), a security check (503 site_checkpoint), the session cookie deleted mid-run (503
  runner_needs_login) and then missing (503 runner_session_missing, nothing opened); `agent login` again; calls
  until the 12 page loads of the day are spent (429 `limit: "page_loads"`).

The site (at the fixture's base URL), its six plans from the shipped JSON files (`run_on: local`), their locks, a
3 s pacing interval and 12 page loads a day are set up, and each cool-down cleared, through the service functions
(an API key cannot administer actions). Every child process is stopped on the way out."""
from __future__ import annotations

import json
import sys
import time

import httpx
from smoke_local_plans import PlanSmoke, ok_body
from smoke_local_runner import CODE_RE, SmokeFailure, error_code, last_line, log_events, read, signal_group, tail

TENANT = "smoke"
EMAIL = "runner@smoke.test"
PACE_S = 3
PAGE_LOADS = 12
PACE_SCALE = "0.02"
PLANS = (("read_profile", "profile"), ("read_company", "company"), ("search_people", "person"),
         ("search_posts", "post"), ("recent_activity", "post"), ("company_page_text", "company_page"))
LONG_POLL_S = 25                 # agent.loop.LONG_POLL_S: how long one claim of `agent run --long-poll` waits
OVERALL_BUDGET_S = 600           # a hard stop for the whole run (a healthy run takes about two minutes)

SETUP = """
import json, sys
from scraper0 import site_plans
from scraper0.services import sites
data, _ = sites.create_site(sys.argv[1], None)
site_id = data["site_id"]
for name, entity in json.loads(sys.argv[2]):
    plan = site_plans.load("linkedin-com", name)          # the shipped file, unchanged
    made = sites.create_action(site_id, {"name": name, "entity": entity, "plan": plan, "run_on": "local"}, None)
    assert made["run_on"] == "local", made
    sites.lock_version(site_id, name, 1, "smoke")
sites.patch_site(site_id, {"pacing": {"min_interval_s": int(sys.argv[3]), "daily_page_loads": int(sys.argv[4])}})
print(site_id)
"""

CLEAR = """
import sys
from sqlalchemy import select
from scraper0.db.models import User
from scraper0.db.session import session_scope
from scraper0.services import pacing
with session_scope() as s:
    user_id = s.scalar(select(User.id).where(User.email == sys.argv[1]))
    assert user_id, "no such person"
    pacing.clear_cooldown(s, user_id, sys.argv[2], tuple(sys.argv[3:]))
print("cleared")
"""


class ReadsSmoke(PlanSmoke):
    def __init__(self):
        super().__init__()
        self.jobs: list[tuple[str, str]] = []          # (job id, the status it must end with)

    def at(self, step: str) -> None:
        self.step = step
        if time.monotonic() - self.started > OVERALL_BUDGET_S:
            raise SmokeFailure(step, f"the smoke passed its {OVERALL_BUDGET_S}s budget")
        print(f"[smoke {time.monotonic() - self.started:5.1f}s] {step}", flush=True)

    # ---------------------------------------------------------------- set-up
    def main(self) -> None:
        base = f"http://127.0.0.1:{self.port}"
        fixture = f"http://127.0.0.1:{self.fixture_port}"
        fixture_host = f"127.0.0.1:{self.fixture_port}"
        self.check(self.port not in (5001, 3000) and self.fixture_port not in (5001, 3000), "a reserved port was picked")
        self.check(str(self.home).startswith(str(self.tmp)), "the agent's home is not the temporary directory")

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

        self.at(f"set up the site, its six plans (shipped JSON, run_on local), the locks, {PACE_S} s pacing and "
                f"{PAGE_LOADS} page loads a day")
        site_id = last_line(self.must("python", "-c", SETUP, fixture, json.dumps(PLANS), str(PACE_S),
                                      str(PAGE_LOADS)).stdout)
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

    # ---------------------------------------------------------------- the runner's processes
    def login(self, site_id: str, fixture_host: str) -> None:
        done = self.run("scraper0", "agent", "login", site_id, "--headless", "--browser", "chromium", "--timeout", "60",
                        "--allow-host", fixture_host, "--home", str(self.home), timeout=120)
        with open(self.login_log, "a") as f:
            f.write(f"{done.stdout}\n--- stderr ---\n{done.stderr}\n")
        self.check(done.returncode == 0, f"agent login exited {done.returncode}:\n{tail(done.stdout)}\n"
                                         f"{tail(done.stderr)}")
        self.check(f"signed in: this runner will read {site_id} as you" in done.stdout
                   or f"already signed in to {site_id}" in done.stdout, f"agent login said: {tail(done.stdout)}")

    def start_agent(self, fixture_host: str):
        return self.spawn("agent", self.agent_log, "scraper0", "agent", "run", "--headless", "--browser", "chromium",
                          "--long-poll", "--pace-scale", PACE_SCALE, "--allow-host", fixture_host,
                          "--home", str(self.home))

    def stop_agent(self, agent) -> None:
        """Stop the agent this script started (and its Chromium), as Ctrl-C would, so `agent login` can use the
        profile."""
        if agent.poll() is None:
            signal_group(agent, 2)                     # SIGINT: the agent's own clean stop
            try:
                agent.wait(timeout=20)
            except Exception:  # noqa: BLE001 - then the hard way
                signal_group(agent, 9)
                agent.wait(timeout=5)
        self.children = [(n, p) for n, p in self.children if p is not agent]
        # The stopped agent's long-poll claim (up to 25 s, agent.loop.LONG_POLL_S) is still waiting on the server,
        # which does not notice the closed connection: a job queued now would be handed to it and end runner_lost.
        # Wait it out (reported as a finding of slice E; services/runners.claim, api/routes_runner.claim).
        time.sleep(LONG_POLL_S + 2)

    def clear(self, site_id: str, *kinds: str) -> None:
        """End a cool-down through the service function (pacing.clear_cooldown), as an admin would."""
        out = self.must("python", "-c", CLEAR, EMAIL, site_id, *kinds)
        self.check("cleared" in out.stdout, f"the cool-down was not cleared: {tail(out.stdout)}")

    # ---------------------------------------------------------------- the journey
    def journey(self, api: httpx.Client, base: str, fixture: str, fixture_host: str, site_id: str, code: str):
        def runner() -> dict:
            got = api.get("/v1/runners")
            self.check(got.status_code == 200, f"GET /v1/runners answered {got.status_code}: {got.text[:300]}")
            rows = got.json()["data"]
            self.check(len(rows) == 1, f"expected one runner, got {len(rows)}")
            return rows[0]

        def pacing_now() -> dict:
            return (runner().get("pacing") or {}).get(site_id) or {}

        def post(action: str, data: dict, timeout_s: int) -> httpx.Response:
            """One call; a 429 `limit: "interval"` is waited out and the same call sent again, as sales0 does."""
            for _ in range(10):
                r = api.post(f"/v2/sites/{site_id}/actions/{action}/read",
                             json={"input": data, "run_as": EMAIL, "timeout_s": timeout_s})
                if r.status_code == 429 and (r.json().get("error") or {}).get("limit") == "interval":
                    wait = r.json()["error"]["retry_after_s"]
                    self.check(r.headers.get("Retry-After") == str(wait), f"no Retry-After on the 429: {r.headers}")
                    time.sleep(wait + 0.3)
                    continue
                return r
            self.fail(f"{action} stayed paced")

        def poll(job_id: str, within_s: float = 240) -> dict:
            deadline = time.monotonic() + within_s
            while time.monotonic() < deadline:
                got = api.get(f"/v1/jobs/{job_id}")
                self.check(got.status_code == 200, f"GET /v1/jobs/{job_id}: {got.status_code} {got.text[:300]}")
                job = got.json()["data"]
                if job["status"] in ("succeeded", "failed", "cancelled"):
                    return job
                time.sleep(0.5)
            self.fail(f"job {job_id} did not end within {within_s:g}s\nagent:\n{tail(read(self.agent_log))}")

        def run_async(action: str, data: dict) -> dict:
            """sales0's way: timeout_s 0 → 202 {job_id} at once → poll to succeeded → the job."""
            t0 = time.monotonic()
            r = post(action, data, 0)
            self.check(r.status_code == 202, f"{action} answered {r.status_code}, not 202: {r.text[:600]}")
            self.check(time.monotonic() - t0 < 10, f"the asynchronous submit of {action} took too long")
            job_id = r.json()["data"]["job_id"]
            job = poll(job_id)
            self.check(job["status"] == "succeeded", f"{action} job {job['status']} {job.get('error_code')}: "
                                                     f"{job.get('error')}\nagent:\n{tail(read(self.agent_log))}")
            self.check(job["kind"] == "site_lookup" and not (job["result"] or {}).get("ai"), f"job {job_id}: {job}")
            self.jobs.append((job_id, "succeeded"))
            print(f"[smoke] {action} succeeded in {time.monotonic() - t0:.1f}s, usage {job['result'].get('usage')}",
                  flush=True)
            return job

        def stopped(action: str, data: dict, code: str, kind: str | None, cooldown: bool) -> dict:
            """A synchronous call the runner stops: 503 `code` with safety, usage (and partial when any), the job
            failed with the same; → the error body."""
            r = post(action, data, 120)
            self.check(r.status_code == 503 and error_code(r) == code,
                       f"expected 503 {code}, got {r.status_code} {r.text[:600]}\nagent:\n{tail(read(self.agent_log))}")
            e = r.json()["error"]
            self.check(e.get("job_id") and isinstance(e.get("usage"), dict), f"the 503 lacks job_id or usage: {e}")
            safety = e.get("safety") or {}
            self.check(safety.get("kind") == kind, f"safety.kind is {safety.get('kind')!r}, not {kind!r}: {e}")
            if cooldown:
                wait = safety.get("retry_after_s")
                self.check(safety.get("cooldown_until") and isinstance(wait, int) and wait > 0
                           and r.headers.get("Retry-After") == str(wait),
                           f"no cool-down or Retry-After: {safety} {r.headers.get('Retry-After')}")
                self.check("paused until" in e.get("message", ""), f"the message names no pause: {e.get('message')}")
            job = poll(e["job_id"], 10)
            self.check(job["status"] == "failed" and job["error_code"] == code, f"job {e['job_id']}: {job}")
            self.check((job["result"] or {}).get("usage") == e["usage"], f"the job's usage differs: {job['result']}")
            self.jobs.append((e["job_id"], "failed"))
            print(f"[smoke] {action} stopped {code}, usage {e['usage']}", flush=True)
            return e

        def control(path: str, body: dict | None = None) -> None:
            r = httpx.post(fixture + path, content=json.dumps(body) if body is not None else "", timeout=5)
            self.check(r.status_code == 200, f"POST {path} answered {r.status_code}: {r.text[:200]}")

        # ------------------------------------------------------------ the runner, as the person sets it up
        self.at("the six locked plans are local and published; pacing 3 s and 12 page loads a day")
        site = api.get(f"/v2/sites/{site_id}")
        self.check(site.status_code == 200, f"GET /v2/sites/{site_id}: {site.status_code} {site.text[:300]}")
        sd = site.json()["data"]
        self.check(sd["has_sign_in"] is True and sd["pacing"]["min_interval_s"] == PACE_S
                   and sd["pacing"]["daily_page_loads"] == PAGE_LOADS, f"site pacing: {sd.get('pacing')}")
        got = {a["name"]: (a["run_on"], a["status"]) for a in sd["actions"]}
        self.check(got == {name: ("local", "locked") for name, _ in PLANS}, f"actions: {got}")

        self.at("scraper0 agent pair")
        paired = self.must("scraper0", "agent", "pair", code, "--server", base, "--name", "Smoke machine",
                           "--home", str(self.home))
        self.check(EMAIL in paired.stdout, f"pair did not print the account: {paired.stdout}")
        token = json.loads((self.home / "config.json").read_text())["token"]
        self.check(token.startswith("s0r_") and token not in paired.stdout + paired.stderr, "the token was printed")

        self.at("scraper0 agent login (headless; the fixture's sign-in page submits itself)")
        self.login(site_id, fixture_host)

        self.at(f"scraper0 agent run --headless --long-poll --pace-scale {PACE_SCALE} (in the background)")
        agent = self.start_agent(fixture_host)

        def online():
            if agent.poll() is not None:
                self.fail(f"the agent exited ({agent.returncode}) before it went online:\n{tail(read(self.agent_log))}")
            return runner()["status"] == "online"
        self.wait_for("the runner going online", online, 60)
        r = runner()
        self.check(((r.get("sessions") or {}).get(site_id) or {}).get("state") == "ok", f"sessions: {r.get('sessions')}")
        self.check(pacing_now().get("cooldown") is None and pacing_now().get("page_loads_today", 0) == 0,
                   f"pacing before any call: {pacing_now()}")

        # ------------------------------------------------------------ the three reads sales0 needs
        self.at("search_posts (\"ai trainer\", max_posts 6, max_permalinks 2), timeout_s 0 → 202 → polled")
        job = run_async("search_posts", {"keywords": "ai trainer", "max_posts": 6, "max_permalinks": 2})
        out, usage = job["result"]["data"], job["result"]["usage"]
        posts = out.get("posts") or []
        self.check(len(posts) == 6, f"expected 6 posts, got {len(posts)}: {str(out)[:600]}")
        self.check(all(p.get("author_name") and p.get("text") for p in posts),
                   f"a post without author or text: {[(p.get('author_name'), (p.get('text') or '')[:40]) for p in posts]}")
        self.check(usage.get("page_loads") == 1 and out.get("page_loads") == 1, f"page loads: {usage} {out.get('page_loads')}")
        urn = [p for p in posts if "/feed/update/urn:li:activity:" in (p.get("url") or "")]
        short = [p for p in posts if ((p.get("raw_card") or {}).get("copied_url") or "").startswith("https://lnkd.in/")]
        self.check(len(urn) == 1 and urn[0]["link_kind"] == "post", f"URN permalinks: {[p.get('url') for p in posts]}")
        self.check(len(short) == 1, f"lnkd.in copied links: {[(p.get('raw_card') or {}).get('copied_url') for p in posts]}")
        self.check(out.get("permalinks_found") == 2 and out.get("short_links") == 1 and out.get("stop_reason") == "cap",
                   f"search_posts counters: {({k: v for k, v in out.items() if k != 'posts'})}")
        calls = httpx.get(fixture + "/__control/clipboard_calls", timeout=5).json()
        self.check(calls == [], f"the page's own clipboard was called: {calls}")

        self.at("recent_activity (profile williamhgates) after the interval")
        out = run_async("recent_activity", {"profile": "williamhgates"})["result"]["data"]
        self.check(len(out.get("posts") or []) == 5, f"recent_activity posts: {len(out.get('posts') or [])}")
        self.check(out.get("activity_url") == f"{fixture}/in/williamhgates/recent-activity/all/",
                   f"activity_url: {out.get('activity_url')}")

        self.at("company_page_text (microsoft)")
        out = run_async("company_page_text", {"company": "microsoft"})["result"]["data"]
        self.check("Software Development" in (out.get("text") or ""), f"company text: {(out.get('text') or '')[:400]}")
        self.check(out.get("title") and out.get("url", "").startswith(f"{fixture}/company/microsoft"),
                   f"company page: title={out.get('title')!r} url={out.get('url')!r}")
        self.check(pacing_now().get("page_loads_today") == 3, f"page loads after three reads: {pacing_now()}")

        # ------------------------------------------------------------ safety stops, on the fake site only
        self.at("the fixture rate-limits after 1 call; search_posts → 503 site_rate_limited with partial posts")
        control("/__control/safety", {"kind": "rate_limit", "after": 1})
        e = stopped("search_posts", {"keywords": "ai trainer", "max_posts": 8, "max_permalinks": 0},
                    "site_rate_limited", "rate_limited", cooldown=True)
        kept = ((e.get("partial") or {}).get("output") or {}).get("posts") or []
        self.check(len(kept) >= 1 and all(p.get("author_name") for p in kept),
                   f"the posts read before the stop are not kept: {str(e.get('partial'))[:400]}")
        print(f"[smoke] kept {len(kept)} posts from the stopped pass", flush=True)
        self.check(pacing_now().get("cooldown", {}).get("kind") == "rate_limited", f"/v1/runners: {pacing_now()}")

        self.at("the next call at once → 429 runner_rate_limited, limit cooldown, with Retry-After")
        r = api.post(f"/v2/sites/{site_id}/actions/company_page_text/read",
                     json={"input": {"company": "microsoft"}, "run_as": EMAIL, "timeout_s": 0})
        self.check(r.status_code == 429 and error_code(r) == "runner_rate_limited", f"got {r.status_code} {r.text[:400]}")
        e = r.json()["error"]
        self.check(e.get("limit") == "cooldown" and e.get("cooldown_kind") == "rate_limited" and "job_id" not in e
                   and r.headers.get("Retry-After") == str(e.get("retry_after_s")) and 0 < e["retry_after_s"] <= 900,
                   f"the cool-down refusal: {e} Retry-After={r.headers.get('Retry-After')}")

        self.at("clear the cool-down (service function) and the fixture; a captcha → 503 site_captcha")
        control("/__control/reset")
        self.clear(site_id, "rate_limited")
        control("/__control/safety", {"kind": "captcha"})
        stopped("company_page_text", {"company": "microsoft"}, "site_captcha", "captcha", cooldown=True)

        self.at("cleared; a security check → 503 site_checkpoint")
        control("/__control/reset")
        self.clear(site_id, "captcha")
        control("/__control/safety", {"kind": "checkpoint"})
        e = stopped("company_page_text", {"company": "microsoft"}, "site_checkpoint", "checkpoint", cooldown=True)
        self.check("/checkpoint/challenge/" in (e["safety"].get("url") or ""), f"checkpoint url: {e['safety']}")

        self.at("cleared; the session cookie deleted mid-run → 503 runner_needs_login")
        control("/__control/reset")
        self.clear(site_id, "checkpoint")
        control("/__control/drop_cookie")
        stopped("company_page_text", {"company": "microsoft"}, "runner_needs_login", "logout", cooldown=True)
        session = ((runner().get("sessions") or {}).get(site_id) or {}).get("state")
        self.check(session == "logged_out", f"the runner's session is {session}, not logged_out")

        self.at("cleared; the cookie is gone → 503 runner_session_missing, nothing opened, no cool-down")
        self.clear(site_id, "logout")
        loads = pacing_now().get("page_loads_today")
        hits_before = httpx.get(fixture + "/__control/state", timeout=5).json()["voyager_calls"]
        e = stopped("company_page_text", {"company": "microsoft"}, "runner_session_missing", "session_missing",
                    cooldown=False)
        self.check(e["usage"].get("page_loads") == 0, f"a missing session opened a page: {e['usage']}")
        self.check(pacing_now().get("page_loads_today") == loads and pacing_now().get("cooldown") is None,
                   f"a missing session was charged or paused: {pacing_now()}")
        self.check(httpx.get(fixture + "/__control/state", timeout=5).json()["voyager_calls"] == hits_before,
                   "the fixture saw a page load for a missing session")

        self.at("stop the agent, scraper0 agent login again, start the agent again")
        self.stop_agent(agent)
        self.login(site_id, fixture_host)
        agent = self.start_agent(fixture_host)
        self.wait_for("the runner going online again", online, 60)
        session = ((runner().get("sessions") or {}).get(site_id) or {}).get("state")
        self.check(session == "ok" and pacing_now().get("cooldown") is None, f"after login: {session} {pacing_now()}")

        self.at(f"calls until the {PAGE_LOADS} page loads of the day are spent → 429 limit page_loads")
        used = pacing_now().get("page_loads_today")
        self.check(isinstance(used, int) and 0 < used < PAGE_LOADS, f"page loads so far: {pacing_now()}")
        for _ in range(PAGE_LOADS - used):
            run_async("company_page_text", {"company": "microsoft"})
        self.check(pacing_now() == {"page_loads_today": PAGE_LOADS, "page_loads_cap": PAGE_LOADS, "cooldown": None},
                   f"pacing when spent: {pacing_now()}")
        r = post("company_page_text", {"company": "microsoft"}, 0)
        self.check(r.status_code == 429 and error_code(r) == "runner_rate_limited", f"got {r.status_code} {r.text[:400]}")
        e = r.json()["error"]
        self.check(e.get("limit") == "page_loads" and "job_id" not in e
                   and r.headers.get("Retry-After") == str(e.get("retry_after_s")) and 0 < e["retry_after_s"] <= 86_400,
                   f"the page budget refusal: {e} Retry-After={r.headers.get('Retry-After')}")
        self.check(f"{PAGE_LOADS} page loads per person a day" in e.get("message", ""), f"message: {e.get('message')}")

        # ------------------------------------------------------------ what was kept, and what was logged
        self.at("every job: a runner_job_done line, and none of the fixture's token values in GET /v1/jobs/{id}")
        for job_id, want in self.jobs:
            got = api.get(f"/v1/jobs/{job_id}")
            self.check(got.status_code == 200 and got.json()["data"]["status"] == want,
                       f"job {job_id}: {got.status_code} {got.text[:300]}")
            leaked = self.leaks(got.text)
            self.check(not leaked, f"job {job_id} contains {', '.join(leaked)}")
            lines = self.wait_for(f"the runner_job_done line of {job_id}", lambda j=job_id: log_events(self.server_log, j),
                                  10)
            self.check(any(x.get("event") == "runner_job_done" for x in lines), f"no runner_job_done for {job_id}")
        server_out, agent_out = read(self.server_log), read(self.agent_log) + read(self.login_log)
        for name, text in (("server log", server_out), ("agent output", agent_out)):
            leaked = self.leaks(text)
            self.check(not leaked, f"the {name} contains {', '.join(leaked)}")
            self.check(token not in text, f"the {name} contains the runner token")
        self.check(f"--pace-scale {PACE_SCALE} applies only to {fixture_host}" in agent_out,
                   f"the agent did not say which sites --pace-scale applies to:\n{tail(agent_out)}")
        for code_ in ("site_rate_limited", "site_captcha", "site_checkpoint", "runner_needs_login",
                      "runner_session_missing"):
            self.check(code_ in agent_out, f"the agent printed nothing for {code_}")
        self.check(agent.poll() is None, f"the agent exited ({agent.returncode}) during the journey")
        print(f"[smoke] {len(self.jobs)} jobs checked", flush=True)


def main() -> int:
    import shutil
    smoke = ReadsSmoke()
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
