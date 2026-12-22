"""Local plans through /v2 (spec/local-runner.md Phase 2, slice B): the seeded LinkedIn drafts, `PATCH` of a site's
and an action's `run_on` (and the site's pacing), the lock and create rules of P2.3, a local plan read answered by a
runner played over the runner protocol's HTTP endpoints from a thread (the check order of P2.2, pacing's 429, the
503 for a signed-out profile), render actions refused on a signed-in site (A39), the contract's `run_as`, and recipe
export/import of `run_on`. Offline: no network, no browser."""
import copy
import json

import pytest
from sqlalchemy import delete, select
from test_local_calls import FakeRunner, err, job_count, local_read
from test_runners import member
from test_v2 import H, PORTAL_SITE, app, everest, portal_code, read, settings, tenants, track  # noqa: F401 - fixtures

from scraper0 import site_plans
from scraper0.db import session as db_session
from scraper0.db.models import ActionVersion, Base, Job, RunnerPacing, Site, SiteAction
from scraper0.db.session import session_scope
from scraper0.services import recipe_export as rx
from scraper0.services import runners

BASE = "https://www.linkedin.com"
SITE = "linkedin-com"
SESSION_STEP = {"id": "session", "type": "session", "key": "linkedin",
                "sign_in": {"url": "{site.base_url}/login", "check_url": "{site.base_url}/feed/"},
                "logged_in": {"visible": {"css": "#global-nav"}}}
EXTRACT = {"id": "top", "type": "extract", "fields": {"name": {"css": "h1", "required": True}}, "into": "top"}
SIGN_IN_ONLY = {"plan_version": 1, "kind": "action", "mode": "lookup", "name": "read a page",
                "inputs": {"profile": {"type": "string", "required": True}},
                "steps": [{"id": "open", "type": "browser", "do": "goto", "url": "{site.base_url}/in/{input.profile}/"},
                          SESSION_STEP, EXTRACT],
                "output": {"name": {"from": "vars.top.name"}}}
PLAIN = {**SIGN_IN_ONLY, "steps": [SIGN_IN_ONLY["steps"][0], EXTRACT]}
CAPTCHA = {**PLAIN, "steps": [*PLAIN["steps"], {"id": "cap", **next(                  # SmartOne's own captcha step
    st for st in site_plans.load("smartoneblr-com", "report_issue")["steps"][1]["login"] if st["type"] == "captcha")}]}
ANY_PAGE = {**PLAIN, "inputs": {"page": {"type": "string", "required": True}},
            "steps": [{"id": "open", "type": "browser", "do": "goto", "url": "{input.page}"}, EXTRACT]}
WIRE = {"output": {"name": "Bill Gates", "headline": "Chair, Gates Foundation and Founder, Breakthrough Energy"},
        "session": "ok", "final_url": f"{BASE}/in/williamhgates/",
        "calls": [{"method": "GET", "url": f"{BASE}/voyager/api/me", "status": 200, "content_type": "application/json",
                   "response": "{\"firstName\": \"Bill\"}"}],
        "stats": {"outcomes": {}, "alternatives": {}, "targets": {}, "retries": 0, "failed_step": None, "ms": 1200,
                  "ai_calls": 0}}


class Level2Runner(FakeRunner):
    """A runner whose agent declares plan_level 2 in its claims (P3.8): the seeded LinkedIn plans are level 2."""
    def claim(self, wait_s: float = 0):
        r = self.http.post("/v1/runner/claim", json={"wait_s": wait_s, "agent_version": "0.3.0", "protocol": 1,
                                                     "plan_level": 2})
        assert r.status_code == 200, r.text
        return r.json()["data"]["job"]


LI_PACING = {"min_interval_s": 20, "daily_cap": 2000, "daily_page_loads": 2000,
             "limits": {"min_interval_s": 20, "daily_cap": 2000, "daily_page_loads": 2000}}


# ------------------------------------------------------------------ fixtures / helpers

@pytest.fixture(autouse=True)
def fast(settings, monkeypatch):  # noqa: F811
    monkeypatch.setattr(runners, "CLAIM_RECHECK_S", 0.02)


@pytest.fixture
def world(app, tenants):  # noqa: F811
    """acme's admin a@acme.org has a paired, online runner; LinkedIn's read_profile draft is locked."""
    acme = tenants["acme"]
    r = acme.post(f"/v2/sites/{SITE}/actions/read_profile/versions/1/lock", headers=H)
    assert r.status_code == 200, r.text
    return {**tenants, "app": app, "runner": Level2Runner(app, acme).online()}


