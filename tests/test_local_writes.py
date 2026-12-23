"""Local writes through /v2 (spec/local-runner.md P5.5, P5.8; slice S): the check order before anything is queued,
the replay of a stored record before the runner check, run_as and pacing refusals with no job, 200 on success with
the record `succeeded`, 202 at `timeout_s: 0` then the job and a replay, `force: true`, two concurrent calls with one
key → one job, `runner_outdated` for a level-2 claim (record failed, page loads refunded), and the contract of
`schedule_post`. The runner is played over the runner protocol's HTTP endpoints, from a thread when a call waits.
Offline: no network, no browser, no AI."""
import copy
import json
import threading
import time
from datetime import datetime, timedelta, timezone

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import func, select, update
from test_local_calls import FakeRunner, err, job_count, post_json
from test_v2 import H, app, settings, tenants  # noqa: F401 - fixtures

from scraper0 import site_plans
from scraper0.db.models import ActionVersion, Job, Runner, RunnerPacing, SiteAction, WriteRecord, now
from scraper0.db.session import session_scope
from scraper0.services import runners

LI = "linkedin-com"
LI_BASE = "https://www.linkedin.com"
EX = "example-com"                    # a test site with the default pacing (no interval): writes back to back
EX_BASE = "https://www.example.com"
WIRE_STATS = {"outcomes": {}, "alternatives": {}, "targets": {}, "retries": 0, "failed_step": None, "ms": 900,
              "ai_calls": 0}


# ------------------------------------------------------------------ helpers (shared by the Phase 5 server tests)

