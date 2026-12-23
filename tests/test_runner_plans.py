"""Local runner Phase 2, slice A (spec/local-runner.md P2.2, P2.4, P2.7): plan jobs on the runner protocol (the
RunnerJob, `complete` validation, the stored result and the server's redaction pass), sign-in state (`sessions`
writes and the two runner endpoints), revoking a removed member's runners (A49) and an accurate runner_busy (A50).
Offline; no browser. The tests write their own small plans; the shipped-plan case monkeypatches
sites.PLAN_ACTIONS and site_plans.load, so nothing here depends on the LinkedIn plan files."""
import copy
import json
from datetime import timedelta

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select
from structlog.testing import capture_logs
from test_runners import ADMIN, H, Paired, err, fresh_loggers, job_row, member, onboard, set_job
from zer0_fake import sign_in

from scraper0.db.models import ActionVersion, Runner, Site, SiteAction, now
from scraper0.db.session import session_scope
from scraper0.services import runners, sites

BASE = "https://www.linkedin.com"
SITE = "linkedin-com"
CSRF = "ajax:5512345678901234567"                 # LinkedIn's JSESSIONID / CSRF value shape
SESSION_STEP = {"id": "session", "type": "session", "key": "linkedin",
                "sign_in": {"url": "{site.base_url}/login", "check_url": "{site.base_url}/feed/"},
                "logged_in": {"visible": {"css": "#global-nav"}}}
PLAN = {"plan_version": 1, "kind": "action", "mode": "lookup", "name": "read a profile",
        "inputs": {"profile": {"type": "string", "required": True}},
        "steps": [{"id": "open", "type": "browser", "do": "goto", "url": "{site.base_url}/in/{input.profile}/"},
                  SESSION_STEP,
                  {"id": "top", "type": "extract", "fields": {"name": {"css": "h1", "required": True}}, "into": "top"}],
        "output": {"name": {"from": "vars.top.name"}}}
NO_SESSION = {**PLAN, "steps": [PLAN["steps"][0], PLAN["steps"][2]]}
WIRE = {"output": {"name": "Bill Gates", "headline": "Chair, Gates Foundation"}, "session": "ok",
        "final_url": f"{BASE}/in/williamhgates/",
        "calls": [{"method": "GET", "url": f"{BASE}/voyager/api/me", "status": 200, "content_type": "application/json",
                   "response": "{\"firstName\": \"Bill\"}"}],
        "stats": {"outcomes": {}, "alternatives": {}, "targets": {}, "retries": 0, "failed_step": None, "ms": 1200,
                  "ai_calls": 0}}


# ------------------------------------------------------------------ fixtures / helpers

@pytest.fixture
def app(monkeypatch):
    from scraper0.api import routes_public
    from scraper0.api.app import create_app
    from scraper0.bootstrap import seed
    routes_public._rl.clear()
    monkeypatch.setattr(sites, "PLAN_ACTIONS", [])      # no shipped plans: these tests bring their own
    seed()
    return create_app(run_startup=False)


@pytest.fixture
def world(app):
    admin = sign_in(app, ADMIN, "admin")
    acme, acme_key = onboard(app, admin, "acme")
    with session_scope() as s:
        s.add(Site(site_id=SITE, base_url=BASE, name="linkedin.com", run_on="local"))
    return {"app": app, "admin": admin, "acme": acme, "acme_key": acme_key}


def add_plan_action(name: str, plan: dict, *, site_id=SITE, locked=True, run_on="local") -> int:
    """A plan action with version 1 (locked or draft) → the action id."""
    with session_scope() as s:
        a = SiteAction(site_id=site_id, name=name, kind="read", mode="lookup", entity="profile",
                       implementation="plan", run_on=run_on, seed_urls=[], status="locked" if locked else "draft",
                       locked_version=1 if locked else None)
        s.add(a)
        s.flush()
        s.add(ActionVersion(action_id=a.id, version=1, status="locked" if locked else "draft",
                            implementation_snapshot={"implementation": "plan", "plan": copy.deepcopy(plan)}))
        return a.id


def plan_input(action="read_profile", version=1, data=None):
    return {"site_id": SITE, "action": action, "version": version, "data": data or {"profile": "williamhgates"},
            "run_as": "a@acme.org", "local": {"type": "plan", "options": {"timeout_s": 90}, "base_url": BASE}}


