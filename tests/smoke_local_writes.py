"""Live smoke of the LinkedIn company-page writes for content0 (spec/roadmap.md Phase 5 gate step 4, slice E): the
documented commands against a real server process and a real headless Chromium, on the synthetic LinkedIn site
(`tests/fake_linkedin.py` with its company-admin half, `tests/fake_linkedin_admin.py`), driven over HTTP as content0
does (an API key, `run_as`, an `Idempotency-Key`), with content asserted. Never real LinkedIn: the only site the
runner may open is the fixture on 127.0.0.1.

    uv run python tests/smoke_local_writes.py          # prints SMOKE OK, exit 0; or the failed step, exit 1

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
then, with the API key and `run_as`: list_admin_pages → SmallTech Test; list_scheduled_posts (smalltech-test) → the
seeded posts with scheduled_at; a dry run of schedule_post → stopped_at "commit" and the fixture's commits() 0;
schedule_post (10 days ahead on a quarter hour, Idempotency-Key smoke-1, timeout_s 0) → 202 → succeeded with a
post_id; the same key → replayed; list_scheduled_posts shows it; delete_scheduled_post → deleted, again →
already_absent; page othercorp → 422 not_page_admin with a capture whose screenshot is image/jpeg; the fixture's
`fail after_commit hidden` and a new key → 409 outcome_unknown; a scheduled_at 30 minutes ahead → 422 invalid_input
with no job. Every job has a runner_job_done line in the server log; no job, event or evidence holds a fixture token.

The site (at the fixture's base URL), its four Phase 5 plans from the shipped JSON files (`run_on: local`), their
locks and a 3 s pacing interval are set up through the service functions (an API key cannot administer actions).
The fixture's knobs and records are read and set over its `/__control/…` endpoints. Every child process is stopped
on the way out."""
from __future__ import annotations

import json
import sys
import time
from datetime import datetime, timedelta, timezone

import httpx
from smoke_local_plans import PlanSmoke, ok_body
from smoke_local_runner import CODE_RE, SmokeFailure, error_code, last_line, log_events, read, tail

TENANT = "smoke"
EMAIL = "runner@smoke.test"
PACE_S = 3
PACE_SCALE = "0.02"
PLANS = (("list_admin_pages", "admin_page"), ("list_scheduled_posts", "scheduled_post"),
         ("schedule_post", "scheduled_post"), ("delete_scheduled_post", "scheduled_post"))
