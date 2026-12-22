"""Long calls (spec/local-runner.md P3.7, P3.8; A64), slice S: `timeout_s: 0` answers 202 at once after every check,
`GET /v1/jobs/{id}` enforces a local job's deadlines, a plan's run_timeout_s is the job's limit, `fail` is read like
`complete` (token first, 10 MB cap) and lands with a 9 MB partial, cancels reach the runner and refund an unclaimed
job, and the contract of a long plan shows `"timeout_s": 0` and the poll. Offline: no network, no browser."""
import json
import time
from datetime import timedelta

from fastapi.testclient import TestClient
from sqlalchemy import select, update
from test_local_calls import RENDER, err, job_count, local_read, setup_action
from test_local_plans import BASE, SITE, world  # noqa: F401 - fixture
from test_v2 import H, app, settings, tenants  # noqa: F401 - fixtures

from scraper0.db.models import Job, Runner, RunnerPacing, now
from scraper0.db.session import session_scope

PROFILE = {"profile": "williamhgates"}
SEARCH = {"keywords": "hiring ai trainer", "max_posts": 3, "max_scrolls": 1, "max_expands": 3, "max_permalinks": 0}


def submit(world, action="read_profile", input=PROFILE, **body):  # noqa: F811
    return local_read(world["acme_key"], site=SITE, action=action, run_as=world["runner"].email,
                      **{"timeout_s": 0, "input": input, **body})


def loads_today(site_id: str = SITE) -> int:
    with session_scope() as s:
        return s.scalar(select(RunnerPacing.day_page_loads).where(RunnerPacing.site_id == site_id)) or 0


def offline(runner_email: str) -> None:  # noqa: ARG001 - every runner of the test is this person's
    with session_scope() as s:
        s.execute(update(Runner).values(last_seen_at=now() - timedelta(hours=1)))


# ------------------------------------------------------------------ timeout_s 0

def test_timeout_0_answers_202_at_once_and_the_job_is_followed(world):  # noqa: F811
    t0 = time.monotonic()
    r = submit(world)
    assert r.status_code == 202, r.text
    assert time.monotonic() - t0 < 2
    job_id = r.json()["data"]["job_id"]
    got = world["acme_key"].get(f"/v1/jobs/{job_id}").json()["data"]
    assert got["status"] == "queued"
    job = world["runner"].claim()
    assert job["id"] == job_id
    r = world["runner"].http.post(f"/v1/runner/jobs/{job_id}/progress",
                                  json={"message": "scrolling", "data": {"page_loads": 1, "scrolls": 2, "cards": 9}})
    assert r.status_code == 200 and r.json()["data"]["cancel"] is False
    got = world["acme_key"].get(f"/v1/jobs/{job_id}").json()["data"]
    assert got["status"] == "running" and got["progress"]["cards"] == 9
    r = world["runner"].http.post(f"/v1/runner/jobs/{job_id}/complete", json={
        "result": {"output": {"name": "Bill Gates"}, "session": "ok"}, "duration_ms": 50,
        "usage": {"page_loads": 1, "scrolls": 2, "expands": 0, "menus": 0, "other": 5, "bad": -1}})
    assert r.status_code == 200, r.text
    got = world["acme_key"].get(f"/v1/jobs/{job_id}").json()["data"]
    assert got["status"] == "succeeded" and got["result"]["data"] == {"name": "Bill Gates"}
    assert got["result"]["usage"] == {"page_loads": 1, "scrolls": 2, "expands": 0, "menus": 0}


def test_timeout_0_still_runs_every_check_first(world):  # noqa: F811
    assert submit(world).status_code == 202
    before = job_count()
    r = submit(world)                                                          # within the 20 s interval
    assert r.status_code == 429 and err(r)["limit"] == "interval" and r.headers["Retry-After"]
    r = submit(world, input={})                                                # a bad input
    assert r.status_code == 422 and err(r)["code"] == "invalid_input"
    offline(world["runner"].email)
    with session_scope() as s:
        s.execute(update(RunnerPacing).values(last_job_at=None))
    r = submit(world)                                                          # an offline runner
    assert r.status_code == 503 and err(r)["code"] == "runner_offline"
    assert job_count() == before                                               # none of them queued a job


