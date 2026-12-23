"""Safety stops over HTTP (spec/local-runner.md P3.5, P3.6, P3.8; A60, A61, A65), slice S: a runner played over the
runner protocol from a thread reports each stop code; /v2 answers with its status, `safety`, `partial`, `usage` and
`Retry-After`; the server sets the cool-down, changes `sessions`, refuses the next call (every tenant), keeps the
error streak, and fails a level-2 job claimed by an older agent as runner_outdated. Offline: no network, no browser."""
import threading
import time

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select, update
from test_local_calls import FakeRunner, err, job_count, local_read
from test_local_plans import (BASE, PLAIN, SITE, Level2Runner, create, lock, make_site, profile_read,  # noqa: F401
                              world)
from test_v2 import H, app, settings, tenants  # noqa: F401 - fixtures

from scraper0.db.models import Job, Membership, RunnerPacing, Tenant, User
from scraper0.db.session import session_scope
from scraper0.services import runners

PROFILE = {"profile": "williamhgates"}
PARTIAL = {"output": {"posts": [{"source_ref": "urn:li:activity:1", "text": "We are hiring AI trainers",
                                 "raw_card": {"outer_html": '<div><input type="hidden" name="csrfToken" '
                                                            'value="ajax:7311459310044452131">post</div>'}}],
                      "stop_reason": None}}
USAGE = {"page_loads": 1, "scrolls": 2, "expands": 1, "menus": 0}
WIRE = {"output": {"name": "Bill Gates"}, "session": "ok"}


def forget_interval():
    """The next call is past LinkedIn's 20 s interval (a cool-down is kept)."""
    with session_scope() as s:
        s.execute(update(RunnerPacing).values(last_job_at=None))


def pacing_row() -> RunnerPacing:
    with session_scope() as s:
        return s.scalar(select(RunnerPacing).where(RunnerPacing.site_id == SITE))


def stop(code, message="linkedin-com showed a security check (checkpoint) at /checkpoint/challenge/: the runner "
                       "stopped at once and opened nothing more. Resolve it in the runner's window.",
         url=f"{BASE}/checkpoint/challenge/", partial=PARTIAL, usage=USAGE):
    def then(rn, job):
        r = rn.http.post(f"/v1/runner/jobs/{job['id']}/fail", json={
            "error": {"code": code, "message": message, "step": "posts", "evidence": {"url": url, "title": "x"}},
            "duration_ms": 9, "usage": usage, "partial": partial})
        assert r.status_code == 200, r.text
    return then


def complete(rn, job):
    r = rn.http.post(f"/v1/runner/jobs/{job['id']}/complete", json={"result": WIRE, "duration_ms": 5, "usage": USAGE})
    assert r.status_code == 200, r.text


def call(world, then):  # noqa: F811
    key, runner = world["acme_key"], world["runner"]
    runner.serve(then)
    r = profile_read(key, runner, input=PROFILE)
    runner.join()
    return r


# ------------------------------------------------------------------ each code → its answer

@pytest.mark.parametrize("code,kind,seconds", [("site_rate_limited", "rate_limited", 900),
                                               ("site_captcha", "captcha", 900),
                                               ("site_checkpoint", "checkpoint", 300)])