def submit_plan(runner: Paired, **kw) -> str:
    return runners.submit_local(runner.tenant_id, runner.user_id, "site_lookup", plan_input(**kw))


def sessions_of(runner_id) -> dict:
    with session_scope() as s:
        return dict(s.get(Runner, runner_id).sessions or {})


def complete(runner: Paired, job_id, result):
    return runner.http.post(f"/v1/runner/jobs/{job_id}/complete", json={"result": result, "duration_ms": 1500})


def fail(runner: Paired, job_id, error):
    return runner.http.post(f"/v1/runner/jobs/{job_id}/fail", json={"error": error, "duration_ms": 900})


@pytest.fixture
def asha(world):
    add_plan_action("read_profile", PLAN)
    return Paired(world["app"], world["acme"])


# ------------------------------------------------------------------ RunnerJob of a plan

def test_claimed_plan_job_carries_the_versions_plan_and_base_url(asha):
    job_id = submit_plan(asha)
    job = asha.claim()
    assert job == {"id": job_id, "kind": "site_lookup", "type": "plan", "site_id": SITE, "action": "read_profile",
                   "version": 1, "input": {"profile": "williamhgates"}, "plan": PLAN, "site": {"base_url": BASE},
                   "options": {"timeout_s": 90}, "deadline_s": 135}
    assert "plan" not in job_row(job_id).input                         # never copied into the job
    assert "auth" not in json.dumps(job)


def test_plan_is_null_when_the_version_is_gone(asha):
    job_id = submit_plan(asha, version=7)                              # no such version
    job = asha.claim()
    assert job["id"] == job_id and job["plan"] is None and job["site"] == {"base_url": BASE}
    assert job["deadline_s"] == 135


def test_render_runner_job_is_unchanged(asha):
    asha.submit()                                                      # a Phase 1 render job
    job = asha.claim()
    assert job["type"] == "render" and job["deadline_s"] == 120
    assert "plan" not in job and "site" not in job


# ------------------------------------------------------------------ complete

def test_plan_result_is_stored_redacted_and_sets_the_session(asha, world):
    job_id = submit_plan(asha)
    asha.claim()
    wire = copy.deepcopy(WIRE)
    wire["output"]["csrfToken"] = CSRF                                 # a token the runner failed to strip
    wire["calls"][0]["url"] = f"{BASE}/voyager/api/me?csrfToken={CSRF}"
    wire["calls"][0]["headers"] = {"cookie": f"JSESSIONID={CSRF}"}     # not a calls[] key: dropped by the server
    wire["calls"][0]["request_body"] = "secret"
    r = complete(asha, job_id, wire)
    assert r.status_code == 200 and r.json()["data"]["status"] == "succeeded", r.text
    j = job_row(job_id)
    assert j.status == "succeeded" and j.error_code is None
    assert set(j.result) == {"data", "plan_run", "runner"}
    assert j.result["data"] == {"name": "Bill Gates", "headline": "Chair, Gates Foundation", "csrfToken": "[redacted]"}
    run = j.result["plan_run"]
    assert run["session"] == "ok" and run["final_url"] == f"{BASE}/in/williamhgates/"
    assert run["stats"]["ai_calls"] == 0 and len(run["calls"]) == 1
    assert run["calls"][0]["status"] == 200 and "[redacted]" in run["calls"][0]["url"]
    assert set(run["calls"][0]) <= {"method", "url", "status", "content_type", "response"}
    assert "headers" not in run["calls"][0] and "request_body" not in run["calls"][0]
    assert j.result["runner"]["runner_id"] == asha.id and j.result["runner"]["duration_ms"] == 1500
    assert CSRF not in json.dumps(j.result)
    assert "ai" not in j.result and "html" not in json.dumps(j.result)
    got = sessions_of(asha.id)
    assert set(got) == {SITE} and got[SITE]["state"] == "ok" and got[SITE]["checked_at"]
    listed = world["acme"].get("/v1/runners").json()["data"][0]["sessions"]
    assert listed[SITE]["state"] == "ok"