def reset_pacing():
    """Forget every pacing counter, so the next read is not refused by LinkedIn's 20 s interval."""
    with session_scope() as s:
        s.execute(delete(RunnerPacing))


def make_site(c, base_url) -> str:
    r = c.post("/v2/sites", json={"base_url": base_url}, headers=H)
    assert r.status_code in (200, 201), r.text
    return r.json()["data"]["site_id"]


def create(c, site_id, name, plan=None, **more):
    body = {"name": name, **more}
    if plan is not None:
        body["plan"] = copy.deepcopy(plan)
    return c.post(f"/v2/sites/{site_id}/actions", json=body, headers=H)


def lock(c, site_id, name, n=1):
    return c.post(f"/v2/sites/{site_id}/actions/{name}/versions/{n}/lock", headers=H)


def patch_site(c, site_id, body, headers=H):
    return c.patch(f"/v2/sites/{site_id}", json=body, headers=headers)


def patch_action(c, site_id, name, body, headers=H):
    return c.patch(f"/v2/sites/{site_id}/actions/{name}", json=body, headers=headers)


def add_locked(site_id, name, snapshot, implementation="plan", run_on="local", mode="lookup"):
    """An action with a locked version 1 written straight to the database (a lock made before a rule existed)."""
    with session_scope() as s:
        a = SiteAction(site_id=site_id, name=name, kind="read", mode=mode, entity="record",
                       implementation=implementation, run_on=run_on, seed_urls=[], status="locked", locked_version=1)
        s.add(a)
        s.flush()
        s.add(ActionVersion(action_id=a.id, version=1, status="locked", implementation_snapshot=snapshot))


def profile_read(key, runner, **body):
    return local_read(key, site=SITE, action="read_profile", run_as=runner.email, timeout_s=20, **body)


# ------------------------------------------------------------------ seeding

def test_the_seeded_linkedin_drafts_are_local_on_a_local_site(app, tenants):  # noqa: F811
    acme = tenants["acme"]
    d = acme.get(f"/v2/sites/{SITE}").json()["data"]
    assert (d["base_url"], d["run_on"], d["has_sign_in"]) == (BASE, "local", True)
    assert d["pacing"] == LI_PACING
    got = {a["name"]: (a["implementation"], a["run_on"], a["status"], a["entity"]) for a in d["actions"]}
    assert got == {"read_profile": ("plan", "local", "draft", "profile"),
                   "read_company": ("plan", "local", "draft", "company"),
                   "search_people": ("plan", "local", "draft", "person"),
                   "search_posts": ("plan", "local", "draft", "post"),
                   "recent_activity": ("plan", "local", "draft", "post"),
                   "company_page_text": ("plan", "local", "draft", "company_page"),
                   # Phase 5 (P5.1): a company page's scheduled posts
                   "list_admin_pages": ("plan", "local", "draft", "admin_page"),
                   "list_scheduled_posts": ("plan", "local", "draft", "scheduled_post"),
                   "schedule_post": ("plan", "local", "draft", "scheduled_post"),
                   "delete_scheduled_post": ("plan", "local", "draft", "scheduled_post")}
    kinds = {a["name"]: a["kind"] for a in d["actions"]}
    assert {n for n, k in kinds.items() if k == "write"} == {"schedule_post", "delete_scheduled_post"}
    # every seeded LinkedIn plan is shipped JSON; the lookups pass local_problem (level 2, or 3 for the Phase 5
    # ones), the writes pass local_write_problem at level 3 (P3.1, P3.4, P5.1, P5.4)
    from scraper0.core import action_plans
    phase5 = {"list_admin_pages", "list_scheduled_posts", "schedule_post", "delete_scheduled_post"}
    with session_scope() as s:
        for name in got:
            a = s.scalar(select(SiteAction).where(SiteAction.site_id == SITE, SiteAction.name == name))
            v = s.scalar(select(ActionVersion).where(ActionVersion.action_id == a.id)
                         .order_by(ActionVersion.version.desc()).limit(1))
            plan = v.implementation_snapshot["plan"]
            assert plan == action_plans.validate(site_plans.load(SITE, name)), name
            if a.mode == "write":
                assert action_plans.local_write_problem(plan) is None, name
                assert action_plans.plan_level(plan) == 3, name
            else:
                assert action_plans.local_problem(plan) is None, name
                assert action_plans.plan_level(plan) == (3 if name in phase5 else 2), name
    listed = {x["site_id"]: x for x in acme.get("/v2/sites").json()["data"]}
    assert listed[SITE]["run_on"] == "local"
    assert all("run_on" in a for x in listed.values() for a in x["actions"])         # every entry, cloud ones too
    assert {a["run_on"] for a in listed["teameverest-ngo"]["actions"]} == {"cloud"}
    other = acme.get("/v2/sites/teameverest-ngo").json()["data"]
    assert (other["run_on"], other["has_sign_in"]) == ("cloud", False)
    assert other["pacing"] == {"min_interval_s": 0, "daily_cap": 1000, "daily_page_loads": 10000,
                               "limits": {"min_interval_s": 0, "daily_cap": 1000, "daily_page_loads": 10000}}