def test_a_safety_page_is_503_with_safety_partial_usage_and_a_cooldown(world, code, kind, seconds):  # noqa: F811
    r = call(world, stop(code))
    assert r.status_code == 503, r.text
    e = err(r)
    assert e["code"] == code and e["job_id"]
    assert "(this person's linkedin-com reads are paused until " in e["message"] and e["message"].endswith(
        " India time)")
    s = e["safety"]
    assert (s["kind"], s["url"]) == (kind, f"{BASE}/checkpoint/challenge/")
    assert seconds - 10 <= s["retry_after_s"] <= seconds and s["cooldown_until"]
    assert r.headers["Retry-After"] == str(s["retry_after_s"])
    assert e["usage"] == USAGE
    # the partial posts are kept, after the server's redaction pass (the card's hidden CSRF value is gone)
    post = e["partial"]["output"]["posts"][0]
    assert post["text"] == "We are hiring AI trainers"
    assert "7311459310044452131" not in post["raw_card"]["outer_html"] and "[redacted]" in post["raw_card"]["outer_html"]
    # the job holds the same: error, partial, usage, safety (the kind derived by the server)
    job = world["acme_key"].get(f"/v1/jobs/{e['job_id']}").json()["data"]
    assert job["status"] == "failed" and job["error_code"] == code
    assert job["result"]["safety"]["kind"] == kind and job["result"]["usage"] == USAGE
    assert job["result"]["partial"] == e["partial"]
    assert "7311459310044452131" not in str(job)
    # sessions unchanged by these; the pacing row holds the pause
    [listed] = world["acme"].get("/v1/runners").json()["data"]
    assert SITE not in listed["sessions"]
    assert listed["pacing"][SITE]["cooldown"]["kind"] == kind
    assert listed["pacing"][SITE]["page_loads_today"] == 1
    # the next call is refused at once with no job: 429 cooldown
    forget_interval()
    before = job_count()
    r = profile_read(world["acme_key"], world["runner"], input=PROFILE)
    assert r.status_code == 429, r.text
    e2 = err(r)
    assert (e2["code"], e2["limit"], e2["cooldown_kind"]) == ("runner_rate_limited", "cooldown", kind)
    assert 0 < e2["retry_after_s"] <= seconds and r.headers["Retry-After"] == str(e2["retry_after_s"])
    assert job_count() == before


def test_a_kind_sent_by_the_runner_is_never_trusted(world):  # noqa: F811
    def then(rn, job):
        rn.http.post(f"/v1/runner/jobs/{job['id']}/fail", json={
            "error": {"code": "site_captcha", "message": "captcha", "kind": "logout",
                      "evidence": {"url": f"{BASE}/feed/"}},
            "safety": {"kind": "logout", "cooldown_until": None}, "usage": USAGE})
    e = err(call(world, then))
    assert e["safety"]["kind"] == "captcha" and e["safety"]["cooldown_until"]


def test_needs_login_is_503_logged_out_and_agent_login_ends_its_pause(world):  # noqa: F811
    r = call(world, stop("runner_needs_login", "linkedin-com showed a sign-in page", f"{BASE}/login"))
    assert r.status_code == 503 and err(r)["safety"]["kind"] == "logout"
    assert 290 <= err(r)["safety"]["retry_after_s"] <= 300
    [listed] = world["acme"].get("/v1/runners").json()["data"]
    assert listed["sessions"][SITE]["state"] == "logged_out"
    assert pacing_row().cooldown_kind == "logout"
    forget_interval()
    assert err(profile_read(world["acme_key"], world["runner"], input=PROFILE))["limit"] == "cooldown"
    # `agent login` reports ok: the logout pause ends now
    r = world["runner"].http.post(f"/v1/runner/sessions/{SITE}", json={"state": "ok"})
    assert r.status_code == 200, r.text
    assert (pacing_row().cooldown_kind, pacing_row().cooldown_until) == (None, None)
    r = call(world, complete)
    assert r.status_code == 200, r.text


def test_session_missing_is_503_with_no_pause(world):  # noqa: F811
    r = call(world, stop("runner_session_missing", "no LinkedIn session in this profile", f"{BASE}/feed/",
                         partial=None, usage={"page_loads": 0, "scrolls": 0, "expands": 0, "menus": 0}))
    assert r.status_code == 503, r.text
    e = err(r)
    assert e["safety"] == {"kind": "session_missing", "url": f"{BASE}/feed/", "cooldown_until": None,
                           "retry_after_s": None}
    assert "Retry-After" not in r.headers and "paused" not in e["message"]
    assert e["partial"] is None and e["usage"]["page_loads"] == 0
    [listed] = world["acme"].get("/v1/runners").json()["data"]
    assert listed["sessions"][SITE]["state"] == "logged_out"
    assert listed["pacing"][SITE] == {"page_loads_today": 0, "page_loads_cap": 2000, "cooldown": None}   # settled
    forget_interval()
    assert call(world, complete).status_code == 200


