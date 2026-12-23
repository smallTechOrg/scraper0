"""LinkedIn company-page writes for content0 end to end (spec/local-runner.md Phase 5, P5.5 to P5.9; roadmap Phase 5
slice E): the real FastAPI app, the real agent (`AgentClient` over the runner protocol to that app, `loop.run_forever`
on a thread) and a fake browser whose `run_plan` runs the commit handshake through the `on_commit` it is given and
returns canned `schedule_post` runs. A signed-in profile's session value (what `cookie_secrets` returns) is planted
in the run's output, in its progress notes, in its failure messages and in every capture (page text, DOM excerpt,
URL, title), so only the agent's exact-value pass can strip it.

Driven as content0 would: an API key with `run_as`, an `Idempotency-Key`, `timeout_s` 0 or a short wait. The
journey: lock the seeded `schedule_post`; a dry run → the version's `preview.dry_run.ok`, no write record, no commit;
a write with a key → 200, `write.committed` true, the record `succeeded`; the same key → `replayed: true` and no job;
a failure before the handshake (`not_page_admin`) → 422 with its capture, the record `failed`, then the same key runs
again; a failure after the handshake (`verify_failed`) → 409 `outcome_unknown`, the replay 409 with no job; the
evidence of a failed write (`GET …/evidence`, `…/screenshot`); the 11th write of the day → 429 `limit: "writes"`;
`GET /v1/jobs/{id}`, `…/events` and `…/evidence` of every job hold none of the planted value. Offline: no browser,
no network, no AI."""
import base64
import json
import threading
import time
from datetime import datetime, timedelta, timezone

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import func, select
from test_local_runner_e2e import (  # noqa: F401 - fixtures
    ADMIN,
    H,
    Agent,
    app,
    err,
    job_events,
    member,
    never_the_real_home,
    no_ai,
    onboard,
    pairing_code,
    settings,
    stored,
    wait_status,
)
from zer0_fake import sign_in

from scraper0.agent.browser import RenderError
from scraper0.agent.plans import PlanRun
from scraper0.core.redact import GENERIC
from scraper0.db.models import Job, JobEvent, WriteRecord
from scraper0.db.models import now as db_now
from scraper0.db.session import session_scope
from scraper0.services import pacing

BASE = "https://www.linkedin.com"
SITE = "linkedin-com"
ACTION = "schedule_post"
BOB = "b@acme.org"
PAGE = {"page_id": "90001", "slug": "smalltech-test", "name": "SmallTech Test"}
# the profile's session value: no recognisable shape, so only the exact values `cookie_secrets` returns strip it
TOKEN = "PLANTEDliAtWrite7c3e9a1f05bd"
USAGE_OK = {"page_loads": 2, "scrolls": 0, "expands": 1, "menus": 0}
USAGE_EARLY = {"page_loads": 1, "scrolls": 0, "expands": 0, "menus": 0}
# a tiny JPEG as far as the server's check goes (the magic bytes, then a body and the end marker)
JPEG = b"\xff\xd8\xff\xe0\x00\x10JFIF\x00\x01\x01\x00\x00\x01\x00\x01\x00\x00" + bytes(64) + b"\xff\xd9"
WIRE_STATS = {"outcomes": {}, "alternatives": {}, "targets": {}, "retries": 0, "failed_step": None, "ms": 60}