# ------------------------------------------------------------------ PATCH /v2/sites/{site_id}

def test_patch_site_run_on_and_pacing(app, tenants):  # noqa: F811
    acme = tenants["acme"]
    r = patch_site(acme, SITE, {"run_on": "cloud"})
    assert r.status_code == 200, r.text
    d = r.json()["data"]
    assert d["run_on"] == "cloud" and d["has_sign_in"] is True and "pacing" in d and "created_at" in d
    assert {a["run_on"] for a in d["actions"]} == {"local"}                 # existing actions do not move
    assert patch_site(acme, SITE, {"run_on": "local"}).json()["data"]["run_on"] == "local"

    r = patch_site(acme, SITE, {"pacing": {"min_interval_s": 60, "daily_cap": 10}})
    assert r.status_code == 200, r.text
    assert r.json()["data"]["pacing"] == {"min_interval_s": 60, "daily_cap": 10, "daily_page_loads": 2000,
                                          "limits": LI_PACING["limits"]}
    r = patch_site(acme, SITE, {"pacing": {"min_interval_s": None}})          # null: back to the built-in value
    assert r.json()["data"]["pacing"]["min_interval_s"] == 20 and r.json()["data"]["pacing"]["daily_cap"] == 10
    with session_scope() as s:
        site = s.get(Site, SITE)
        assert (site.run_on, site.pace_min_interval_s, site.pace_daily_cap) == ("local", None, 10)

    for bad in ({}, {"name": "x"}, {"run_on": "local", "extra": 1}, {"run_on": "moon"}, {"run_on": 1},
                {"run_on": None}, {"pacing": {"min_interval_s": 5}}, {"pacing": {"daily_cap": 2001}},
                {"pacing": {"daily_cap": 0}}, {"pacing": {"min_interval_s": 3601}}, {"pacing": {"daily_cap": True}},
                {"pacing": {"min_interval_s": "60"}}, {"pacing": {"other": 1}}, {"pacing": 5}, [], "local"):
        r = patch_site(acme, SITE, bad)
        assert r.status_code == 422, (bad, r.text)
        assert err(r)["code"] == "invalid_input"
    assert "20" in err(patch_site(acme, SITE, {"pacing": {"min_interval_s": 5}}))["message"]   # names the limit
    with session_scope() as s:                                                # nothing was written by a refusal
        site = s.get(Site, SITE)
        assert (site.run_on, site.pace_min_interval_s, site.pace_daily_cap) == ("local", None, 10)

    r = patch_site(acme, "nowhere-com", {"run_on": "local"})
    assert r.status_code == 404 and err(r)["code"] == "site_not_onboarded"


def test_patch_site_and_action_need_a_tenant_admin(app, tenants):  # noqa: F811
    acme, key = tenants["acme"], tenants["acme_key"]
    viewer = member(app, acme, "viewer@acme.org", "viewer")
    plain = member(app, acme, "m@acme.org", "editor")
    for c, headers in ((key, {}), (viewer, H), (plain, H)):
        r = patch_site(c, SITE, {"run_on": "cloud"}, headers)
        assert r.status_code == 403, r.text
        r = patch_action(c, SITE, "read_profile", {"run_on": "cloud"}, headers)
        assert r.status_code == 403, r.text
    with session_scope() as s:
        assert s.get(Site, SITE).run_on == "local"
    assert tenants["zed"].patch(f"/v2/sites/{SITE}", json={"run_on": "cloud"}, headers=H).status_code == 200   # A43


# ------------------------------------------------------------------ PATCH /v2/sites/{site_id}/actions/{name}