PAGE = "smalltech-test"
PAGE_ID = "90001"
OVERALL_BUDGET_S = 600           # a hard stop for the whole run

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
sites.patch_site(site_id, {"pacing": {"min_interval_s": int(sys.argv[3])}})
print(site_id)
"""


def when(days: float = 10, minutes: int = 0) -> str:
    """A time `days` ahead (plus `minutes`), on a quarter hour, as canonical UTC."""
    t = datetime.now(timezone.utc) + timedelta(days=days, minutes=minutes)
    t = t.replace(minute=(t.minute // 15) * 15, second=0, microsecond=0)
    return t.strftime("%Y-%m-%dT%H:%M:00Z")


class WritesSmoke(PlanSmoke):
    def __init__(self):
        super().__init__()
        self.jobs: list[str] = []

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

        self.at(f"set up the site, its four Phase 5 plans (shipped JSON, run_on local), the locks, {PACE_S} s pacing")
        site_id = last_line(self.must("python", "-c", SETUP, fixture, json.dumps(PLANS), str(PACE_S)).stdout)
        self.check(site_id == f"127-0-0-1-{self.fixture_port}", f"unexpected site id {site_id!r}")

        self.at("start the server (scraper0 serve)")
        self.spawn("server", self.server_log, "scraper0", "serve")
        self.wait_for("the server's health check", lambda: httpx.get(base + "/api/health", timeout=2).status_code == 200,
                      45)

        api = httpx.Client(base_url=base, headers={"X-API-Key": key}, timeout=400)
        try:
            self.journey(api, base, fixture, fixture_host, site_id, code)
        finally:
            api.close()

    # ---------------------------------------------------------------- the journey
    def journey(self, api: httpx.Client, base: str, fixture: str, fixture_host: str, site_id: str, code: str):
        def runner() -> dict:
            got = api.get("/v1/runners")
            self.check(got.status_code == 200, f"GET /v1/runners answered {got.status_code}: {got.text[:300]}")
            rows = got.json()["data"]
            self.check(len(rows) == 1, f"expected one runner, got {len(rows)}")
            return rows[0]

        def agent_tail() -> str:
            return f"\nagent:\n{tail(read(self.agent_log))}"

        def paced(send) -> httpx.Response:
            """One call; a 429 `limit: "interval"` is waited out and the same call sent again, as content0 does."""
            for _ in range(10):
                r = send()
                if r.status_code == 429 and (r.json().get("error") or {}).get("limit") == "interval":
                    wait = r.json()["error"]["retry_after_s"]
                    self.check(r.headers.get("Retry-After") == str(wait), f"no Retry-After on the 429: {r.headers}")
                    time.sleep(wait + 0.3)
                    continue
                return r
            self.fail("the call stayed paced")

        def read_call(action: str, data: dict, timeout_s: int = 0) -> httpx.Response:
            return paced(lambda: api.post(f"/v2/sites/{site_id}/actions/{action}/read",
                                          json={"input": data, "run_as": EMAIL, "timeout_s": timeout_s}))

        def write_call(action: str, data: dict, idem: str, timeout_s: int) -> httpx.Response:
            return paced(lambda: api.post(f"/v2/sites/{site_id}/actions/{action}/write",
                                          json={"input": data, "run_as": EMAIL, "timeout_s": timeout_s},
                                          headers={"Idempotency-Key": idem}))

        def poll(job_id: str, within_s: float = 300) -> dict:
            deadline = time.monotonic() + within_s
            while time.monotonic() < deadline:
                got = api.get(f"/v1/jobs/{job_id}")
                self.check(got.status_code == 200, f"GET /v1/jobs/{job_id}: {got.status_code} {got.text[:300]}")
                job = got.json()["data"]
                if job["status"] in ("succeeded", "failed", "cancelled"):
                    return job
                time.sleep(0.5)
            self.fail(f"job {job_id} did not end within {within_s:g}s{agent_tail()}")

        def read_async(action: str, data: dict) -> dict:
            """timeout_s 0 → 202 {job_id} → polled to succeeded → the job's data."""
            t0 = time.monotonic()
            r = read_call(action, data)
            self.check(r.status_code == 202, f"{action} answered {r.status_code}, not 202: {r.text[:600]}")
            job_id = r.json()["data"]["job_id"]
            job = poll(job_id)
            self.check(job["status"] == "succeeded", f"{action} job {job['status']} {job.get('error_code')}: "
                                                     f"{job.get('error')}{agent_tail()}")
            self.jobs.append(job_id)
            print(f"[smoke] {action} succeeded in {time.monotonic() - t0:.1f}s, usage {job['result'].get('usage')}",
                  flush=True)
            return job["result"]["data"]

        def fixture_get(path: str):
            r = httpx.get(fixture + path, timeout=5)
            self.check(r.status_code == 200, f"GET {path} answered {r.status_code}: {r.text[:200]}")
            return r.json()

        def fixture_post(path: str, body: dict) -> None:
            r = httpx.post(fixture + path, content=json.dumps(body), timeout=5)
            self.check(r.status_code == 200, f"POST {path} answered {r.status_code}: {r.text[:200]}")

        def job_total() -> int:
            got = api.get("/v1/jobs", params={"limit": 200})
            self.check(got.status_code == 200, f"GET /v1/jobs: {got.status_code} {got.text[:300]}")
            return len(got.json()["data"])

        # ------------------------------------------------------------ the runner, as the person sets it up
        self.at("the four locked plans are local; pacing 3 s")
        site = api.get(f"/v2/sites/{site_id}")
        self.check(site.status_code == 200, f"GET /v2/sites/{site_id}: {site.status_code} {site.text[:300]}")
        sd = site.json()["data"]
        self.check(sd["has_sign_in"] is True and sd["pacing"]["min_interval_s"] == PACE_S, f"site: {sd.get('pacing')}")
        got = {a["name"]: (a["run_on"], a["status"]) for a in sd["actions"]}
        self.check(got == {name: ("local", "locked") for name, _ in PLANS}, f"actions: {got}")

        self.at("scraper0 agent pair")
        paired = self.must("scraper0", "agent", "pair", code, "--server", base, "--name", "Smoke machine",
                           "--home", str(self.home))
        self.check(EMAIL in paired.stdout, f"pair did not print the account: {paired.stdout}")
        token = json.loads((self.home / "config.json").read_text())["token"]
        self.check(token.startswith("s0r_") and token not in paired.stdout + paired.stderr, "the token was printed")

        self.at("scraper0 agent login (headless; the fixture's sign-in page submits itself)")
        done = self.run("scraper0", "agent", "login", site_id, "--headless", "--browser", "chromium", "--timeout", "60",
                        "--allow-host", fixture_host, "--home", str(self.home), timeout=120)
        with open(self.login_log, "a") as f:
            f.write(f"{done.stdout}\n--- stderr ---\n{done.stderr}\n")
        self.check(done.returncode == 0, f"agent login exited {done.returncode}:\n{tail(done.stdout)}\n"
                                         f"{tail(done.stderr)}")
        self.check(f"signed in: this runner will read {site_id} as you" in done.stdout
                   or f"already signed in to {site_id}" in done.stdout, f"agent login said: {tail(done.stdout)}")

        self.at(f"scraper0 agent run --headless --long-poll --pace-scale {PACE_SCALE} (in the background)")
        agent = self.spawn("agent", self.agent_log, "scraper0", "agent", "run", "--headless", "--browser", "chromium",
                           "--long-poll", "--pace-scale", PACE_SCALE, "--allow-host", fixture_host,
                           "--home", str(self.home))

        def online():
            if agent.poll() is not None:
                self.fail(f"the agent exited ({agent.returncode}) before it went online:{agent_tail()}")
            return runner()["status"] == "online"
        self.wait_for("the runner going online", online, 60)
        self.check(fixture_get("/__control/commits") == [], "the fixture saw a commit before any call")

        # ------------------------------------------------------------ the two lookups
        self.at("list_admin_pages → SmallTech Test")
        out = read_async("list_admin_pages", {})
        names = [p.get("name") for p in out.get("pages") or []]
        self.check("SmallTech Test" in names, f"list_admin_pages pages: {out.get('pages')}")
        self.check("OtherCorp" not in names, f"a page without a role is listed: {names}")

        self.at(f"list_scheduled_posts ({PAGE}) → the seeded posts with scheduled_at")
        seeded = fixture_get(f"/__control/scheduled?page_id={PAGE_ID}")
        out = read_async("list_scheduled_posts", {"page": PAGE})
        posts = out.get("posts") or []
        self.check((out.get("page") or {}).get("name") == "SmallTech Test", f"page: {out.get('page')}")
        self.check(len(posts) == len(seeded) and len(posts) >= 6, f"{len(posts)} posts, the fixture has {len(seeded)}")
        self.check(all(p.get("post_id") and p.get("scheduled_at") for p in posts),
                   f"a post without post_id or scheduled_at: {[(p.get('post_id'), p.get('scheduled_at')) for p in posts]}")
        self.check({p["post_id"] for p in posts} == {p["post_id"] for p in seeded},
                   "the listed post ids differ from the fixture's")

        # ------------------------------------------------------------ a dry run
        text = "scraper0 smoke post, please ignore"
        first = {"page": PAGE, "text": text, "scheduled_at": when(10)}
        self.at("a dry run of schedule_post → stopped_at commit, the fixture's commits() 0")
        r = paced(lambda: api.post(f"/v2/sites/{site_id}/actions/schedule_post/versions/1/dry-run",
                                   json={"input": first, "run_as": EMAIL, "timeout_s": 240}))
        self.check(r.status_code in (200, 202), f"dry run answered {r.status_code}: {r.text[:600]}{agent_tail()}")
        d = r.json()["data"]
        job = poll(d["job_id"])
        self.jobs.append(d["job_id"])
        self.check(job["status"] == "succeeded", f"dry run job: {job.get('error_code')} {job.get('error')}{agent_tail()}")
        dry = job["result"]["data"]
        self.check(dry.get("dry_run") is True and dry.get("stopped_at") == "commit", f"dry run: {dry}")
        self.check(fixture_get("/__control/commits") == [], "a dry run committed on the fixture")
        print(f"[smoke] dry run shown {dry.get('shown')}", flush=True)

        # ------------------------------------------------------------ the write, then its replay
        self.at("schedule_post (10 days ahead, Idempotency-Key smoke-1, timeout_s 0) → 202 → succeeded")
        r = write_call("schedule_post", first, "smoke-1", 0)
        self.check(r.status_code == 202, f"schedule_post answered {r.status_code}, not 202: {r.text[:600]}")
        d = r.json()["data"]
        self.check(d.get("idempotency_key") == "smoke-1" and d.get("replayed") is False, f"the 202: {d}")
        job_id = d["job_id"]
        job = poll(job_id)
        self.jobs.append(job_id)
        self.check(job["status"] == "succeeded", f"schedule_post job: {job.get('error_code')} {job.get('error')}"
                                                 f"{agent_tail()}")
        out = job["result"]["data"]
        post_id = out.get("post_id")
        self.check(bool(post_id) and out.get("verified") is True, f"schedule_post output: {out}")
        self.check(datetime.fromisoformat(str(out.get("scheduled_at")).replace("Z", "+00:00"))
                   == datetime.fromisoformat(first["scheduled_at"].replace("Z", "+00:00")),
                   f"scheduled_at {out.get('scheduled_at')} is not the time asked for ({first['scheduled_at']})")
        self.check((job["result"].get("write") or {}).get("committed") is True, f"write: {job['result'].get('write')}")
        commits = fixture_get("/__control/commits")
        self.check([c["kind"] for c in commits] == ["schedule"] and commits[0]["post_id"] == post_id,
                   f"the fixture's commits: {commits}")
        self.check(any(p["post_id"] == post_id and p["text"].startswith(text)
                       for p in fixture_get(f"/__control/scheduled?page_id={PAGE_ID}")),
                   "the fixture does not hold the scheduled post")
        print(f"[smoke] scheduled {post_id} at {out.get('scheduled_at')}", flush=True)

        self.at("the same key → replayed: true, no job")
        before = job_total()
        r = write_call("schedule_post", first, "smoke-1", 60)
        self.check(r.status_code == 200, f"the replay answered {r.status_code}: {r.text[:600]}")
        d = r.json()["data"]
        self.check(d.get("replayed") is True and d.get("job_id") == job_id and d["output"]["post_id"] == post_id,
                   f"the replay: {d}")
        self.check(job_total() == before and len(fixture_get("/__control/commits")) == 1, "the replay ran again")

        self.at("list_scheduled_posts shows it")
        out = read_async("list_scheduled_posts", {"page": PAGE})
        mine = [p for p in out.get("posts") or [] if p.get("post_id") == post_id]
        self.check(len(mine) == 1, f"the new post is not listed: {[p.get('post_id') for p in out.get('posts') or []]}")

        # ------------------------------------------------------------ delete, twice
        self.at("delete_scheduled_post → deleted: true")
        r = write_call("delete_scheduled_post", {"page": PAGE, "post_id": post_id}, "smoke-del-1", 300)
        self.check(r.status_code in (200, 202), f"delete answered {r.status_code}: {r.text[:600]}{agent_tail()}")
        d = r.json()["data"]
        job = poll(d["job_id"])
        self.jobs.append(d["job_id"])
        self.check(job["status"] == "succeeded", f"delete job: {job.get('error_code')} {job.get('error')}{agent_tail()}")
        out = job["result"]["data"]
        self.check(out.get("deleted") is True and out.get("already_absent") is False, f"delete output: {out}")
        self.check(all(p["post_id"] != post_id for p in fixture_get(f"/__control/scheduled?page_id={PAGE_ID}")),
                   "the fixture still holds the deleted post")

        self.at("delete_scheduled_post again (a new key) → already_absent: true, no click")
        commits_before = len(fixture_get("/__control/commits"))
        r = write_call("delete_scheduled_post", {"page": PAGE, "post_id": post_id}, "smoke-del-2", 300)
        self.check(r.status_code in (200, 202), f"delete again answered {r.status_code}: {r.text[:600]}{agent_tail()}")
        d = r.json()["data"]
        job = poll(d["job_id"])
        self.jobs.append(d["job_id"])
        self.check(job["status"] == "succeeded", f"delete job: {job.get('error_code')} {job.get('error')}{agent_tail()}")
        out = job["result"]["data"]
        self.check(out.get("already_absent") is True and out.get("deleted") is False, f"delete again output: {out}")
        self.check(len(fixture_get("/__control/commits")) == commits_before, "deleting an absent post committed")

        # ------------------------------------------------------------ the failures
        self.at("page othercorp → 422 not_page_admin with a capture, its screenshot image/jpeg")
        commits_before = len(fixture_get("/__control/commits"))
        r = write_call("schedule_post", {**first, "page": "othercorp", "scheduled_at": when(10, 15)}, "smoke-2", 300)
        self.check(r.status_code == 422 and error_code(r) == "action_failed",
                   f"expected 422 action_failed, got {r.status_code} {r.text[:600]}{agent_tail()}")
        e = r.json()["error"]
        self.check(e.get("reason") == "not_page_admin" and e.get("job_id"), f"the 422: {e}")
        self.check((e.get("capture") or {}).get("has_screenshot") is True, f"capture: {e.get('capture')}")
        self.jobs.append(e["job_id"])
        ev = api.get(f"/v1/jobs/{e['job_id']}/evidence")
        self.check(ev.status_code == 200, f"evidence: {ev.status_code} {ev.text[:300]}")
        shot_url = ((ev.json()["data"].get("screenshot")) or {}).get("url")
        self.check(bool(shot_url), f"the evidence has no screenshot: {ev.text[:300]}")
        shot = api.get(shot_url)
        self.check(shot.status_code == 200 and shot.headers.get("content-type") == "image/jpeg"
                   and shot.content[:3] == b"\xff\xd8\xff",
                   f"screenshot: {shot.status_code} {shot.headers.get('content-type')}")
        self.check(len(fixture_get("/__control/commits")) == commits_before, "not_page_admin committed")
        print(f"[smoke] not_page_admin evidence at step {ev.json()['data'].get('step')}, screenshot "
              f"{len(shot.content)} bytes", flush=True)

        self.at("the fixture's fail after_commit hidden; a new key → 409 outcome_unknown")
        fixture_post("/__control/fail", {"stage": "after_commit", "kind": "hidden"})
        try:
            r = write_call("schedule_post", {**first, "scheduled_at": when(10, 30)}, "smoke-3", 400)
        finally:
            fixture_post("/__control/fail", {"off": True})
        if r.status_code == 202:                         # still running at the wait: the job, then the replay
            poll(r.json()["data"]["job_id"], 400)
            r = write_call("schedule_post", {**first, "scheduled_at": when(10, 30)}, "smoke-3", 0)
        self.check(r.status_code == 409 and error_code(r) == "outcome_unknown",
                   f"expected 409 outcome_unknown, got {r.status_code} {r.text[:600]}{agent_tail()}")
        e = r.json()["error"]
        self.jobs.append(e["job_id"])
        job = poll(e["job_id"], 10)
        self.check((job["result"].get("write") or {}).get("committed") is True, f"the job: {job}")
        print(f"[smoke] outcome_unknown, reason {e.get('reason')}", flush=True)

        self.at("a scheduled_at 30 minutes ahead → 422 invalid_input, no job")
        before = job_total()
        r = write_call("schedule_post", {**first, "scheduled_at": when(0, 30)}, "smoke-4", 0)
        self.check(r.status_code == 422 and error_code(r) == "invalid_input",
                   f"expected 422 invalid_input, got {r.status_code} {r.text[:600]}")
        self.check("job_id" not in r.json()["error"] and job_total() == before, "a job was queued for a bad time")

        # ------------------------------------------------------------ what was kept, and what was logged
        self.at("every job: a runner_job_done line; no fixture token in the job, its events or its evidence")
        self.check(len(self.jobs) == len(set(self.jobs)), f"a job counted twice: {self.jobs}")
        for job_id in self.jobs:
            parts = []
            for path in (f"/v1/jobs/{job_id}", f"/v1/jobs/{job_id}/events", f"/v1/jobs/{job_id}/evidence"):
                got = api.get(path)
                self.check(got.status_code in ((200, 404) if path.endswith("/evidence") else (200,)),
                           f"GET {path}: {got.status_code} {got.text[:300]}")
                parts.append(got.text)
            leaked = self.leaks("\n".join(parts))
            self.check(not leaked, f"job {job_id} contains {', '.join(leaked)}")
            lines = self.wait_for(f"the runner_job_done line of {job_id}",
                                  lambda j=job_id: log_events(self.server_log, j), 10)
            self.check(any(x.get("event") == "runner_job_done" for x in lines), f"no runner_job_done for {job_id}")
        server_out, agent_out = read(self.server_log), read(self.agent_log) + read(self.login_log)
        for name, text_ in (("server log", server_out), ("agent output", agent_out)):
            leaked = self.leaks(text_)
            self.check(not leaked, f"the {name} contains {', '.join(leaked)}")
            self.check(token not in text_, f"the {name} contains the runner token")
        self.check(fixture_get("/__control/admin").get("published") == [], "a post was published now")
        self.check(agent.poll() is None, f"the agent exited ({agent.returncode}) during the journey")
        print(f"[smoke] {len(self.jobs)} jobs checked", flush=True)


def main() -> int:
    import shutil
    smoke = WritesSmoke()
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