def test_plan_stats_are_stored_filtered_small_and_redacted(asha):
    job_id = submit_plan(asha)
    asha.claim()
    wire = copy.deepcopy(WIRE)
    wire["stats"] = {"outcomes": {"open": "ok", "top": "failed", "nested": {"deep": 1}, "csrfToken": CSRF},
                     "alternatives": {"top": 2}, "targets": ["a" * 500, 3, {"x": 1}, None],
                     "retries": {"open": 1}, "failed_step": "top", "ms": 1200, "ai_calls": 0,
                     "html": "<html>a page</html>", "cookies": {"li_at": "AQEDAT"}, "extra": 1,
                     "note": f"token {CSRF}"}
    wire["stats"]["outcomes"].update({f"s{i}": "ok" for i in range(300)})
    r = complete(asha, job_id, wire)
    assert r.status_code == 200 and r.json()["data"]["status"] == "succeeded", r.text
    stats = job_row(job_id).result["plan_run"]["stats"]
    assert set(stats) == {"outcomes", "alternatives", "targets", "retries", "failed_step", "ms", "ai_calls"}
    assert stats["outcomes"]["open"] == "ok" and stats["outcomes"]["top"] == "failed"
    assert "nested" not in stats["outcomes"]                           # nothing nested is kept
    assert stats["outcomes"]["csrfToken"] == "[redacted]"              # the server's redaction pass
    assert len(stats["outcomes"]) == runners.MAX_STATS_ENTRIES
    assert stats["targets"] == ["a" * runners.MAX_STATS_TEXT, 3, None]
    assert (stats["alternatives"], stats["retries"]) == ({"top": 2}, {"open": 1})
    assert (stats["failed_step"], stats["ms"], stats["ai_calls"]) == ("top", 1200, 0)
    dumped = json.dumps(job_row(job_id).result)
    assert CSRF not in dumped and "AQEDAT" not in dumped and "<html>" not in dumped


def test_plan_stats_missing_or_odd_values_store_an_empty_or_partial_object(asha):
    job_id = submit_plan(asha)
    asha.claim()
    wire = copy.deepcopy(WIRE)
    del wire["stats"]
    assert complete(asha, job_id, wire).status_code == 200
    assert job_row(job_id).result["plan_run"]["stats"] == {}
    job_id = submit_plan(asha)
    asha.claim()
    wire = copy.deepcopy(WIRE)
    wire["stats"] = {"ms": 1.5, "failed_step": "x", "retries": True,
                     "outcomes": "fine"}
    assert complete(asha, job_id, wire).status_code == 200
    assert job_row(job_id).result["plan_run"]["stats"] == {"ms": 1.5, "failed_step": "x", "retries": True,
                                                            "outcomes": "fine"}


def test_plan_without_a_session_step_leaves_sessions_alone(asha):
    job_id = submit_plan(asha)
    asha.claim()
    wire = {**copy.deepcopy(WIRE), "session": None}
    del wire["calls"]                                                  # calls and stats may be left out
    del wire["stats"]
    assert complete(asha, job_id, wire).status_code == 200
    run = job_row(job_id).result["plan_run"]
    assert run == {"session": None, "final_url": f"{BASE}/in/williamhgates/", "calls": [], "stats": {}}
    assert sessions_of(asha.id) == {}


@pytest.mark.parametrize("change, words", [
    (lambda w: w.update(html="<html></html>"), "html"),
    (lambda w: w["stats"].update(ai_calls=1), "must not call AI"),
    (lambda w: w["stats"].update(ai_calls=True), "must not call AI"),
    (lambda w: w.update(calls=[{"url": f"{BASE}/x", "status": 200}] * 21), "more than 20"),
    (lambda w: w.update(calls=[{"url": f"{BASE}/x", "status": "200"}]), "integer status"),
    (lambda w: w.update(calls=[{"status": 200}]), "string url"),
    (lambda w: w.update(calls={"url": "x"}), "list of objects"),
    (lambda w: w.update(session="maybe"), "session"),
    (lambda w: w.update(output=["Bill Gates"]), "output must be an object"),
    (lambda w: w.pop("output"), "output must be an object"),
    (lambda w: w.update(final_url=None), "final_url"),
    (lambda w: w.update(stats=[]), "stats"),
])
def test_plan_result_of_the_wrong_shape_is_invalid_result(asha, change, words):
    job_id = submit_plan(asha)
    asha.claim()
    wire = copy.deepcopy(WIRE)
    change(wire)
    r = complete(asha, job_id, wire)
    assert r.status_code == 422 and err(r) == "invalid_result", r.text
    assert words in r.json()["error"]["message"]
    j = job_row(job_id)
    assert j.status == "failed" and j.error_code == "invalid_result"
    assert "data" not in j.result and j.result["error"]["code"] == "invalid_result"
    assert sessions_of(asha.id) == {}                                  # a refused result writes no session