def test_patch_action_run_on_table(app, tenants, everest):  # noqa: F811
    acme = tenants["acme"]
    ex = make_site(acme, "https://example.com")
    # render: local only
    assert create(acme, ex, "render_page", implementation="render").status_code == 201
    r = patch_action(acme, ex, "render_page", {"run_on": "cloud"})
    assert r.status_code == 422 and "runs only on a local runner" in err(r)["message"]
    assert patch_action(acme, ex, "render_page", {"run_on": "local"}).json()["data"]["run_on"] == "local"

    # a lookup plan: free while nothing is locked; then the locked plan decides
    r = patch_action(acme, SITE, "read_profile", {"run_on": "cloud"})
    assert r.status_code == 200 and r.json()["data"]["run_on"] == "cloud"
    r = lock(acme, SITE, "read_profile")                      # signs in only on a person's machine
    assert r.status_code == 422 and "set run_on local first" in err(r)["message"]
    assert patch_action(acme, SITE, "read_profile", {"run_on": "local"}).status_code == 200
    assert lock(acme, SITE, "read_profile").status_code == 200
    r = patch_action(acme, SITE, "read_profile", {"run_on": "cloud"})
    assert r.status_code == 422 and "cannot run on the cloud" in err(r)["message"]

    assert create(acme, ex, "captcha_read", CAPTCHA, run_on="cloud").status_code == 201
    assert lock(acme, ex, "captcha_read").status_code == 200
    r = patch_action(acme, ex, "captcha_read", {"run_on": "local"})
    assert r.status_code == 422 and "captcha" in err(r)["message"]

    # a write plan (P5.4): local only when its locked version passes local_write_problem; SmartOne BLR's report_issue
    # (a captcha, no safety or pace) does not
    assert lock(acme, "smartoneblr-com", "report_issue").status_code == 200
    r = patch_action(acme, "smartoneblr-com", "report_issue", {"run_on": "local"})
    assert r.status_code == 422 and "cannot run on a local runner" in err(r)["message"]
    assert patch_action(acme, "smartoneblr-com", "report_issue", {"run_on": "cloud"}).status_code == 200
    # LinkedIn's schedule_post: local, locked, and it cannot move to the cloud (it types, it is level 3)
    assert lock(acme, SITE, "schedule_post").status_code == 200
    r = patch_action(acme, SITE, "schedule_post", {"run_on": "cloud"})
    assert r.status_code == 422 and "cannot run on the cloud" in err(r)["message"]
    assert patch_action(acme, SITE, "schedule_post", {"run_on": "local"}).status_code == 200

    # learned list and code actions: cloud only
    assert create(acme, ex, "events").status_code == 201
    for site_id, name in ((ex, "events"), ("teameverest-ngo", "fetch_events")):
        r = patch_action(acme, site_id, name, {"run_on": "local"})
        assert r.status_code == 422 and "only lookup plans and render actions" in err(r)["message"]
        assert patch_action(acme, site_id, name, {"run_on": "cloud"}).status_code == 200

    for bad in ({}, {"run_on": "moon"}, {"run_on": None}, {"run_on": "local", "x": 1}, {"name": "x"}, [], "local"):
        r = patch_action(acme, ex, "events", bad)
        assert r.status_code == 422 and err(r)["code"] == "invalid_input", (bad, r.text)
    r = patch_action(acme, ex, "nothing", {"run_on": "cloud"})
    assert r.status_code == 404 and err(r)["code"] == "action_not_available"
    r = patch_action(acme, "nowhere-com", "events", {"run_on": "cloud"})
    assert r.status_code == 404 and err(r)["code"] == "site_not_onboarded"
    with session_scope() as s:
        a = s.scalar(select(SiteAction).where(SiteAction.site_id == ex, SiteAction.name == "events"))
        assert a.run_on == "cloud"


# ------------------------------------------------------------------ lock and create

def test_lock_refusals(app, tenants):  # noqa: F811
    acme = tenants["acme"]
    ex = make_site(acme, "https://example.com")
    r = create(acme, ex, "with_captcha", CAPTCHA, run_on="local")        # a draft is stored whatever it holds
    assert r.status_code == 201 and r.json()["data"]["run_on"] == "local"
    r = lock(acme, ex, "with_captcha")
    assert r.status_code == 422 and err(r)["message"] == \
        "version 1 cannot run on a local runner: it has a captcha step"
    other = make_site(acme, "https://example.org")
    r = create(acme, other, "signs_in", SIGN_IN_ONLY, run_on="cloud")
    assert r.status_code == 201 and r.json()["data"]["run_on"] == "cloud"
    r = lock(acme, other, "signs_in")
    assert r.status_code == 422 and "can sign in only on a person's machine" in err(r)["message"]
    with session_scope() as s:
        assert all(a.locked_version is None for a in s.scalars(select(SiteAction).where(
            SiteAction.name.in_(["with_captcha", "signs_in"]))))