def test_a_poll_turns_an_unclaimed_job_into_runner_offline_and_refunds_it(world, settings):  # noqa: F811
    r = submit(world)
    job_id = r.json()["data"]["job_id"]
    assert loads_today() == 1
    offline(world["runner"].email)
    with session_scope() as s:                                                  # past the claim window, no tick
        s.execute(update(Job).where(Job.id == job_id).values(claim_deadline_at=now() - timedelta(seconds=1)))
    got = world["acme_key"].get(f"/v1/jobs/{job_id}").json()["data"]
    assert (got["status"], got["error_code"]) == ("failed", "runner_offline")
    assert loads_today() == 0                                                   # never claimed: refunded


def test_a_poll_of_a_running_job_with_no_heartbeat_is_runner_lost(world, settings):  # noqa: F811
    job_id = submit(world).json()["data"]["job_id"]
    assert world["runner"].claim()["id"] == job_id
    with session_scope() as s:
        s.execute(update(Job).where(Job.id == job_id).values(
            heartbeat_at=now() - timedelta(seconds=settings.runner_lost_s + 5)))
    got = world["acme_key"].get(f"/v1/jobs/{job_id}").json()["data"]
    assert (got["status"], got["error_code"]) == ("failed", "runner_lost")
    assert loads_today() == 1                                                   # no report: the reservation is kept


# ------------------------------------------------------------------ run_timeout_s

def test_a_run_timeout_900_plan_queues_its_own_limit(world):  # noqa: F811
    acme = world["acme"]
    assert acme.post(f"/v2/sites/{SITE}/actions/search_posts/versions/1/lock", headers=H).status_code == 200
    r = submit(world, action="search_posts", input=SEARCH)
    assert r.status_code == 202, r.text
    job_id = r.json()["data"]["job_id"]
    with session_scope() as s:
        local = s.get(Job, job_id).input["local"]
    assert local["options"] == {"timeout_s": 900} and local["plan_level"] == 2
    assert local["budget"]["page_loads"] == 1
    job = world["runner"].claim()
    assert job["id"] == job_id
    assert (job["options"], job["deadline_s"], job["budget"]) == ({"timeout_s": 900}, 945, {"page_loads": 1})
    assert job["input"]["keywords"] == "hiring ai trainer" and job["input"]["date_posted"] == "past-week"
    # read_profile has no run_timeout_s: the Phase 2 limit (90 / 135)
    with session_scope() as s:
        s.execute(update(RunnerPacing).values(last_job_at=None))
    world["runner"].http.post(f"/v1/runner/jobs/{job_id}/fail", json={"error": {"code": "cancelled"}})
    second = submit(world).json()["data"]["job_id"]
    job = world["runner"].claim()
    assert job["id"] == second and (job["options"], job["deadline_s"]) == ({"timeout_s": 90}, 135)


def test_the_contract_of_a_long_plan_submits_with_timeout_0_and_polls(world):  # noqa: F811
    acme = world["acme"]
    r = acme.post(f"/v2/sites/{SITE}/actions/search_posts/versions/1/lock", headers=H)
    assert r.status_code == 200, r.text
    curl = r.json()["data"]["curl"]
    assert '"timeout_s": 0' in curl and '"run_as": "<member email>"' in curl
    assert "/v1/jobs/<job_id>" in curl
    short = acme.get(f"/v2/sites/{SITE}/actions/read_profile/contract", headers=H).json()["data"]["curl"]
    assert '"timeout_s": 60' in short and "/v1/jobs/" not in short             # a short plan: unchanged


# ------------------------------------------------------------------ fail is read like complete