def test_agent_login_does_not_end_a_captcha_pause(world):  # noqa: F811
    assert call(world, stop("site_captcha")).status_code == 503
    assert world["runner"].http.post(f"/v1/runner/sessions/{SITE}", json={"state": "ok"}).status_code == 200
    assert pacing_row().cooldown_kind == "captcha"
    forget_interval()
    r = profile_read(world["acme_key"], world["runner"], input=PROFILE)
    assert r.status_code == 429 and err(r)["cooldown_kind"] == "captcha"


def test_site_http_error_is_422_with_partial_and_no_pause(world):  # noqa: F811
    r = call(world, stop("site_http_error", "linkedin-com answered HTTP 500", f"{BASE}/in/williamhgates/"))
    assert r.status_code == 422, r.text
    e = err(r)
    assert (e["code"], e["reason"]) == ("action_failed", "site_http_error")
    assert e["partial"]["output"]["posts"][0]["text"] == "We are hiring AI trainers" and e["usage"] == USAGE
    assert "safety" not in e and "Retry-After" not in r.headers
    assert (pacing_row().cooldown_until, pacing_row().error_streak) == (None, 1)


def test_a_run_stopped_by_its_page_budget_is_429_page_loads_with_partial(world):  # noqa: F811
    r = call(world, stop("page_budget", "the call reached its page budget (1)", f"{BASE}/in/williamhgates/"))
    assert r.status_code == 429, r.text
    e = err(r)
    assert (e["code"], e["limit"]) == ("runner_rate_limited", "page_loads")
    assert e["job_id"] and e["partial"]["output"]["posts"] and e["usage"] == USAGE
    assert pacing_row().cooldown_until is None


# ------------------------------------------------------------------ every tenant is refused

def test_a_second_tenants_call_for_the_same_person_is_refused_too(world):  # noqa: F811
    assert call(world, stop("site_rate_limited")).status_code == 503
    # a@acme.org is also a member of zed, with a runner paired there
    with session_scope() as s:
        u = s.scalar(select(User).where(User.email == "a@acme.org"))
        zed = s.scalar(select(Tenant).where(Tenant.slug == "zed"))
        s.add(Membership(user_id=u.id, tenant_id=zed.id))
        s.flush()
        _, code, _ = runners.create_pairing(s, zed.id, u.id, "zed machine")
    p = TestClient(world["app"]).post("/v1/runner/pair", json={"code": code, "platform": "test",
                                                               "agent_version": "0.3.0", "protocol": 1})
    assert p.status_code == 201, p.text
    zr = Level2Runner.__new__(Level2Runner)
    zr.http = TestClient(world["app"], headers={"Authorization": f"Bearer {p.json()['data']['token']}"})
    zr.email, zr.jobs, zr.errors, zr._threads = "a@acme.org", [], [], []
    zr.online()
    forget_interval()
    before = job_count()
    r = local_read(world["zed_key"], site=SITE, action="read_profile", run_as="a@acme.org", timeout_s=5,
                   input=PROFILE)
    assert r.status_code == 429, r.text
    assert (err(r)["limit"], err(r)["cooldown_kind"]) == ("cooldown", "rate_limited")
    assert job_count() == before


# ------------------------------------------------------------------ the error streak