def test_create_defaults_from_the_site(app, tenants):  # noqa: F811
    acme = tenants["acme"]
    # a local site: a plan that can run locally is local; one that cannot (a captcha) is cloud
    assert create(acme, SITE, "plain", PLAIN).json()["data"]["run_on"] == "local"
    assert create(acme, SITE, "captcha", CAPTCHA).json()["data"]["run_on"] == "cloud"
    # a cloud site: plans are cloud, except one that can sign in only on a person's machine
    ex = make_site(acme, "https://example.com")
    assert create(acme, ex, "plain", PLAIN).json()["data"]["run_on"] == "cloud"
    assert create(acme, ex, "signs_in", SIGN_IN_ONLY).json()["data"]["run_on"] == "local"
    # explicit values that break the table, and a learned list sent as local
    write = {**PLAIN, "mode": "write"}
    for body in ({"name": "w", "plan": write, "run_on": "local"}, {"name": "l", "run_on": "local"},
                 {"name": "m", "plan": PLAIN, "run_on": "moon"}):
        r = acme.post(f"/v2/sites/{ex}/actions", json=body, headers=H)
        assert r.status_code == 422 and err(r)["code"] == "invalid_input", (body, r.text)
    # a render action on a site with a sign-in (example.com now has one) is refused at create (A39)
    r = create(acme, ex, "render_page", implementation="render")
    assert r.status_code == 422 and "sign-in" in err(r)["message"]
    r = create(acme, SITE, "render_page", implementation="render")
    assert r.status_code == 422 and err(r)["code"] == "invalid_input"
    with session_scope() as s:
        assert s.scalar(select(SiteAction).where(SiteAction.name.in_(["w", "l", "m", "render_page"]))) is None


# ------------------------------------------------------------------ reading a local plan

def test_a_local_plan_read_returns_the_output_and_calls(world):
    key, runner = world["acme_key"], world["runner"]
    runner.serve(lambda rn, job: rn.complete(job["id"], WIRE))
    r = profile_read(key, runner, input={"profile": "https://www.linkedin.com/in/williamhgates/"})
    runner.join()
    assert r.status_code == 200, r.text
    d = r.json()["data"]
    assert set(d) == {"site_id", "action", "version", "output", "job_id", "run_as", "calls"}
    assert (d["site_id"], d["action"], d["version"], d["run_as"]) == (SITE, "read_profile", 1, "a@acme.org")
    assert d["output"] == WIRE["output"] and d["calls"] == WIRE["calls"]

    [job] = runner.jobs                         # the queued input was normalised: the handle, not the URL
    assert (job["type"], job["input"], job["site"], job["deadline_s"]) == \
        ("plan", {"profile": "williamhgates"}, {"base_url": BASE}, 135)
    assert job["plan"]["steps"][0]["url"] == "{site.base_url}/in/{input.profile}/"
    with session_scope() as s:
        j = s.get(Job, d["job_id"])
        assert j.input["data"] == {"profile": "williamhgates"}
        assert j.input["local"] == {"type": "plan", "options": {"timeout_s": 90}, "base_url": BASE,
                                    "plan_level": 2, "budget": {"page_loads": 1, "day": j.input["local"]["budget"]["day"]}}
        assert j.status == "succeeded"
    sessions = world["acme"].get("/v1/runners").json()["data"][0]["sessions"]
    assert sessions[SITE]["state"] == "ok"

    # no captured calls → no "calls" key
    reset_pacing()
    runner.serve(lambda rn, job: rn.complete(job["id"], {**WIRE, "calls": []}))
    r = profile_read(key, runner, input={"profile": "williamhgates"})
    runner.join()
    assert r.status_code == 200 and "calls" not in r.json()["data"]