def test_a_fail_with_a_9_mb_partial_lands(world):  # noqa: F811
    job_id = submit(world).json()["data"]["job_id"]
    assert world["runner"].claim()["id"] == job_id
    posts = [{"source_ref": f"urn:li:activity:{i}", "text": "x" * 9000} for i in range(1000)]     # about 9 MB
    body = json.dumps({"error": {"code": "site_rate_limited", "message": "a rate limit (HTTP 429)",
                                 "evidence": {"url": f"{BASE}/search/"}},
                       "usage": {"page_loads": 1}, "partial": {"output": {"posts": posts}}})
    assert 8_500_000 < len(body) < 10 * 1024 * 1024
    r = world["runner"].http.post(f"/v1/runner/jobs/{job_id}/fail", content=body,
                                  headers={"Content-Type": "application/json"})
    assert r.status_code == 200, r.text
    got = world["acme_key"].get(f"/v1/jobs/{job_id}").json()["data"]
    assert got["error_code"] == "site_rate_limited" and len(got["result"]["partial"]["output"]["posts"]) == 1000


def test_a_fail_over_10_mb_is_413_and_the_token_is_checked_first(world):  # noqa: F811
    job_id = submit(world).json()["data"]["job_id"]
    assert world["runner"].claim()["id"] == job_id
    big = json.dumps({"error": {"code": "plan_failed"}, "partial": {"output": {"t": "x" * (11 * 1024 * 1024)}}})
    r = world["runner"].http.post(f"/v1/runner/jobs/{job_id}/fail", content=big,
                                  headers={"Content-Type": "application/json"})
    assert r.status_code == 413 and err(r)["code"] == "payload_too_large"
    assert err(r)["message"] == "the failure report is larger than 10 MB"
    anon = TestClient(world["app"])
    r = anon.post(f"/v1/runner/jobs/{job_id}/fail", content=big, headers={"Content-Type": "application/json"})
    assert r.status_code == 401, r.text                                       # never the 413: not read at all
    r = anon.post(f"/v1/runner/jobs/{job_id}/fail", content=b"{not json",
                  headers={"Authorization": "Bearer s0r_wrong", "Content-Type": "application/json"})
    assert r.status_code == 401
    with session_scope() as s:
        assert s.get(Job, job_id).status == "running"
    r = world["runner"].http.post(f"/v1/runner/jobs/{job_id}/fail", content=b"[1]",
                                  headers={"Content-Type": "application/json"})
    assert r.status_code == 422 and err(r)["code"] == "invalid_input"
    r = world["runner"].http.post(f"/v1/runner/jobs/{job_id}/fail")                    # no body: still lands
    assert r.status_code == 200 and r.json()["data"]["status"] == "failed"


def test_a_partial_that_is_not_an_object_is_dropped_and_bad_usage_ignored(world):  # noqa: F811
    job_id = submit(world).json()["data"]["job_id"]
    assert world["runner"].claim()["id"] == job_id
    r = world["runner"].http.post(f"/v1/runner/jobs/{job_id}/fail", json={
        "error": {"code": "plan_failed", "message": "no"}, "partial": {"output": [1, 2]},
        "usage": {"page_loads": "1", "scrolls": True, "expands": -3}})
    assert r.status_code == 200
    result = world["acme_key"].get(f"/v1/jobs/{job_id}").json()["data"]["result"]
    assert "partial" not in result and "usage" not in result
    assert loads_today() == 1                                                  # no usable report: all kept


# ------------------------------------------------------------------ cancel

def test_a_cancel_reaches_the_runner_and_ends_cancelled_with_its_partial(world):  # noqa: F811
    key = world["acme_key"]
    job_id = submit(world).json()["data"]["job_id"]
    assert world["runner"].claim()["id"] == job_id
    assert key.post(f"/v1/jobs/{job_id}/cancel").status_code == 200
    r = world["runner"].http.post(f"/v1/runner/jobs/{job_id}/progress", json={})
    assert r.json()["data"]["cancel"] is True                                   # the next heartbeat carries it
    r = world["runner"].http.post(f"/v1/runner/jobs/{job_id}/fail", json={
        "error": {"code": "cancelled", "message": "cancelled"}, "usage": {"page_loads": 1},
        "partial": {"output": {"posts": [{"text": "one"}]}}})
    assert r.json()["data"]["status"] == "cancelled"
    got = key.get(f"/v1/jobs/{job_id}").json()["data"]
    assert got["status"] == "cancelled" and got["result"]["partial"]["output"]["posts"] == [{"text": "one"}]