def when(days: float = 10, minutes: int = 0) -> str:
    """A time `days` ahead (plus `minutes`), on a quarter hour, as canonical UTC."""
    t = datetime.now(timezone.utc) + timedelta(days=days, minutes=minutes)
    t = t.replace(minute=(t.minute // 15) * 15, second=0, microsecond=0)
    return t.strftime("%Y-%m-%dT%H:%M:00Z")


def post_input(text: str = "scraper0 test post, please ignore", days: float = 10, **more) -> dict:
    return {"page": "smalltech-test", "text": text, "scheduled_at": when(days), **more}


def schedule_output(inp: dict, post_id: str = "urn:li:share:7001") -> dict:
    return {"page": {"page_id": "90001", "slug": "smalltech-test", "name": "SmallTech Test"}, "post_id": post_id,
            "scheduled_at": inp["scheduled_at"], "edit_url": None, "text_excerpt": inp["text"][:100],
            "verified": True}


def wire(output: dict) -> dict:
    return {"output": output, "session": "ok", "final_url": f"{LI_BASE}/company/90001/admin/page-posts/scheduled/",
            "calls": [], "stats": dict(WIRE_STATS)}


class WriteRunner(FakeRunner):
    """A runner whose agent declares plan_level 3 (P5.10) and speaks the commit handshake."""
    level = 3

    def claim(self, wait_s: float = 0):
        r = self.http.post("/v1/runner/claim", json={"wait_s": wait_s, "agent_version": "0.5.0", "protocol": 1,
                                                     "plan_level": self.level})
        assert r.status_code == 200, r.text
        return r.json()["data"]["job"]

    def commit(self, job_id: str) -> dict:
        r = self.http.post(f"/v1/runner/jobs/{job_id}/progress",
                           json={"message": "submitting", "data": {"submit_started": True}})
        assert r.status_code == 200, r.text
        return r.json()["data"]

    def done(self, job_id: str, output: dict, usage=None, capture=None):
        body = {"result": wire(output), "duration_ms": 40, "usage": usage or {"page_loads": 2}}
        if capture is not None:
            body["capture"] = capture
        return self.http.post(f"/v1/runner/jobs/{job_id}/complete", json=body)

    def failed(self, job_id: str, code: str, message: str = "it failed", committed=None, capture=None, step=None,
               usage=None, evidence=None):
        body: dict = {"error": {"code": code, "message": message, "step": step, "evidence": evidence},
                      "duration_ms": 30, "usage": usage or {"page_loads": 1}}
        if committed is not None:
            body["committed"] = committed
        if capture is not None:
            body["capture"] = capture
        return self.http.post(f"/v1/runner/jobs/{job_id}/fail", json=body)


class Level2Runner(WriteRunner):
    level = 2


def write_call(c, action="schedule_post", site=LI, key=None, **body):
    headers = {"Idempotency-Key": key} if key is not None else {}
    if isinstance(c, TestClient) and "x-api-key" not in {k.lower() for k in c.headers}:
        headers.update(H)
    return post_json(c, f"/v2/sites/{site}/actions/{action}/write", body, headers)


def dry_call(c, version=1, action="schedule_post", site=LI, headers=None, **body):
    h = dict(headers if headers is not None else ({} if "x-api-key" in {k.lower() for k in c.headers} else H))
    return post_json(c, f"/v2/sites/{site}/actions/{action}/versions/{version}/dry-run", body, h)


def lock(c, site, name, n=1):
    r = c.post(f"/v2/sites/{site}/actions/{name}/versions/{n}/lock", headers=H)
    assert r.status_code == 200, r.text
    return r.json()["data"]


def make_site(c, base_url) -> str:
    r = c.post("/v2/sites", json={"base_url": base_url}, headers=H)
    assert r.status_code in (200, 201), r.text
    return r.json()["data"]["site_id"]


def shipped(name: str) -> dict:
    return copy.deepcopy(site_plans.load(LI, name))


def add_write_action(c, site, name, plan=None, locked=True):
    """A local write action on `site` from the shipped plan of that name (or `plan`)."""
    r = c.post(f"/v2/sites/{site}/actions", json={"name": name, "plan": plan or shipped(name), "run_on": "local"},
               headers=H)
    assert r.status_code == 201, r.text
    assert r.json()["data"]["run_on"] == "local"
    if locked:
        lock(c, site, name)


def records(action="schedule_post") -> list[WriteRecord]:
    with session_scope() as s:
        return list(s.scalars(select(WriteRecord).where(WriteRecord.action == action).order_by(WriteRecord.id)))


def record(key: str) -> WriteRecord:
    with session_scope() as s:
        return s.scalar(select(WriteRecord).where(WriteRecord.idem_key == key))


def loads_today(site_id: str = LI) -> int:
    with session_scope() as s:
        return s.scalar(select(RunnerPacing.day_page_loads).where(RunnerPacing.site_id == site_id)) or 0


def unpace() -> None:
    """Past LinkedIn's 20 s interval (the other counters kept)."""
    with session_scope() as s:
        s.execute(update(RunnerPacing).values(last_job_at=None))


def offline() -> None:
    with session_scope() as s:
        s.execute(update(Runner).values(last_seen_at=now() - timedelta(hours=1)))


def job_of(job_id: str) -> Job:
    with session_scope() as s:
        return s.get(Job, job_id)


@pytest.fixture(autouse=True)
def fast(settings, monkeypatch):  # noqa: F811
    monkeypatch.setattr(runners, "CLAIM_RECHECK_S", 0.02)


@pytest.fixture
def wworld(app, tenants):  # noqa: F811
    """acme's admin a@acme.org has a paired, online level-3 runner; LinkedIn's schedule_post and
    delete_scheduled_post drafts are locked, and example-com has both locked too (no pacing interval)."""
    acme = tenants["acme"]
    lock(acme, LI, "schedule_post")
    lock(acme, LI, "delete_scheduled_post")
    make_site(acme, EX_BASE)
    add_write_action(acme, EX, "schedule_post")
    add_write_action(acme, EX, "delete_scheduled_post")
    return {**tenants, "app": app, "runner": WriteRunner(app, acme).online()}


# ------------------------------------------------------------------ the check order (P5.5 step 1 and 2)

def test_the_check_order_before_anything_is_queued(wworld):  # noqa: F811
    key, runner = wworld["acme_key"], wworld["runner"]
    base = {"input": post_input(), "run_as": runner.email, "timeout_s": 0}
    # each check alone, and the earlier one first when two fail
    r = write_call(key, **{**base, "auth": {}})
    assert r.status_code == 422 and err(r)["code"] == "invalid_input" and "auth" in err(r)["message"]
    r = write_call(key, **{**base, "auth": {"password": "x"}, "timeout_s": 601})
    assert r.status_code == 422 and "auth" in err(r)["message"]
    r = write_call(key, **{**base, "timeout_s": 601})
    assert r.status_code == 422 and "timeout_s" in err(r)["message"]
    r = write_call(key, key="k" * 201, **{**base, "timeout_s": 601})
    assert r.status_code == 422 and "timeout_s" in err(r)["message"]
    r = write_call(key, key="k" * 201, **base)
    assert r.status_code == 422 and "Idempotency-Key" in err(r)["message"]
    naive = {**base["input"], "scheduled_at": when()[:-1]}                   # no offset
    r = write_call(key, key="k" * 201, **{**base, "input": naive})
    assert r.status_code == 422 and "Idempotency-Key" in err(r)["message"]
    r = write_call(key, **{**base, "input": naive})
    assert r.status_code == 422 and err(r)["code"] == "invalid_input" and "offset" in err(r)["message"]
    soon = when(days=0, minutes=59)                                           # under 60 minutes, on a quarter hour
    r = write_call(key, **{**base, "input": {**base["input"], "scheduled_at": soon}})
    assert r.status_code == 422 and err(r)["code"] == "invalid_input", r.text
    assert "60 minutes" in err(r)["message"]
    r = write_call(key, **{**base, "input": {**base["input"], "scheduled_at": when(days=91)}})
    assert r.status_code == 422 and "90 days" in err(r)["message"]
    t = datetime.now(timezone.utc) + timedelta(days=3)
    r = write_call(key, **{**base, "input": {**base["input"],
                                             "scheduled_at": t.replace(minute=7, second=0).strftime("%Y-%m-%dT%H:%M:00Z")}})
    assert r.status_code == 422 and "quarter hour" in err(r)["message"]
    for bad in ({**base["input"], "text": ""}, {**base["input"], "text": "x" * 3001},
                {k: v for k, v in base["input"].items() if k != "page"}, {**base["input"], "page": "company/../feed"}):
        r = write_call(key, **{**base, "input": bad})
        assert r.status_code == 422 and err(r)["code"] == "invalid_input", (bad, r.text)
    for bad in ({"force": "yes"}, {"run_as": 5}, {"run_as": "x" * 321}, {"input": [1]}):
        r = write_call(key, **{**base, **bad})
        assert r.status_code == 422 and err(r)["code"] == "invalid_input", (bad, r.text)

    # a write version that cannot run locally (a captcha step): plan_not_local, before the input is looked at
    plan = shipped("schedule_post")
    plan["steps"].insert(2, {"id": "cap", "type": "captcha", "image": {"css": "img.captcha"},
                             "input": {"css": "input.captcha"}})
    with session_scope() as s:
        a = s.scalar(select(SiteAction).where(SiteAction.site_id == EX, SiteAction.name == "schedule_post"))
        v = s.scalar(select(ActionVersion).where(ActionVersion.action_id == a.id, ActionVersion.version == 1))
        v.implementation_snapshot = {"implementation": "plan", "plan": plan}      # a lock made before the rule
    r = write_call(key, site=EX, **{**base, "input": naive})
    assert r.status_code == 422, r.text
    assert (err(r)["code"], err(r)["reason"]) == ("action_failed", "plan_not_local") and "job_id" not in err(r)

    assert job_count() == 0 and records() == []
    with session_scope() as s:
        assert s.scalar(select(func.count()).select_from(RunnerPacing)) == 0       # nothing counted


def test_the_queued_input_is_canonical_and_the_default_key_does_not_change_with_the_offset(wworld):  # noqa: F811
    key, runner = wworld["acme_key"], wworld["runner"]
    utc = when(days=5)
    t = datetime.fromisoformat(utc.replace("Z", "+00:00")).astimezone(timezone(timedelta(hours=5, minutes=30)))
    local = t.strftime("%Y-%m-%dT%H:%M:00+05:30")
    inp = {"page": f"{LI_BASE}/company/smalltech-test/", "text": "hello\r\nworld", "scheduled_at": local}
    r = write_call(key, site=EX, input=inp, run_as=runner.email, timeout_s=0)
    assert r.status_code == 202, r.text
    first = r.json()["data"]
    assert first["status"] == "running" and first["replayed"] is False and first["job_id"]
    j = job_of(first["job_id"])
    assert j.kind == "site_write" and j.runner_user_id is not None
    assert j.input["data"] == {"page": "smalltech-test", "text": "hello\nworld", "scheduled_at": utc}
    local_block = j.input["local"]
    assert local_block["type"] == "plan" and local_block["plan_level"] == 3
    assert local_block["write"] == {"dry_run": False} and local_block["options"] == {"timeout_s": 600}
    assert local_block["budget"]["page_loads"] == 2
    assert (j.input["run_as"], j.input["idempotency_key"]) == (runner.email, first["idempotency_key"])
    # the same instant written in UTC is the same default key: a replay
    again = write_call(key, site=EX, input={**inp, "scheduled_at": utc, "text": "hello\nworld"},
                       run_as=runner.email, timeout_s=0)
    assert again.status_code == 202 and again.json()["data"]["replayed"] is True
    assert again.json()["data"]["idempotency_key"] == first["idempotency_key"] and job_count() == 1
    job = runner.claim()
    assert job["id"] == first["job_id"] and job["kind"] == "site_write" and job["write"] == {"dry_run": False}
    assert job["plan"]["mode"] == "write" and job["deadline_s"] == 645 and job["budget"] == {"page_loads": 2}


# ------------------------------------------------------------------ replay, refusals, success

def test_a_stored_success_replays_with_the_runner_offline(wworld):  # noqa: F811
    key, runner = wworld["acme_key"], wworld["runner"]
    inp = post_input()

    def run(rn, job):
        assert rn.commit(job["id"]) == {"cancel": False, "commit": True}
        assert rn.done(job["id"], schedule_output(job["input"])).status_code == 200

    runner.serve(run)
    r = write_call(key, key="content0-post-1", input=inp, run_as=runner.email, timeout_s=20)
    runner.join()
    assert r.status_code == 200, r.text
    d = r.json()["data"]
    assert d["status"] == "succeeded" and d["replayed"] is False and d["run_as"] == runner.email
    assert d["output"]["post_id"] == "urn:li:share:7001" and d["idempotency_key"] == "content0-post-1"
    assert d["usage"]["page_loads"] == 2
    assert d["write"] == {"status": "succeeded", "submit_started": True, "committed": True, "verified": True}
    rec = record("content0-post-1")
    assert (rec.status, rec.submit_started, rec.job_id) == ("succeeded", True, d["job_id"])
    assert rec.output["post_id"] == "urn:li:share:7001"
    job = key.get(f"/v1/jobs/{d['job_id']}").json()["data"]
    assert job["status"] == "succeeded" and job["result"]["write"]["committed"] is True

    offline()
    before = job_count()
    r = write_call(key, key="content0-post-1", input=inp, run_as="nobody@acme.org", timeout_s=20)
    assert r.status_code == 200, r.text
    again = r.json()["data"]
    assert again["replayed"] is True and again["output"] == d["output"] and again["job_id"] == d["job_id"]
    assert job_count() == before                                             # no runner, no pacing, no job


def test_a_replay_near_or_past_the_window_floor_answers_the_stored_outcome(wworld, monkeypatch):  # noqa: F811
    """P5.5 step 3 before the scheduler window: a caller replaying (same key, or the same input's default key)
    after the clock moved so the post is 50 minutes ahead, or already past, gets the stored outcome, while a NEW
    write of that input is refused by the window."""
    from scraper0.services import site_calls
    key, runner = wworld["acme_key"], wworld["runner"]
    inp = post_input(days=0.1)                                     # ~2.4 h ahead, on a quarter hour

    def run(rn, job):
        assert rn.commit(job["id"])["commit"] is True
        assert rn.done(job["id"], schedule_output(job["input"])).status_code == 200

    runner.serve(run)
    r = write_call(key, site=EX, input=inp, run_as=runner.email, timeout_s=20)       # the default key
    runner.join()
    assert r.status_code == 200 and r.json()["data"]["replayed"] is False, r.text
    first = r.json()["data"]
    at = datetime.fromisoformat(inp["scheduled_at"].replace("Z", "+00:00"))
    before = job_count()
    for moved in (at - timedelta(minutes=50), at + timedelta(hours=1)):
        monkeypatch.setattr(site_calls, "now", lambda m=moved: m)
        r = write_call(key, site=EX, input=inp, run_as=runner.email, timeout_s=0)
        assert r.status_code == 200, r.text
        d = r.json()["data"]
        assert d["replayed"] is True and d["job_id"] == first["job_id"] and d["output"] == first["output"]
        assert d["idempotency_key"] == first["idempotency_key"]
    monkeypatch.setattr(site_calls, "now", lambda: at - timedelta(minutes=50))
    r = write_call(key, site=EX, key="a-new-key", input=inp, run_as=runner.email, timeout_s=0)
    assert r.status_code == 422 and "60 minutes" in err(r)["message"]                # a new write: the window
    r = write_call(key, site=EX, input={**inp, "scheduled_at": inp["scheduled_at"][:-1]}, run_as=runner.email)
    assert r.status_code == 422 and "offset" in err(r)["message"]                    # still shape-checked
    assert job_count() == before


def test_a_same_key_call_refused_by_the_interval_answers_the_other_record(wworld, monkeypatch):  # noqa: F811
    """On LinkedIn (20 s interval) the same-key loser of a concurrent pair reaches pacing after the winner reserved:
    it answers the winner's record (replayed) instead of a 429, and a different input still gets the 429."""
    from scraper0.services import pacing
    key, runner = wworld["acme_key"], wworld["runner"]
    inp = post_input()
    real = pacing.reserve
    gate, entered = threading.Event(), threading.Event()

    def slow_reserve(*a, **k):                    # the winner reserves, then the loser passes its replay check
        out = real(*a, **k)
        if not entered.is_set():
            entered.set()
            assert gate.wait(10)
        return out

    monkeypatch.setattr(pacing, "reserve", slow_reserve)
    out: dict = {}
    t = threading.Thread(target=lambda: out.setdefault("win", write_call(key, key="same", input=inp,
                                                                       run_as=runner.email, timeout_s=0)))
    t.start()
    assert entered.wait(10)
    loser: dict = {}
    t2 = threading.Thread(target=lambda: loser.setdefault("r", write_call(key, key="same", input=inp,
                                                                         run_as=runner.email, timeout_s=0)))
    t2.start()
    time.sleep(0.15)                              # the loser is refused by the interval and looks for the record
    gate.set()
    t.join(30)
    t2.join(30)
    win, lose = out["win"], loser["r"]
    assert win.status_code == 202 and win.json()["data"]["replayed"] is False, win.text
    assert lose.status_code == 202, lose.text
    assert lose.json()["data"]["replayed"] is True and lose.json()["data"]["job_id"] == win.json()["data"]["job_id"]
    assert job_count() == 1 and len(records()) == 1
    r = write_call(key, key="other", input=post_input("another post"), run_as=runner.email, timeout_s=0)
    assert r.status_code == 429 and err(r)["limit"] == "interval"


def test_run_as_and_pacing_refusals_queue_nothing(wworld):  # noqa: F811
    key, runner = wworld["acme_key"], wworld["runner"]
    r = write_call(key, input=post_input(), run_as="nobody@acme.org", timeout_s=0)
    assert r.status_code == 404 and err(r)["code"] == "runner_not_found"
    r = write_call(key, input=post_input())                                   # an API key must name the person
    assert r.status_code == 422 and "run_as" in err(r)["message"]
    assert write_call(key, input=post_input(), run_as=runner.email, timeout_s=0).status_code == 202
    before = job_count()
    r = write_call(key, input=post_input("a second post"), run_as=runner.email, timeout_s=0)
    assert r.status_code == 429 and err(r)["limit"] == "interval" and r.headers["Retry-After"]
    unpace()
    offline()
    r = write_call(key, input=post_input("a third post"), run_as=runner.email, timeout_s=0)
    assert r.status_code == 503 and err(r)["code"] == "runner_offline"
    assert job_count() == before and len(records()) == 1


def test_a_dashboard_call_runs_as_the_signed_in_person(wworld):  # noqa: F811
    acme = wworld["acme"]
    r = write_call(acme, input=post_input(), timeout_s=0)
    assert r.status_code == 202, r.text
    assert job_of(r.json()["data"]["job_id"]).input["run_as"] == "a@acme.org"


def test_202_at_timeout_0_then_the_job_and_a_replay(wworld):  # noqa: F811
    key, runner = wworld["acme_key"], wworld["runner"]
    inp = post_input()
    r = write_call(key, key="k-202", input=inp, run_as=runner.email, timeout_s=0)
    assert r.status_code == 202, r.text
    d = r.json()["data"]
    assert set(d) == {"status", "idempotency_key", "job_id", "replayed"} and d["status"] == "running"
    assert record("k-202").status == "running"
    assert key.get(f"/v1/jobs/{d['job_id']}").json()["data"]["status"] == "queued"
    r = write_call(key, key="k-202", input=inp, run_as=runner.email, timeout_s=0)
    assert r.status_code == 202 and r.json()["data"]["replayed"] is True and job_count() == 1
    job = runner.claim()
    assert runner.commit(job["id"])["commit"] is True
    r = write_call(key, key="k-202", input=inp, run_as=runner.email, timeout_s=0)
    assert r.status_code == 202 and r.json()["data"]["replayed"] is True          # still running
    assert runner.done(job["id"], schedule_output(job["input"])).status_code == 200
    assert key.get(f"/v1/jobs/{d['job_id']}").json()["data"]["status"] == "succeeded"
    r = write_call(key, key="k-202", input=inp, run_as=runner.email, timeout_s=0)
    assert r.status_code == 200 and r.json()["data"]["replayed"] is True
    assert r.json()["data"]["output"]["post_id"] == "urn:li:share:7001" and job_count() == 1


def test_force_runs_again_with_the_same_record(wworld):  # noqa: F811
    key, runner = wworld["acme_key"], wworld["runner"]
    inp = post_input()
    first = write_call(key, site=EX, key="k-force", input=inp, run_as=runner.email, timeout_s=0).json()["data"]
    job = runner.claim()
    runner.commit(job["id"])
    runner.done(job["id"], schedule_output(job["input"]))
    r = write_call(key, site=EX, key="k-force", input=inp, run_as=runner.email, timeout_s=0, force=True)
    assert r.status_code == 202 and r.json()["data"]["replayed"] is False
    second = r.json()["data"]["job_id"]
    assert second != first["job_id"] and job_count() == 2
    [rec] = records()
    assert (rec.status, rec.job_id, rec.submit_started, rec.output) == ("running", second, False, None)


def test_two_concurrent_calls_with_one_key_make_one_job(wworld):  # noqa: F811
    key, runner = wworld["acme_key"], wworld["runner"]
    inp = post_input()
    out: list = []
    start = threading.Barrier(2)

    def call():
        start.wait(5)
        out.append(write_call(key, site=EX, key="same", input=inp, run_as=runner.email, timeout_s=0))

    threads = [threading.Thread(target=call) for _ in range(2)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(30)
    assert [r.status_code for r in out] == [202, 202], [r.text for r in out]
    assert sorted(r.json()["data"]["replayed"] for r in out) == [False, True]
    assert len({r.json()["data"]["job_id"] for r in out}) == 1 and job_count() == 1 and len(records()) == 1
    assert loads_today(EX) == 2                                               # the loser's reservation refunded


def test_a_level_2_claim_fails_the_write_as_runner_outdated(wworld):  # noqa: F811
    key, acme = wworld["acme_key"], wworld["acme"]
    runners_resp = acme.get("/v1/runners").json()["data"]
    assert len(runners_resp) == 1
    old = wworld["runner"]
    old_level = Level2Runner.__new__(Level2Runner)
    old_level.__dict__.update(old.__dict__)                                   # the same machine, an older agent
    inp = post_input()
    r = write_call(key, key="k-old", input=inp, run_as=old.email, timeout_s=0)
    assert r.status_code == 202 and loads_today() == 2
    assert old_level.claim() is None                                          # never handed out
    rec = record("k-old")
    assert rec.status == "failed" and loads_today() == 0                      # refunded
    j = job_of(r.json()["data"]["job_id"])
    assert (j.status, j.error_code) == ("failed", "runner_outdated")
    assert j.result["write"] == {"status": "failed", "submit_started": False, "committed": False,
                                 "verified": False}
    unpace()
    # the same key may run again (the record is failed); a level-3 claim takes it
    r = write_call(key, key="k-old", input=inp, run_as=old.email, timeout_s=0)
    assert r.status_code == 202 and r.json()["data"]["replayed"] is False
    assert old.claim()["id"] == r.json()["data"]["job_id"]


def test_a_never_claimed_write_answers_503_and_its_record_is_failed(wworld):  # noqa: F811
    key, runner = wworld["acme_key"], wworld["runner"]
    r = write_call(key, key="k-off", input=post_input(), run_as=runner.email, timeout_s=0)
    job_id = r.json()["data"]["job_id"]
    offline()
    with session_scope() as s:
        s.execute(update(Job).where(Job.id == job_id).values(claim_deadline_at=now() - timedelta(seconds=1)))
    r = write_call(key, key="k-off", input=post_input(), run_as=runner.email, timeout_s=0)
    # the replay enforced the deadline: the record is failed, so the key ran again and met the offline runner
    assert r.status_code == 503 and err(r)["code"] == "runner_offline", r.text
    rec = record("k-off")
    assert rec.status == "failed" and loads_today() == 0


# ------------------------------------------------------------------ the contract

def test_the_contract_of_schedule_post(wworld):  # noqa: F811
    key = wworld["acme_key"]
    c = key.get(f"/v2/sites/{LI}/actions/schedule_post/contract").json()["data"]
    assert (c["kind"], c["run_on"]) == ("write", "local")
    assert c["endpoint"].endswith("/v2/sites/linkedin-com/actions/schedule_post/write")
    curl = c["curl"]
    assert "-H 'Idempotency-Key: <your-unique-key>'" in curl and "/v1/jobs/<job_id>" in curl
    body = json.loads(curl.split("-d '", 1)[1].split("'\n", 1)[0])
    assert body["run_as"] == "<member email>" and body["timeout_s"] == 0 and body["force"] is False
    assert set(body["input"]) >= {"page", "text", "scheduled_at"}
    # the example is a valid call: it is queued (202) once run_as names a person with a runner
    body["run_as"] = wworld["runner"].email
    r = write_call(key, key="contract-1", **body)
    assert r.status_code == 202, r.text
    job_id = r.json()["data"]["job_id"]
    assert key.get(f"/v1/jobs/{job_id}").json()["data"]["status"] == "queued"
    versions = key.get(f"/v2/sites/{LI}/actions/schedule_post/versions").json()["data"]
    assert versions[0]["write_summary"] is not None                          # the lock dialog's summary (P5.13)
    reads = key.get(f"/v2/sites/{LI}/actions/list_scheduled_posts/versions").json()["data"]
    assert "write_summary" not in reads[0]