def test_refusals_before_anything_is_queued(world):
    key, runner, acme = world["acme_key"], world["runner"], world["acme"]
    for auth in ({"password": "x"}, {}):                  # even an empty auth: none is ever sent to a runner
        r = profile_read(key, runner, input={"profile": "williamhgates"}, auth=auth)
        assert r.status_code == 422 and err(r)["code"] == "invalid_input" and "auth" in err(r)["message"], auth
    for bad in ({"profile": "a/b"}, {"profile": "https://evil.org/in/x"}, {}):
        r = profile_read(key, runner, input=bad)
        assert r.status_code == 422 and err(r)["code"] == "invalid_input", (bad, r.text)

    # a static goto off the site: 422 with no job; a page of the site is queued
    ex = make_site(acme, "https://example.com")
    assert create(acme, ex, "any_page", ANY_PAGE, run_on="local").status_code == 201
    assert lock(acme, ex, "any_page").status_code == 200
    for page in ("https://evil.org/x", "http://example.com/x", "https://sub.example.com/"):
        r = local_read(key, site=ex, action="any_page", input={"page": page}, run_as=runner.email, timeout_s=20)
        assert r.status_code == 422 and err(r)["code"] == "invalid_input", (page, r.text)
        assert err(r)["message"] == "the input makes the plan open a page outside https://example.com"

    # a stale lock (made before the local rule): plan_not_local, no job
    add_locked(SITE, "stale", {"implementation": "plan", "plan": CAPTCHA})
    r = local_read(key, site=SITE, action="stale", input={"profile": "williamhgates"}, run_as=runner.email)
    assert r.status_code == 422, r.text
    assert (err(r)["code"], err(r)["reason"]) == ("action_failed", "plan_not_local") and "job_id" not in err(r)

    # a render action on a signed-in site: refused at call (A39), no job, whoever is asked
    add_locked(SITE, "render_page", {"implementation": "render", "render": {"timeout_s": 75, "block_resources": True}},
               implementation="render")
    for run_as in (runner.email, "nobody@acme.org"):
        r = local_read(key, site=SITE, action="render_page", input={"url": f"{BASE}/feed/"}, run_as=run_as)
        assert r.status_code == 422, r.text
        assert (err(r)["code"], err(r)["reason"]) == ("action_failed", "signed_in_site") and "job_id" not in err(r)

    # no runner for the person: 404, no job
    r = local_read(key, site=SITE, action="read_profile", input={"profile": "williamhgates"}, run_as="no@acme.org")
    assert r.status_code == 404 and err(r)["code"] == "runner_not_found"
    assert job_count() == 0
    with session_scope() as s:
        assert s.scalar(select(RunnerPacing)) is None             # nothing refused above counted against pacing


def test_a_signed_out_profile_is_503_and_the_badge_shows_it(world):
    key, runner = world["acme_key"], world["runner"]
    message = ("linkedin-com: this runner's Chrome profile is not signed in. Sign in in the runner's window, or stop "
               "the runner and run: uv run scraper0 agent login linkedin-com")
    runner.serve(lambda rn, job: rn.fail(job["id"], "runner_needs_login", message, step="session",
                                         evidence={"url": f"{BASE}/authwall"}))
    r = profile_read(key, runner, input={"profile": "williamhgates"})
    runner.join()
    assert r.status_code == 503, r.text
    e = err(r)
    assert e["code"] == "runner_needs_login" and e["job_id"]
    # the runner's words, then the pause the server set (P3.5): 5 minutes after a sign-in page
    assert e["message"].startswith(message + " (this person's linkedin-com reads are paused until ")
    assert e["message"].endswith(" India time)")
    assert e["safety"]["kind"] == "logout" and e["safety"]["url"] == f"{BASE}/authwall"
    assert 290 <= e["safety"]["retry_after_s"] <= 300 and e["safety"]["cooldown_until"]
    assert r.headers["Retry-After"] == str(e["safety"]["retry_after_s"])
    assert e["partial"] is None and e["usage"] is None
    [listed] = world["acme"].get("/v1/runners").json()["data"]
    assert listed["sessions"][SITE]["state"] == "logged_out" and listed["sessions"][SITE]["checked_at"]
    assert listed["pacing"][SITE]["cooldown"]["kind"] == "logout"


def test_a_plan_failure_is_action_failed_with_its_reason(world):
    key, runner = world["acme_key"], world["runner"]
    runner.serve(lambda rn, job: rn.fail(job["id"], "plan_failed", "LinkedIn shows no profile at that address",
                                         step="found", evidence={"url": f"{BASE}/in/nobody-here/"}))
    r = profile_read(key, runner, input={"profile": "nobody-here"})
    runner.join()
    assert r.status_code == 422, r.text
    e = err(r)
    assert (e["code"], e["reason"], e["message"]) == ("action_failed", "plan_failed",
                                                      "LinkedIn shows no profile at that address")
    assert key.get(f"/v1/jobs/{e['job_id']}").json()["data"]["error_code"] == "plan_failed"