def test_a_job_cancelled_before_any_claim_is_refunded(world):  # noqa: F811
    key = world["acme_key"]
    job_id = submit(world).json()["data"]["job_id"]
    assert loads_today() == 1
    assert key.post(f"/v1/jobs/{job_id}/cancel").json()["data"]["status"] == "cancelled"
    assert loads_today() == 0
    assert key.post(f"/v1/jobs/{job_id}/cancel").status_code == 200 and loads_today() == 0   # once


def test_a_synchronous_call_that_outlives_its_timeout_answers_202(world):  # noqa: F811
    r = local_read(world["acme_key"], site=SITE, action="read_profile", run_as=world["runner"].email,
                   timeout_s=0.3, input=PROFILE)
    assert r.status_code == 202 and r.json()["data"]["job_id"]


# ------------------------------------------------------------------ a render job's one page load (P3.6)

RENDER_SITE = "example-com"


def submit_render(world):  # noqa: F811
    setup_action(world["acme"])
    r = local_read(world["acme_key"], site=RENDER_SITE, action="render_page", run_as=world["runner"].email,
                   timeout_s=0, input={"url": "https://example.com/pricing"})
    assert r.status_code == 202, r.text
    job_id = r.json()["data"]["job_id"]
    assert loads_today(RENDER_SITE) == 1
    with session_scope() as s:                                                  # carried while queued
        assert s.get(Job, job_id).input["local"]["budget"]["page_loads"] == 1
    return job_id


def test_an_unclaimed_render_job_is_refunded_at_its_claim_deadline(world):  # noqa: F811
    job_id = submit_render(world)
    offline(world["runner"].email)
    with session_scope() as s:
        s.execute(update(Job).where(Job.id == job_id).values(claim_deadline_at=now() - timedelta(seconds=1)))
    got = world["acme_key"].get(f"/v1/jobs/{job_id}").json()["data"]
    assert (got["status"], got["error_code"]) == ("failed", "runner_offline")
    assert loads_today(RENDER_SITE) == 0
    world["acme_key"].get(f"/v1/jobs/{job_id}")
    assert loads_today(RENDER_SITE) == 0                                        # refunded once


def test_a_render_job_cancelled_while_queued_is_refunded(world):  # noqa: F811
    key = world["acme_key"]
    job_id = submit_render(world)
    assert key.post(f"/v1/jobs/{job_id}/cancel").json()["data"]["status"] == "cancelled"
    assert loads_today(RENDER_SITE) == 0
    assert key.post(f"/v1/jobs/{job_id}/cancel").status_code == 200 and loads_today(RENDER_SITE) == 0


def test_a_claimed_render_job_stays_charged_its_one_page_load(world):  # noqa: F811
    job_id = submit_render(world)
    job = world["runner"].claim()
    assert job["id"] == job_id and job["type"] == "render" and "budget" not in job      # the Phase 2 render job
    with session_scope() as s:                                                  # the claim took the budget off
        assert "budget" not in s.get(Job, job_id).input["local"]
    r = world["runner"].http.post(f"/v1/runner/jobs/{job_id}/complete", json={
        "result": RENDER, "duration_ms": 5, "usage": {"page_loads": 0}})
    assert r.status_code == 200, r.text
    assert loads_today(RENDER_SITE) == 1                                        # a report of 0 refunds nothing
    with session_scope() as s:
        s.execute(update(RunnerPacing).values(last_job_at=None))
    second = local_read(world["acme_key"], site=RENDER_SITE, action="render_page", run_as=world["runner"].email,
                        timeout_s=0, input={"url": "https://example.com/"}).json()["data"]["job_id"]
    assert world["runner"].claim()["id"] == second
    r = world["runner"].http.post(f"/v1/runner/jobs/{second}/fail", json={"error": {"code": "site_http_error",
                                                                                     "message": "HTTP 500"}})
    assert r.status_code == 200 and loads_today(RENDER_SITE) == 2               # no report: kept