def test_plan_result_that_is_not_an_object(asha):
    job_id = submit_plan(asha)
    asha.claim()
    r = complete(asha, job_id, "Bill Gates")
    assert r.status_code == 422 and err(r) == "invalid_result"


# ------------------------------------------------------------------ fail

def test_runner_needs_login_sets_logged_out(asha, world):
    ok = submit_plan(asha)
    asha.claim()
    assert complete(asha, ok, WIRE).status_code == 200
    assert sessions_of(asha.id)[SITE]["state"] == "ok"
    job_id = submit_plan(asha)
    asha.claim()
    msg = (f"{SITE}: this runner's Chrome profile is not signed in. Sign in in the runner's window, or stop the "
           f"runner and run: uv run scraper0 agent login {SITE}")
    r = fail(asha, job_id, {"code": "runner_needs_login", "message": msg, "step": "session",
                            "evidence": {"url": f"{BASE}/authwall?sessionRedirect=x", "title": "Sign in"}})
    assert r.status_code == 200 and r.json()["data"]["status"] == "failed", r.text
    j = job_row(job_id)
    assert (j.status, j.error_code, j.error) == ("failed", "runner_needs_login", msg)
    assert j.result["error"]["step"] == "session"
    assert sessions_of(asha.id)[SITE]["state"] == "logged_out"
    assert world["acme"].get("/v1/runners").json()["data"][0]["sessions"][SITE]["state"] == "logged_out"


def test_other_failures_leave_sessions_alone(asha):
    job_id = submit_plan(asha)
    asha.claim()
    assert fail(asha, job_id, {"code": "plan_failed", "message": "LinkedIn shows no profile at that address",
                               "step": "found"}).status_code == 200
    assert job_row(job_id).error_code == "plan_failed" and sessions_of(asha.id) == {}


def test_token_in_a_failure_is_stored_redacted(asha):
    job_id = submit_plan(asha)
    asha.claim()
    bearer = "eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiJhc2hhIn0.c2lnbmF0dXJlc2lnbmF0dXJl"
    r = fail(asha, job_id, {
        "code": "plan_failed", "step": "top",
        "message": f"no element matched h1 (csrfToken={CSRF}; Authorization: Bearer {bearer})",
        "evidence": {"url": f"{BASE}/in/x/?csrfToken={CSRF}&trk=public", "title": "Bill Gates",
                     "csrfToken": "abcdefghijklmnop1234", "nested": {"li_at": "AQEDAR" + "x" * 40}}})
    assert r.status_code == 200, r.text
    j = job_row(job_id)
    stored = json.dumps({"error": j.error, "result": j.result})
    for secret in (CSRF, bearer, "abcdefghijklmnop1234", "AQEDAR" + "x" * 40):
        assert secret not in stored
    assert "[redacted]" in j.error and j.error.startswith("no element matched h1")
    ev = j.result["error"]["evidence"]
    assert ev["title"] == "Bill Gates" and "trk=public" in ev["url"] and ev["csrfToken"] == "[redacted]"
    assert ev["nested"]["li_at"] == "[redacted]"


# ------------------------------------------------------------------ GET /v1/runner/sites/{site_id}/sign-in

def test_sign_in_from_a_locked_local_plan(asha):
    r = asha.http.get(f"/v1/runner/sites/{SITE}/sign-in")
    assert r.status_code == 200, r.text
    assert r.json()["data"] == {"site_id": SITE, "base_url": BASE, "sign_in_url": f"{BASE}/login",
                                "check_url": f"{BASE}/feed/", "logged_in": {"visible": {"css": "#global-nav"}},
                                "source": "locked", "action": "read_profile"}
    # it needs a runner token
    assert TestClient(asha.http.app).get(f"/v1/runner/sites/{SITE}/sign-in").status_code == 401