def test_a_second_read_within_the_interval_is_429_with_retry_after(world):
    key, runner = world["acme_key"], world["runner"]
    runner.serve(lambda rn, job: rn.complete(job["id"], WIRE))
    assert profile_read(key, runner, input={"profile": "williamhgates"}).status_code == 200
    runner.join()
    before = job_count()
    r = profile_read(key, runner, input={"profile": "williamhgates"})
    assert r.status_code == 429, r.text
    e = err(r)
    assert e["code"] == "runner_rate_limited" and e["limit"] == "interval"
    assert isinstance(e["retry_after_s"], int) and 1 <= e["retry_after_s"] <= 20
    assert r.headers["Retry-After"] == str(e["retry_after_s"])
    assert "linkedin-com" in e["message"] and "20 s" in e["message"]
    assert job_count() == before                                          # no job

    # the daily cap: an admin lowers it to 1, so today's second read is refused as "daily"
    assert patch_site(world["acme"], SITE, {"pacing": {"daily_cap": 1}}).status_code == 200
    with session_scope() as s:
        for row in s.scalars(select(RunnerPacing)):
            row.last_job_at = None                                         # the interval has passed
    r = profile_read(key, runner, input={"profile": "williamhgates"})
    assert r.status_code == 429 and err(r)["limit"] == "daily"
    assert r.headers["Retry-After"] == str(err(r)["retry_after_s"])
    assert job_count() == before


def test_the_contract_of_a_local_plan_names_run_as(world):
    key = world["acme_key"]
    c = key.get(f"/v2/sites/{SITE}/actions/read_profile/contract").json()["data"]
    assert c["run_on"] == "local"
    body = json.loads(c["curl"].split("-d '", 1)[1].rstrip("'"))
    assert body == {"input": {"profile": "williamhgates"}, "run_as": "<member email>", "timeout_s": 60}
    # a cloud plan's contract has no run_as
    assert patch_action(world["acme"], SITE, "read_company", {"run_on": "cloud"}).status_code == 200
    with session_scope() as s:                     # a cloud plan that can run on the cloud, locked
        a = s.scalar(select(SiteAction).where(SiteAction.site_id == SITE, SiteAction.name == "read_company"))
        v = s.scalar(select(ActionVersion).where(ActionVersion.action_id == a.id))
        v.implementation_snapshot = {"implementation": "plan", "plan": PLAIN}
    assert lock(world["acme"], SITE, "read_company").status_code == 200
    c = key.get(f"/v2/sites/{SITE}/actions/read_company/contract").json()["data"]
    assert c["run_on"] == "cloud" and "run_as" not in c["curl"]


def test_recipe_export_and_import_keep_run_on(world, fresh_db):
    doc = world["acme"].get(f"/v2/sites/{SITE}/actions/read_profile/export").json()["data"]
    impl = doc["implementation"]
    assert impl["implementation"] == "plan" and impl["run_on"] == "local"
    assert impl["plan"]["steps"][1]["type"] == "session"
    rx.validate_document(doc)
    before = rx.content_hash(doc)

    for change in ({**impl, "run_on": "cloud"}, {**impl, "run_on": "moon"}, {**impl, "extra": 1},
                   {**impl, "plan": {"mode": "lookup"}}):
        with pytest.raises(rx.RecipeError):
            rx.validate_document({**doc, "implementation": change})
    with pytest.raises(rx.RecipeError):                                  # the action's mode must match the plan
        rx.validate_document({**doc, "action": {**doc["action"], "kind": "write", "mode": "write"}})

    Base.metadata.drop_all(fresh_db)                                     # the database is gone
    Base.metadata.create_all(fresh_db)
    db_session.set_engine(fresh_db)
    assert rx.import_document(doc, lock=True) == "created"
    with session_scope() as s:
        a = s.scalar(select(SiteAction).where(SiteAction.site_id == SITE, SiteAction.name == "read_profile"))
        assert (a.implementation, a.run_on, a.mode, a.status, a.locked_version) == \
            ("plan", "local", "lookup", "locked", 1)
        v = s.scalar(select(ActionVersion).where(ActionVersion.action_id == a.id))
        assert v.implementation_snapshot == {"implementation": "plan", "plan": impl["plan"]}
    assert rx.content_hash(rx.export_action(SITE, "read_profile")) == before
    assert rx.import_document(doc, lock=True) == "unchanged"

    # a cloud plan recipe stays cloud
    cloud = {**doc, "action": {**doc["action"], "name": "plain"},
             "implementation": {"implementation": "plan", "plan": PLAIN, "run_on": "cloud"}}
    assert rx.import_document(cloud, lock=True) == "created"
    with session_scope() as s:
        assert s.scalar(select(SiteAction.run_on).where(SiteAction.name == "plain")) == "cloud"


def _action(name):
    with session_scope() as s:
        a = s.scalar(select(SiteAction).where(SiteAction.site_id == SITE, SiteAction.name == name))
        versions = [(v.version, v.status) for v in s.scalars(select(ActionVersion).where(ActionVersion.action_id == a.id)
                                                             .order_by(ActionVersion.version))]
        return a.implementation, a.run_on, a.mode, a.locked_version, versions