def when(days: float = 10, minutes: int = 0) -> str:
    """A time `days` ahead (plus `minutes`), on a quarter hour, as canonical UTC."""
    t = datetime.now(timezone.utc) + timedelta(days=days, minutes=minutes)
    t = t.replace(minute=(t.minute // 15) * 15, second=0, microsecond=0)
    return t.strftime("%Y-%m-%dT%H:%M:00Z")


def capture(step: str, code: str, message: str) -> dict:
    """What `agent.evidence.capture` returns on this machine, with the session value planted in every text part."""
    return {"step": step, "code": code, "message": f"{message} (li_at {TOKEN})",
            "url": f"{BASE}/company/90002/?trk={TOKEN}", "title": f"OtherCorp {TOKEN} | LinkedIn",
            "page_text": f"OtherCorp\nFollow\nsession {TOKEN}\nAbout us",
            "dom_excerpt": f'<main><input type="hidden" name="csrfToken" value="{TOKEN}"><div data-testid="org-name">'
                           f'OtherCorp</div><p>{TOKEN}</p></main>',
            "dom_truncated": False,
            "screenshot": {"mime": "image/jpeg", "data_b64": base64.b64encode(JPEG).decode(), "width": 1280,
                           "height": 800}}


class WriteBrowser:
    """What `loop.run_once` needs of a browser for local write jobs. Each `run_plan` takes the next canned answer
    from `script` ("ok" when it is empty; a dry run always stops at the commit step):
    - "ok": the handshake (`write["on_commit"]()`), then the "click", then a verified schedule_post output;
    - "not_admin": the page check fails before anything is clicked (`not_page_admin`, no handshake);
    - "verify_failed": the handshake, the "click", then the verify step does not find the post.
    `clicks` counts the commit clicks: one only after `on_commit` returned (the server answered `commit: true`)."""
    def __init__(self):
        self.calls: list[dict] = []
        self.script: list[str] = []
        self.clicks = 0
        self.lock = threading.Lock()

    def cookie_secrets(self, url):
        return [TOKEN]

    def render(self, url, timeout_s=75, block_resources=True):          # never used by a plan job
        raise AssertionError("a plan job must not render")

    def run_plan(self, plan, input, base_url, timeout_s=90, progress=None, budget=None, should_stop=None,
                 write=None):
        assert isinstance(write, dict) and callable(write.get("on_commit")), "a write job must get the handshake"
        with self.lock:
            what = "dry" if write["dry_run"] else (self.script.pop(0) if self.script else "ok")
            self.calls.append({"plan": plan, "input": dict(input), "base_url": base_url, "timeout_s": timeout_s,
                               "budget": budget, "dry_run": write["dry_run"], "what": what})
        if progress is not None:
            progress(f"opened {BASE}/company/{input['page']}/admin/?trk={TOKEN}", {"step": "open_admin",
                                                                                  "page_loads": 1})
        if what == "not_admin":
            raise RenderError(
                "not_page_admin", "this LinkedIn account does not administer that page with the right to create "
                                  f"posts, or LinkedIn has no such page ({TOKEN})",
                {"url": f"{BASE}/company/othercorp/?trk={TOKEN}", "title": "OtherCorp"}, step="admin_check",
                partial={"page": None}, usage=dict(USAGE_EARLY),
                capture=capture("admin_check", "not_page_admin", "the page check failed"))
        if what == "dry":
            out = {"dry_run": True, "stopped_at": "commit", "would_commit": "click button \"Schedule\" in the dialog",
                   "shown": {"identity": PAGE["name"], "text": f"{input['text']} {TOKEN}",
                             "scheduled": "Scheduled for Mon, Jan 4, 2027 at 10:00 AM"},
                   "discarded": True, "output_so_far": {"page": dict(PAGE)}}
            return PlanRun(output=out, session="ok", final_url=f"{BASE}/company/90001/admin/dashboard/?trk={TOKEN}",
                           calls=[], stats=dict(WIRE_STATS), usage=dict(USAGE_EARLY),
                           capture=capture("commit", "dry_run", "stopped before the commit step"))
        if progress is not None:
            progress("submitting", {"step": "commit"})
        write["on_commit"]()                     # raises LocalStop when the server does not confirm: no click
        with self.lock:
            self.clicks += 1
        if what == "verify_failed":
            raise RenderError("verify_failed", f"the post was submitted but is not in the scheduled list ({TOKEN})",
                              {"url": f"{BASE}/company/90001/admin/page-posts/scheduled/", "title": "LinkedIn"},
                              step="verify", usage=dict(USAGE_OK), committed=True,
                              capture=capture("mine", "verify_failed", "the post is not in the list"))
        out = {"page": dict(PAGE), "post_id": f"urn:li:share:70{len(self.calls):02d}",
               "scheduled_at": input["scheduled_at"].replace("Z", "+00:00"), "edit_url": None,
               "text_excerpt": f"{input['text'][:80]} li_at {TOKEN}", "verified": True, "page_loads": 2}
        return PlanRun(output=out, session="ok",
                       final_url=f"{BASE}/company/90001/admin/page-posts/scheduled/?trk={TOKEN}", calls=[],
                       stats=dict(WIRE_STATS), usage=dict(USAGE_OK))


class Clock:
    """The pacing clock (services.pacing.now), moved forward by the test past LinkedIn's 20 s interval."""
    def __init__(self, monkeypatch):
        self.offset = timedelta()
        monkeypatch.setattr(pacing, "now", lambda: db_now() + self.offset)

    def advance(self, seconds: float = 21) -> None:
        self.offset += timedelta(seconds=seconds)


@pytest.fixture
def journey(app, no_ai, monkeypatch):  # noqa: F811
    """acme (admin a@acme.org, an API key) with member b@acme.org; LinkedIn's seeded schedule_post draft locked by
    the admin; Bob's runner paired and its agent loop running with a WriteBrowser."""
    clock = Clock(monkeypatch)
    admin = sign_in(app, ADMIN, "admin")
    acme, key = onboard(app, admin, "acme")
    bob = member(app, acme, BOB)
    d = acme.get(f"/v2/sites/{SITE}").json()["data"]
    actions = {a["name"]: (a["run_on"], a["status"]) for a in d["actions"]}
    for name in ("list_admin_pages", "list_scheduled_posts", "schedule_post", "delete_scheduled_post"):
        assert actions[name] == ("local", "draft"), (name, actions)
    r = acme.post(f"/v2/sites/{SITE}/actions/{ACTION}/versions/1/lock", headers=H)
    assert r.status_code == 200, r.text
    browser = WriteBrowser()
    agent = Agent(app, pairing_code(bob, "Bob's laptop"), browser, name="Bob's laptop")
    assert agent.email == BOB
    agent.start()
    try:
        yield {"app": app, "acme": acme, "key": key, "agent": agent, "browser": browser, "clock": clock}
    finally:
        agent._stop.set()
        if agent._thread is not None:
            agent._thread.join(15)


def post_input(n: int = 0, page: str = "smalltech-test") -> dict:
    return {"page": page, "text": f"scraper0 test post {n}, please ignore", "scheduled_at": when(10, 15 * n)}


def write(key: TestClient, inp: dict, idem: str | None = None, timeout_s: int = 20, **more):
    headers = {"Idempotency-Key": idem} if idem is not None else {}
    return key.post(f"/v2/sites/{SITE}/actions/{ACTION}/write",
                    json={"input": inp, "run_as": BOB, "timeout_s": timeout_s, **more}, headers=headers)


def poll(key: TestClient, job_id: str, within_s: float = 15) -> dict:
    deadline = time.monotonic() + within_s
    while True:
        r = key.get(f"/v1/jobs/{job_id}")
        assert r.status_code == 200, r.text
        d = r.json()["data"]
        if d["status"] in ("succeeded", "failed", "cancelled"):
            return d
        assert time.monotonic() < deadline, f"job {job_id} stayed {d['status']}"
        time.sleep(0.05)


def job_count() -> int:
    with session_scope() as s:
        return s.scalar(select(func.count()).select_from(Job))


def record(key: str) -> WriteRecord | None:
    with session_scope() as s:
        return s.scalar(select(WriteRecord).where(WriteRecord.action == ACTION, WriteRecord.idem_key == key))


def record_count() -> int:
    with session_scope() as s:
        return s.scalar(select(func.count()).select_from(WriteRecord))


def latest_preview(key: TestClient) -> dict | None:
    r = key.get(f"/v2/sites/{SITE}/actions/{ACTION}/versions")
    assert r.status_code == 200, r.text
    [v1] = [v for v in r.json()["data"] if v["version"] == 1]
    return (v1.get("preview") or {}).get("dry_run")


def everything_about(key: TestClient, job_id: str) -> str:
    """What a tenant can read of a job (`GET /v1/jobs/{id}`, its events, its evidence) and what is stored of it."""
    parts = [key.get(f"/v1/jobs/{job_id}").text, json.dumps(job_events(key, job_id)), stored(job_id)]
    ev = key.get(f"/v1/jobs/{job_id}/evidence")
    assert ev.status_code in (200, 404), ev.text
    parts.append(ev.text)
    return "\n".join(parts)


def test_schedule_a_post_as_content0_with_dry_run_replays_failures_evidence_and_the_write_cap(journey):
    key, acme, agent, browser, clock = (journey[k] for k in ("key", "acme", "agent", "browser", "clock"))
    assert GENERIC.text(TOKEN) == TOKEN               # no shape gives it away: only the exact value strips it
    wait_status(acme, agent.id, "online")
    jobs: list[str] = []

    # 0. the locked version tells the lock dialog what it does
    r = key.get(f"/v2/sites/{SITE}/actions/{ACTION}/versions")
    [v1] = [v for v in r.json()["data"] if v["version"] == 1]
    assert v1["status"] == "locked" and (v1.get("preview") or {}).get("dry_run") is None
    assert v1["write_summary"]["commit"] and v1["write_summary"]["verify"], v1.get("write_summary")

    # 1. a dry run: stops at the commit step, no handshake, no click, no write record, the preview kept
    r = key.post(f"/v2/sites/{SITE}/actions/{ACTION}/versions/1/dry-run",
                 json={"input": post_input(0), "run_as": BOB, "timeout_s": 20})
    assert r.status_code == 200, r.text
    d = r.json()["data"]
    jobs.append(d["job_id"])
    assert (d["status"], d["version"], d["run_as"]) == ("succeeded", 1, BOB)
    dry = d["dry_run"]
    assert dry["dry_run"] is True and dry["stopped_at"] == "commit" and dry["discarded"] is True
    assert dry["shown"]["identity"] == "SmallTech Test" and TOKEN not in json.dumps(dry)
    assert browser.clicks == 0 and browser.calls[-1]["dry_run"] is True
    assert record_count() == 0
    p = latest_preview(key)
    assert p["ok"] is True and p["job_id"] == d["job_id"] and p["by"] == BOB and p["stopped_at"] == "commit"
    assert p["error"] is None and p["capture"]["has_screenshot"] is True
    assert p["input"]["scheduled_at"] == post_input(0)["scheduled_at"]
    shot = key.get(f"/v1/jobs/{d['job_id']}/evidence/screenshot")
    assert shot.status_code == 200 and shot.headers["content-type"] == "image/jpeg" and shot.content == JPEG

    # 2. the write with a key, asynchronously as content0 submits it: 202, then the job, then 200 by replay
    clock.advance()
    first = post_input(1)
    r = write(key, first, "content0-post-1", timeout_s=0)
    assert r.status_code == 202, r.text
    d = r.json()["data"]
    assert (d["status"], d["idempotency_key"], d["replayed"]) == ("running", "content0-post-1", False)
    job_id = d["job_id"]
    jobs.append(job_id)
    job = poll(key, job_id)
    assert job["status"] == "succeeded", job
    assert job["result"]["write"]["committed"] is True and job["result"]["write"]["status"] == "succeeded"
    assert browser.clicks == 1
    # what the runner was given: the canonical input and the plan's own time limit
    call = browser.calls[-1]
    assert call["base_url"] == BASE and call["timeout_s"] == 600 and call["input"]["scheduled_at"] == first[
        "scheduled_at"]
    rec = record("content0-post-1")
    assert (rec.status, rec.submit_started, rec.job_id) == ("succeeded", True, job_id)
    assert TOKEN not in json.dumps(rec.output) and rec.output["post_id"].startswith("urn:li:share:")

    # 3. the same key → replayed, 200 with the stored output, no job, no runner, no pacing
    jobs_before, calls_before = job_count(), len(browser.calls)
    r = write(key, first, "content0-post-1")
    assert r.status_code == 200, r.text
    d = r.json()["data"]
    assert (d["status"], d["replayed"], d["job_id"]) == ("succeeded", True, job_id)
    assert d["output"]["post_id"] == rec.output["post_id"] and d["output"]["verified"] is True
    assert job_count() == jobs_before and len(browser.calls) == calls_before and browser.clicks == 1

    # 4. a synchronous write: 200 at once with write.committed true
    clock.advance()
    r = write(key, post_input(2), "content0-post-2")
    assert r.status_code == 200, r.text
    d = r.json()["data"]
    jobs.append(d["job_id"])
    assert (d["status"], d["replayed"], d["run_as"]) == ("succeeded", False, BOB)
    assert d["write"]["committed"] is True and d["usage"]["page_loads"] == 2
    assert record("content0-post-2").status == "succeeded" and browser.clicks == 2

    # 5. a failure before the handshake: 422 not_page_admin, nothing clicked, the record failed, its evidence kept
    clock.advance()
    other = post_input(3, page="othercorp")
    browser.script.append("not_admin")
    r = write(key, other, "content0-post-3")
    assert r.status_code == 422, r.text
    e = err(r)
    jobs.append(e["job_id"])
    assert (e["code"], e["reason"]) == ("action_failed", "not_page_admin")
    assert e["capture"]["has_screenshot"] is True and e["capture"]["code"] == "not_page_admin"
    assert TOKEN not in r.text and browser.clicks == 2
    rec = record("content0-post-3")
    assert (rec.status, rec.submit_started) == ("failed", False)
    job = poll(key, e["job_id"])
    assert job["result"]["write"]["committed"] is False and job["error_code"] == "not_page_admin"
    ev = key.get(f"/v1/jobs/{e['job_id']}/evidence")
    assert ev.status_code == 200, ev.text
    evd = ev.json()["data"]
    assert (evd["step"], evd["code"]) == ("admin_check", "not_page_admin")
    assert "OtherCorp" in evd["page_text"] and "OtherCorp" in evd["dom_excerpt"]
    assert evd["screenshot"]["mime"] == "image/jpeg" and evd["screenshot"]["url"] == (
        f"/v1/jobs/{e['job_id']}/evidence/screenshot")
    assert TOKEN not in ev.text
    shot = key.get(evd["screenshot"]["url"])
    assert shot.status_code == 200 and shot.headers["content-type"] == "image/jpeg"
    assert shot.headers["x-content-type-options"] == "nosniff" and "private" in shot.headers["cache-control"]
    assert all(kind != "evidence" for kind, _ in job_events(key, e["job_id"]))      # never streamed

    # ... and the same key may run again (nothing was done): a new job, this time it succeeds
    clock.advance()
    jobs_before = job_count()
    r = write(key, other, "content0-post-3")
    assert r.status_code == 200, r.text
    d = r.json()["data"]
    jobs.append(d["job_id"])
    assert d["replayed"] is False and d["job_id"] != e["job_id"] and job_count() == jobs_before + 1
    assert record("content0-post-3").status == "succeeded" and browser.clicks == 3

    # 6. a failure after the handshake: 409 outcome_unknown (verify_failed), the replay 409 with no job
    clock.advance()
    browser.script.append("verify_failed")
    unknown = post_input(4)
    r = write(key, unknown, "content0-post-4")
    assert r.status_code == 409, r.text
    e = err(r)
    jobs.append(e["job_id"])
    assert (e["code"], e["reason"]) == ("outcome_unknown", "verify_failed")
    assert e["capture"]["has_screenshot"] is True and TOKEN not in r.text and browser.clicks == 4
    rec = record("content0-post-4")
    assert (rec.status, rec.submit_started) == ("outcome_unknown", True)
    job = poll(key, e["job_id"])
    assert job["result"]["write"]["committed"] is True and job["result"]["write"]["status"] == "outcome_unknown"
    jobs_before = job_count()
    clock.advance()
    r = write(key, unknown, "content0-post-4")
    assert r.status_code == 409 and err(r)["code"] == "outcome_unknown" and err(r)["job_id"] == e["job_id"], r.text
    assert job_count() == jobs_before and browser.clicks == 4
    ev = key.get(f"/v1/jobs/{e['job_id']}/evidence")
    assert ev.status_code == 200 and ev.json()["data"]["code"] == "verify_failed" and TOKEN not in ev.text

    # 7. the daily write cap: five writes queued so far (dry runs never count); five more, then the 11th is refused
    with session_scope() as s:
        assert pacing.writes_today(s, _bob_id(s), SITE) == 5
    for n in range(5, 10):
        clock.advance()
        r = write(key, post_input(n), f"content0-post-{n}")
        assert r.status_code == 200, r.text
        jobs.append(r.json()["data"]["job_id"])
    clock.advance()
    r = key.post(f"/v2/sites/{SITE}/actions/{ACTION}/versions/1/dry-run",   # a dry run is still allowed
                 json={"input": post_input(10), "run_as": BOB, "timeout_s": 20})
    assert r.status_code == 200, r.text
    jobs.append(r.json()["data"]["job_id"])
    clock.advance()
    jobs_before = job_count()
    loads = _loads_today()
    r = write(key, post_input(11), "content0-post-11")
    assert r.status_code == 429, r.text
    e = err(r)
    assert (e["code"], e["limit"]) == ("runner_rate_limited", "writes")
    assert "10 writes per person a day" in e["message"]
    assert 0 < e["retry_after_s"] <= 86_400 and r.headers["Retry-After"] == str(e["retry_after_s"])
    assert "job_id" not in e and job_count() == jobs_before and _loads_today() == loads   # the page loads refunded
    assert record("content0-post-11") is None
    # a replay of a stored key is still answered (no new write)
    r = write(key, first, "content0-post-1")
    assert r.status_code == 200 and r.json()["data"]["replayed"] is True, r.text

    # 8. nothing a tenant can read of any job, nor anything stored, holds the planted value
    assert len(jobs) == len(set(jobs)) == 12
    for job_id in jobs:
        assert TOKEN not in everything_about(key, job_id), job_id
    with session_scope() as s:
        rows = json.dumps([[j.input, j.result, j.progress, j.error] for j in s.scalars(select(Job))], default=str)
        events = json.dumps([e.data for e in s.scalars(select(JobEvent))], default=str)
        recs = json.dumps([[w.output, w.error] for w in s.scalars(select(WriteRecord))], default=str)
    assert TOKEN not in rows and TOKEN not in events and TOKEN not in recs
    assert agent.alive() and agent.error is None


def _bob_id(s) -> str:
    from scraper0.db.models import User
    return s.scalar(select(User.id).where(User.email == BOB))


def _loads_today() -> int:
    from scraper0.db.models import RunnerPacing
    with session_scope() as s:
        return s.scalar(select(RunnerPacing.day_page_loads).where(RunnerPacing.user_id == _bob_id(s),
                                                                  RunnerPacing.site_id == SITE))


def test_bad_writes_are_refused_at_once_with_no_job(journey):
    """content0's bugs: a time under 60 minutes, off the quarter hour or without an offset, a missing text, a person
    with no runner → 422 invalid_input / 404 runner_not_found, no job, no record, no page load spent; a dry run by
    an API key without run_as → 422."""
    key, acme, agent, browser = (journey[k] for k in ("key", "acme", "agent", "browser"))
    wait_status(acme, agent.id, "online")
    good = post_input(0)
    for bad in ({**good, "scheduled_at": when(0, 30)}, {**good, "scheduled_at": good["scheduled_at"][:14] + "07:00Z"},
                {**good, "scheduled_at": good["scheduled_at"].rstrip("Z")}, {**good, "scheduled_at": when(91)},
                {k: v for k, v in good.items() if k != "text"}, {**good, "text": "   "},
                {**good, "text": "x" * 3001}, {**good, "link": "javascript:alert(1)"}):
        r = write(key, bad, "bad-1", timeout_s=0)
        assert r.status_code == 422 and err(r)["code"] == "invalid_input", (bad, r.text)
        assert "job_id" not in err(r)
    r = key.post(f"/v2/sites/{SITE}/actions/{ACTION}/write",
                 json={"input": good, "run_as": "nobody@acme.org", "timeout_s": 0})
    assert r.status_code == 404 and err(r)["code"] == "runner_not_found", r.text
    r = key.post(f"/v2/sites/{SITE}/actions/{ACTION}/versions/1/dry-run", json={"input": good})
    assert r.status_code == 422 and err(r)["code"] == "invalid_input", r.text
    assert job_count() == 0 and record_count() == 0 and browser.calls == []

    d = write(key, good, "good-1")                                   # and the next valid write runs at once
    assert d.status_code == 200 and d.json()["data"]["write"]["committed"] is True, d.text