def test_sign_in_skips_off_site_descriptors_cloud_actions_and_drafts(world, monkeypatch):
    off = copy.deepcopy(PLAN)
    off["steps"][1]["sign_in"] = {"url": "https://evil.org/login", "check_url": "{site.base_url}/feed/"}
    add_plan_action("a_off_site", off)                                 # first by name, but its URL is off the site
    add_plan_action("b_cloud", PLAN, run_on="cloud")                   # not a local action
    add_plan_action("c_draft", PLAN, locked=False)                     # not locked
    add_plan_action("d_no_session", NO_SESSION)                        # no session step
    other = copy.deepcopy(PLAN)
    other["steps"][1]["sign_in"] = {"url": "{site.base_url}/uas/login", "check_url": "{site.base_url}/mynetwork/"}
    add_plan_action("e_good", other)
    runner = Paired(world["app"], world["acme"])
    fresh_loggers(monkeypatch)      # a logger cached by an earlier test's configure_logging would bypass the capture
    with capture_logs() as logs:
        r = runner.http.get(f"/v1/runner/sites/{SITE}/sign-in")
    assert r.status_code == 200, r.text
    d = r.json()["data"]
    assert (d["action"], d["source"], d["sign_in_url"], d["check_url"]) == (
        "e_good", "locked", f"{BASE}/uas/login", f"{BASE}/mynetwork/")
    assert any(e["event"] == "sign_in_descriptor_skipped" and e["action"] == "a_off_site" for e in logs)


def test_sign_in_from_the_shipped_plan_when_none_is_locked(world, monkeypatch):
    from scraper0 import site_plans
    add_plan_action("read_profile", PLAN, locked=False)                # the seeded draft, not locked yet
    monkeypatch.setattr(sites, "PLAN_ACTIONS", [
        ("https://www.smartoneblr.com", "track_issue", "issue_status", "track_issue", "cloud"),
        (BASE, "read_company", "company", "read_company_file", "local")])
    real_load = site_plans.load
    monkeypatch.setattr(site_plans, "load", lambda site_id, file: copy.deepcopy(PLAN)
                        if (site_id, file) == (SITE, "read_company_file") else real_load(site_id, file))
    runner = Paired(world["app"], world["acme"])
    r = runner.http.get(f"/v1/runner/sites/{SITE}/sign-in")
    assert r.status_code == 200, r.text
    d = r.json()["data"]
    assert (d["source"], d["action"], d["sign_in_url"]) == ("shipped", "read_company", f"{BASE}/login")
    # once a local version is locked, it wins over the shipped plan
    locked = copy.deepcopy(PLAN)
    locked["steps"][1]["sign_in"]["check_url"] = "{site.base_url}/in/me/"
    add_plan_action("read_profile_v2", locked)
    d = runner.http.get(f"/v1/runner/sites/{SITE}/sign-in").json()["data"]
    assert (d["source"], d["action"], d["check_url"]) == ("locked", "read_profile_v2", f"{BASE}/in/me/")


def test_sign_in_404s(world):
    runner = Paired(world["app"], world["acme"])
    r = runner.http.get("/v1/runner/sites/nowhere-org/sign-in")
    assert r.status_code == 404 and err(r) == "site_not_onboarded"
    r = runner.http.get(f"/v1/runner/sites/{SITE}/sign-in")           # onboarded, but no plan with a sign-in
    assert r.status_code == 404 and err(r) == "sign_in_unknown"
    assert f"no sign-in page for {SITE}" in r.json()["error"]["message"]
    add_plan_action("read_profile", NO_SESSION)
    r = runner.http.get(f"/v1/runner/sites/{SITE}/sign-in")
    assert r.status_code == 404 and err(r) == "sign_in_unknown"


# ------------------------------------------------------------------ POST /v1/runner/sessions/{site_id}