def test_a_draft_import_leaves_a_locked_local_action_where_it_runs(world):
    """A cloud draft imported beside the locked local read_profile is only a new draft: the action stays local and
    reads keep working; importing it locked applies P2.3's rules (here: the action moves to the cloud)."""
    doc = world["acme"].get(f"/v2/sites/{SITE}/actions/read_profile/export").json()["data"]
    cloud = {**doc, "implementation": {"implementation": "plan", "plan": PLAIN, "run_on": "cloud"}}
    assert rx.import_document(cloud) == "updated"
    assert _action("read_profile") == ("plan", "local", "lookup", 1, [(1, "locked"), (2, "draft")])
    c = world["acme_key"].get(f"/v2/sites/{SITE}/actions/read_profile/contract").json()["data"]
    assert c["run_on"] == "local"
    key, runner = world["acme_key"], world["runner"]
    runner.serve(lambda rn, job: rn.complete(job["id"], WIRE))
    r = profile_read(key, runner, input={"profile": "williamhgates"})
    runner.join()
    assert r.status_code == 200, r.text

    # a render recipe beside it is a draft too: the action is still a local plan
    render = {**doc, "implementation": {"implementation": "render", "render": {"timeout_s": 75,
                                                                                "block_resources": True}}}
    with pytest.raises(rx.RecipeError, match="sign-in"):                 # …but LinkedIn has a sign-in (A39)
        rx.import_document(render)
    assert _action("read_profile") == ("plan", "local", "lookup", 1, [(1, "locked"), (2, "draft")])

    # a sign-in-only plan cannot be imported to run on the cloud, locked or not
    with pytest.raises(rx.RecipeError, match="run_on"):
        rx.import_document({**doc, "implementation": {**doc["implementation"], "run_on": "cloud"}}, lock=True)

    # imported locked, the recipe decides where the action runs
    assert rx.import_document(cloud, lock=True) == "updated"
    assert _action("read_profile") == ("plan", "cloud", "lookup", 3, [(1, "retired"), (2, "draft"), (3, "locked")])


def test_a_render_recipe_is_refused_on_a_signed_in_site(world):
    """A39 at import: LinkedIn's plans have a session step, so a render recipe for it creates nothing; on a site with
    no sign-in it is imported as a local render action."""
    doc = {"format": rx.FORMAT, "site": {"site_id": SITE, "base_url": BASE},
           "action": {"name": "render_page", "kind": "read", "mode": "lookup", "entity": "page"},
           "implementation": {"implementation": "render", "render": {"timeout_s": 75, "block_resources": True}}}
    for lock_it in (False, True):
        with pytest.raises(rx.RecipeError, match="has a sign-in"):
            rx.import_document(doc, lock=lock_it)
    with session_scope() as s:
        assert s.scalar(select(SiteAction).where(SiteAction.name == "render_page")) is None
    plain = {**doc, "site": {"site_id": "example-com", "base_url": "https://example.com"}}
    assert rx.import_document(plain, lock=True) == "created"
    with session_scope() as s:
        a = s.scalar(select(SiteAction).where(SiteAction.name == "render_page"))
        assert (a.site_id, a.implementation, a.run_on, a.status) == ("example-com", "render", "local", "locked")


def test_existing_cloud_lookups_and_list_reads_are_unchanged(app, tenants, track, everest):  # noqa: F811
    key = tenants["acme_key"]
    want = {"site_id": PORTAL_SITE, "action": "track", "version": 1,
            "output": {"status": "OPEN", "meta_data": {"id": "21025835"}}}
    r = read(key, site=PORTAL_SITE, action="track", input={"tracking_id": "21025835"})
    assert r.status_code == 200 and r.json()["data"] == want
    d = read(key).json()["data"]
    assert [i["data"]["name"] for i in d["items"]] == ["Dawn Walk", "Lake Cleanup", "Tree Planting"]
    with session_scope() as s:
        assert all(j.runner_user_id is None for j in s.scalars(select(Job)))
        assert s.scalar(select(RunnerPacing)) is None


def test_an_unknown_runner_tenant_cannot_read_anothers_local_plan(world):
    """zed's key names acme's person: zed has no such member, so there is no runner (no job, no pacing)."""
    r = local_read(world["zed_key"], site=SITE, action="read_profile", input={"profile": "williamhgates"},
                   run_as=world["runner"].email)
    assert r.status_code == 404 and err(r)["code"] == "runner_not_found"
    assert job_count() == 0