def test_four_http_errors_then_a_success_set_no_pause_and_five_in_a_row_do(world):  # noqa: F811
    for _ in range(4):
        forget_interval()
        assert call(world, stop("site_http_error", "HTTP 500", f"{BASE}/x")).status_code == 422
    assert pacing_row().error_streak == 4
    forget_interval()
    assert call(world, complete).status_code == 200
    assert (pacing_row().error_streak, pacing_row().cooldown_until) == (0, None)
    for i in range(5):
        forget_interval()
        code = "job_timeout" if i % 2 else "site_http_error"
        r = call(world, stop(code, "it failed", f"{BASE}/x"))
        assert r.status_code == 422, r.text
    row = pacing_row()
    assert (row.cooldown_kind, row.error_streak) == ("error_streak", 0)
    forget_interval()
    r = profile_read(world["acme_key"], world["runner"], input=PROFILE)
    assert r.status_code == 429 and err(r)["cooldown_kind"] == "error_streak"
    assert 890 <= err(r)["retry_after_s"] <= 900


def test_other_failures_neither_count_nor_reset_the_streak(world):  # noqa: F811
    forget_interval()
    call(world, stop("site_http_error", "HTTP 500", f"{BASE}/x"))
    forget_interval()
    assert call(world, stop("plan_failed", "LinkedIn shows no profile", f"{BASE}/x")).status_code == 422
    assert pacing_row().error_streak == 1


# ------------------------------------------------------------------ an older agent and a level-2 plan

def test_a_level_2_job_claimed_without_plan_level_is_runner_outdated_and_the_next_job_still_claimed(world):  # noqa: F811
    acme, key = world["acme"], world["acme_key"]
    old = world["runner"]                    # the same paired runner; its claims below send no plan_level
    # a level-1 local plan on another site, queued after the LinkedIn (level 2) one
    ex = make_site(acme, "https://example.com")
    assert create(acme, ex, "plain", PLAIN, run_on="local").status_code == 201
    assert lock(acme, ex, "plain").status_code == 200
    r = local_read(key, site=SITE, action="read_profile", run_as=old.email, timeout_s=0, input=PROFILE)
    assert r.status_code == 202, r.text
    first = r.json()["data"]["job_id"]
    r = local_read(key, site=ex, action="plain", run_as=old.email, timeout_s=0, input={"profile": "x"})
    assert r.status_code == 202, r.text
    second = r.json()["data"]["job_id"]
    assert pacing_row().day_page_loads == 1
    # the agent from before Phase 3 sends no plan_level
    resp = old.http.post("/v1/runner/claim", json={"wait_s": 0, "agent_version": "0.1.0", "protocol": 1})
    assert resp.status_code == 200, resp.text
    job = resp.json()["data"]["job"]
    assert job is not None and job["id"] == second and "budget" in job and job["budget"] == {"page_loads": 1}
    got = key.get(f"/v1/jobs/{first}").json()["data"]
    assert (got["status"], got["error_code"]) == ("failed", "runner_outdated")
    assert "too old for read_profile" in got["error"] and "scraper0 agent run" in got["error"]
    assert pacing_row().day_page_loads == 0                                     # refunded: nothing was opened
    with session_scope() as s:
        assert s.get(Job, first).runner_id is None                              # never handed out


def test_runner_outdated_is_503_in_v2(world):  # noqa: F811
    key, runner = world["acme_key"], world["runner"]
    old = FakeRunner.__new__(FakeRunner)
    old.http, old.email, old.jobs, old.errors, old._threads = runner.http, runner.email, [], [], []

    def claim_old():
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline:
            with session_scope() as s:
                if s.scalar(select(Job.id).where(Job.status == "queued")):
                    break
            time.sleep(0.02)
        old.http.post("/v1/runner/claim", json={"wait_s": 0, "agent_version": "0.1.0", "protocol": 1})

    t = threading.Thread(target=claim_old, daemon=True)
    t.start()
    r = profile_read(key, runner, input=PROFILE)
    t.join(15)
    assert r.status_code == 503, r.text
    assert err(r)["code"] == "runner_outdated" and err(r)["safety"] is None


def test_claim_plan_level_values():
    assert [runners.plan_level_of(v) for v in (None, 1, 2, 3, 0, -1, True, "2", 2.0)] == [1, 1, 2, 3, 1, 1, 1, 1, 1]