def test_report_session(asha, world):
    bob = Paired(world["app"], member(world["app"], world["acme"], "bob@acme.org"))
    assert complete_one(bob) == "succeeded"                             # bob's runner is signed in
    before = sessions_of(bob.id)

    r = asha.http.post(f"/v1/runner/sessions/{SITE}", json={"state": "ok"})
    assert r.status_code == 200, r.text
    got = r.json()["data"]["sessions"]
    assert set(got) == {SITE} and got[SITE]["state"] == "ok"
    r = asha.http.post(f"/v1/runner/sessions/{SITE}", json={"state": "logged_out"})
    assert r.json()["data"]["sessions"][SITE]["state"] == "logged_out"
    assert sessions_of(asha.id)[SITE]["state"] == "logged_out"
    assert sessions_of(bob.id) == before                                # another runner's sessions untouched

    for body in ({"state": "maybe"}, {"state": None}, {}, {"state": ["ok"]}):
        r = asha.http.post(f"/v1/runner/sessions/{SITE}", json=body)
        assert r.status_code == 422 and err(r) == "invalid_input", body
    r = asha.http.post("/v1/runner/sessions/nowhere-org", json={"state": "ok"})
    assert r.status_code == 404 and err(r) == "site_not_onboarded"
    with session_scope() as s:
        s.add(Site(site_id="example-com", base_url="https://example.com", name="example.com"))
    r = asha.http.post("/v1/runner/sessions/example-com", json={"state": "ok"})
    assert r.status_code == 404 and err(r) == "sign_in_unknown"
    assert set(sessions_of(asha.id)) == {SITE}
    r = TestClient(world["app"]).post(f"/v1/runner/sessions/{SITE}", json={"state": "ok"})
    assert r.status_code == 401
    for body in ({"state": "maybe"}, {}):                               # the token is checked before the body
        r = TestClient(world["app"]).post(f"/v1/runner/sessions/{SITE}", json=body)
        assert r.status_code == 401, body
    for raw in (b"{not json", b"[]", b'"x"', b"\xff\xfe", b""):          # ... even a body that is not an object
        r = TestClient(world["app"]).post(f"/v1/runner/sessions/{SITE}", content=raw,
                                          headers={"content-type": "application/json"})
        assert r.status_code == 401, raw
        r = TestClient(world["app"]).post(f"/v1/runner/sessions/{SITE}", content=raw,
                                          headers={"authorization": "Bearer s0r_nope"})
        assert r.status_code == 401, raw
    for raw in (b"{not json", b"[]", b'"x"'):                          # a live token: then the body is checked
        r = asha.http.post(f"/v1/runner/sessions/{SITE}", content=raw, headers={"content-type": "application/json"})
        assert r.status_code == 422 and err(r) == "invalid_input", raw
    r = asha.http.post(f"/v1/runner/sessions/{SITE}", content=b"")      # an empty body is {}: no state
    assert r.status_code == 422 and err(r) == "invalid_input"
    r = asha.http.post(f"/v1/runner/sessions/{SITE}", content=b" " * (65 * 1024))
    assert r.status_code == 413


def complete_one(runner: Paired) -> str:
    job_id = submit_plan(runner)
    assert runner.claim()["id"] == job_id
    r = complete(runner, job_id, WIRE)
    assert r.status_code == 200, r.text
    return r.json()["data"]["status"]


# ------------------------------------------------------------------ A49: revoke on member removal

def test_removing_a_member_revokes_their_runner(world, monkeypatch):
    app, acme = world["app"], world["acme"]
    add_plan_action("read_profile", PLAN)
    bob = Paired(app, member(app, acme, "bob@acme.org"))
    asha = Paired(app, acme)
    running = submit_plan(bob)
    assert bob.claim()["id"] == running
    fresh_loggers(monkeypatch)      # a logger cached by an earlier test's configure_logging would bypass the capture
    with capture_logs() as logs:
        assert acme.delete(f"/v1/members/{bob.user_id}", headers=H).status_code == 204
    revoked = [e for e in logs if e["event"] == "runner_revoked"]
    assert len(revoked) == 1 and revoked[0]["reason"] == "member_removed" and revoked[0]["runner_id"] == bob.id
    assert revoked[0]["jobs_failed"] == 1

    with session_scope() as s:
        assert s.get(Runner, bob.id).revoked_at is not None
        assert s.get(Runner, asha.id).revoked_at is None               # the other member's runner is untouched
    r = bob.http.post("/v1/runner/claim", json={"protocol": 1})
    assert r.status_code == 401 and err(r) == "runner_revoked"
    j = job_row(running)
    assert (j.status, j.error_code) == ("failed", "runner_lost")
    assert [x["id"] for x in acme.get("/v1/runners").json()["data"]] == [asha.id]

    # re-adding the person does not restore the runner: they pair again
    member(app, acme, "bob@acme.org")
    r = bob.http.post("/v1/runner/claim", json={"protocol": 1})
    assert r.status_code == 401 and err(r) == "runner_revoked"
    assert [x["id"] for x in acme.get("/v1/runners").json()["data"]] == [asha.id]


def test_revoke_member_runners_service(world):
    app, acme = world["app"], world["acme"]
    bob = Paired(app, member(app, acme, "bob@acme.org"))
    with session_scope() as s:
        assert runners.revoke_member_runners(s, bob.tenant_id, bob.user_id) == 1
    with session_scope() as s:
        assert runners.revoke_member_runners(s, bob.tenant_id, bob.user_id) == 0     # already revoked
        assert runners.revoke_member_runners(s, bob.tenant_id, "nobody") == 0


# ------------------------------------------------------------------ A50: runner_busy only when it runs a job

def test_unclaimed_job_is_runner_offline_unless_the_runner_runs_a_job(asha):
    assert asha.claim() is None                                        # online now, nothing running
    idle = submit_plan(asha)
    set_job(idle, claim_deadline_at=now() - timedelta(seconds=1))
    assert runners.wait_local(idle, 5) == "failed"
    j = job_row(idle)
    assert j.error_code == "runner_offline" and j.error == runners.NOT_PICKED_UP
    assert "may have just been stopped" in j.error and "scraper0 agent run" in j.error

    running = submit_plan(asha)
    assert asha.claim()["id"] == running                               # now it runs a job
    waiting = submit_plan(asha)
    set_job(waiting, claim_deadline_at=now() - timedelta(seconds=1))
    assert runners.wait_local(waiting, 5) == "failed"
    assert job_row(waiting).error_code == "runner_busy"
    assert job_row(running).status == "running"


def test_offline_runner_keeps_the_offline_message(asha):
    job_id = submit_plan(asha)                                         # never seen: offline
    set_job(job_id, claim_deadline_at=now() - timedelta(seconds=1))
    assert runners.wait_local(job_id, 5) == "failed"
    j = job_row(job_id)
    assert j.error_code == "runner_offline" and j.error == runners.MESSAGES["runner_offline"]


def test_plan_timeout_constant():
    assert runners.LOCAL_PLAN_TIMEOUT_S == 90 and runners.DEADLINE_MARGIN_S == 45


def test_set_session_service(asha):
    with session_scope() as s:
        r = s.get(Runner, asha.id)
        out = runners.set_session(s, r, SITE, "ok")
        assert out[SITE]["state"] == "ok"
        with pytest.raises(sites.SiteError) as e:
            runners.set_session(s, r, SITE, "unknown")
        assert (e.value.status, e.value.code) == (422, "invalid_input")
    assert sessions_of(asha.id)[SITE]["state"] == "ok"
    rows = select(Runner.id)
    with session_scope() as s:
        assert len(s.execute(rows).all()) == 1


# ------------------------------------------------------------------ progress: the server's own redaction pass

def test_progress_message_and_data_pass_the_generic_rules_before_they_are_stored(asha):
    from test_runners import events
    job_id = submit_plan(asha)
    asha.claim()
    r = asha.http.post(f"/v1/runner/jobs/{job_id}/progress", json={
        "message": "step top: token: abcdef123456 password=hunter2 done",
        "data": {"csrf": CSRF, "note": "password:\xa0pw1 x", "pages": 2, "where": f"{BASE}/in/x?csrfToken=abc"}})
    assert r.status_code == 200 and r.json()["data"] == {"cancel": False}
    progress = job_row(job_id).progress
    assert progress == {"message": "step top: token: [redacted] password=[redacted] done", "csrf": "[redacted]",
                        "note": "password:\xa0[redacted] x", "pages": 2,
                        "where": f"{BASE}/in/x?csrfToken=[redacted]"}
    assert events(job_id, "progress")[-1] == progress
    blob = json.dumps(progress)
    for leaked in ("abcdef123456", "hunter2", CSRF, "pw1", "csrfToken=abc"):
        assert leaked not in blob


def test_progress_message_is_redacted_before_it_is_cut(asha):
    job_id = submit_plan(asha)
    asha.claim()
    secret = "Zq9" * 20                          # a strong value straddling the 300-character cut
    message = "x" * 279 + " password: " + secret
    assert asha.http.post(f"/v1/runner/jobs/{job_id}/progress", json={"message": message}).status_code == 200
    stored = job_row(job_id).progress["message"]
    assert stored == "x" * 279 + " password: [redacted]"
    assert "Zq9" not in stored


def test_progress_without_secrets_is_stored_as_sent(asha):
    job_id = submit_plan(asha)
    asha.claim()
    r = asha.http.post(f"/v1/runner/jobs/{job_id}/progress", json={"message": "step top: reading the profile",
                                                                    "data": {"pages": 1, "step": "top"}})
    assert r.status_code == 200
    assert job_row(job_id).progress == {"message": "step top: reading the profile", "pages": 1, "step": "top"}
