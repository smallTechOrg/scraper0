"""Local plans end to end (spec/local-runner.md Phase 2, roadmap Phase 2 slice E): the real FastAPI app, the real agent
(`AgentClient` over the runner protocol to that app, `loop.run_forever` on a thread) and a fake browser whose
`run_plan` returns canned runs carrying a planted token that `cookie_secrets` also returns, as a signed-in profile's
cookie would be.

The journey: sign in through the fake Zer0, lock the seeded LinkedIn `read_profile` draft, pair a member's runner,
read through `/v2` with `run_as` → 200 with the token stripped on the machine, no `ai` block and `stats.ai_calls` 0;
a second read at once → 429 `runner_rate_limited` with `Retry-After`; the pacing clock moved past the interval →
200; a signed-out run → 503 `runner_needs_login` and `logged_out` in `/v1/runners`; `report_session("ok")` → `ok`;
removing the member → the runner is revoked and the agent stops. Offline: no browser, no network."""
import json
import threading
from datetime import timedelta

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import func, select
from test_local_runner_e2e import (  # noqa: F401 - fixtures
    ADMIN,
    SERVER,
    Agent,
    H,
    app,
    err,
    member,
    never_the_real_home,
    no_ai,
    onboard,
    pairing_code,
    runner_view,
    settings,
    stored,
    wait_status,
)
from zer0_fake import sign_in

from scraper0.agent.browser import RenderError
from scraper0.agent.client import AgentAuthError, AgentClient
from scraper0.agent.plans import PlanRun
from scraper0.core.redact import GENERIC, MARK
from scraper0.db.models import Job, Runner
from scraper0.db.models import now as db_now
from scraper0.db.session import session_scope
from scraper0.services import pacing

BASE = "https://www.linkedin.com"
SITE = "linkedin-com"
ACTION = "read_profile"
BOB = "b@acme.org"
PROFILE_URL = f"{BASE}/in/williamhgates/"
# what the person's profile holds: a session value with no recognisable shape, so only rule 4 of P2.1 (the exact
# values `cookie_secrets` returns) can strip it. It is planted in the output, the final URL and a failure report.
TOKEN = "PLANTEDsessionValue7f3c9e2d1b"
NAME = "Bill Gates"
HEADLINE = "Chair, Gates Foundation and Founder, Breakthrough Energy"


class PlanBrowser:
    """What `loop.run_once` needs of a browser for plan jobs. `run_plan` answers with a canned run of the profile
    page; `signed_out` makes the next runs report the session check failing, as `LocalBrowser.run_plan` does."""
    def __init__(self):
        self.calls: list[dict] = []
        self.signed_out = False
        self.lock = threading.Lock()

    def cookie_secrets(self, url):
        return [TOKEN]

    def render(self, url, timeout_s=75, block_resources=True):          # never used by a plan job
        raise AssertionError("a plan job must not render")

    def run_plan(self, plan, input, base_url, timeout_s=90, progress=None, budget=None):
        with self.lock:
            self.calls.append({"plan": plan, "input": dict(input), "base_url": base_url, "timeout_s": timeout_s,
                               "budget": budget})
        usage = {"page_loads": 1, "scrolls": 0, "expands": 0, "menus": 0}     # one goto, as LocalBrowser counts it
        if progress is not None:
            progress(f"opened {base_url}/in/{input['profile']}/?trk={TOKEN}", {"step": "open"})
        if self.signed_out:
            raise RenderError("runner_needs_login", f"the session check failed (li_at={TOKEN})",
                              {"url": f"{base_url}/authwall?sessionRedirect=x&trk={TOKEN}", "title": "Sign Up"},
                              step="session", usage=dict(usage))
        return PlanRun(
            output={"profile_url": f"{base_url}/in/{input['profile']}/", "handle": input["profile"], "name": NAME,
                    "headline": HEADLINE, "about": f"Co-chair of the foundation. debug: {TOKEN}"},
            session="ok", final_url=f"{base_url}/in/{input['profile']}/?trk={TOKEN}", calls=[],
            stats={"outcomes": {}, "alternatives": {}, "targets": {}, "retries": 0, "failed_step": None, "ms": 40},
            usage=dict(usage))


class Clock:
    """The pacing clock (services.pacing.now), moved forward by the test; everything else keeps the real time."""
    def __init__(self, monkeypatch):
        self.offset = timedelta()
        monkeypatch.setattr(pacing, "now", lambda: db_now() + self.offset)

    def advance(self, seconds: float) -> None:
        self.offset += timedelta(seconds=seconds)


@pytest.fixture
def journey(app, no_ai, monkeypatch):  # noqa: F811
    """acme (admin a@acme.org, an API key) with member b@acme.org; LinkedIn's read_profile draft locked by the admin;
    Bob's runner paired and its agent loop running with a PlanBrowser. The agent is stopped whatever happens."""
    admin = sign_in(app, ADMIN, "admin")
    acme, key = onboard(app, admin, "acme")
    bob = member(app, acme, BOB)
    d = acme.get(f"/v2/sites/{SITE}").json()["data"]
    assert (d["run_on"], d["has_sign_in"], d["pacing"]["min_interval_s"]) == ("local", True, 20)
    assert {a["name"]: (a["run_on"], a["status"]) for a in d["actions"]}[ACTION] == ("local", "draft")
    r = acme.post(f"/v2/sites/{SITE}/actions/{ACTION}/versions/1/lock", headers=H)
    assert r.status_code == 200, r.text
    browser = PlanBrowser()
    agent = Agent(app, pairing_code(bob, "Bob's laptop"), browser, name="Bob's laptop")
    assert agent.email == BOB
    agent.start()
    try:
        yield {"app": app, "acme": acme, "key": key, "bob": bob, "agent": agent, "browser": browser,
               "clock": Clock(monkeypatch)}
    finally:
        agent._stop.set()
        if agent._thread is not None:
            agent._thread.join(15)


def read(key, **input):
    return key.post(f"/v2/sites/{SITE}/actions/{ACTION}/read",
                    json={"input": input, "run_as": BOB, "timeout_s": 20})


def job(job_id: str) -> Job:
    with session_scope() as s:
        j = s.get(Job, job_id)
        s.expunge(j)
        return j


def job_count() -> int:
    with session_scope() as s:
        return s.scalar(select(func.count()).select_from(Job))


def test_a_local_plan_read_is_redacted_paced_and_reports_a_signed_out_profile(journey, capsys):
    key, acme, agent, browser, clock = (journey[k] for k in ("key", "acme", "agent", "browser", "clock"))
    assert GENERIC.text(TOKEN) == TOKEN               # no shape gives it away: only the exact value strips it
    wait_status(acme, agent.id, "online")

    # 1. the read: answered by Bob's runner through the normal job, the token stripped on the machine, no AI
    r = read(key, profile=PROFILE_URL)
    assert r.status_code == 200, r.text
    d = r.json()["data"]
    assert set(d) == {"site_id", "action", "version", "output", "job_id", "run_as", "usage"}   # no "ai", no "calls"
    assert d["usage"] == {"page_loads": 1, "scrolls": 0, "expands": 0, "menus": 0}        # P3.7: 200 adds usage
    assert (d["site_id"], d["action"], d["version"], d["run_as"]) == (SITE, ACTION, 1, BOB)
    out = d["output"]
    assert (out["name"], out["headline"], out["handle"]) == (NAME, HEADLINE, "williamhgates")
    assert out["profile_url"] == PROFILE_URL
    assert out["about"] == f"Co-chair of the foundation. debug: {MARK}"
    [call] = browser.calls
    assert (call["input"], call["base_url"]) == ({"profile": "williamhgates"}, BASE)     # normalised on the server
    assert call["plan"]["mode"] == "lookup" and call["timeout_s"] == 90
    assert call["budget"] == 1                                       # P3.8: the job's page budget reaches run_plan
    first = job(d["job_id"])
    assert (first.status, first.error_code, first.runner_id) == ("succeeded", None, agent.id)
    assert "ai" not in first.result and first.result["data"] == out
    run = first.result["plan_run"]
    assert (run["session"], run["calls"], run["stats"]["ai_calls"]) == ("ok", [], 0)
    assert run["final_url"] == f"{PROFILE_URL}?trk={MARK}"
    assert TOKEN not in stored(d["job_id"]) and TOKEN not in r.text
    assert runner_view(acme, agent.id)["sessions"][SITE]["state"] == "ok"   # a session "ok" result is recorded

    # 2. a second read at once: paced (20 s per person on LinkedIn), refused before anything is queued
    jobs = job_count()
    r = read(key, profile="williamhgates")
    assert r.status_code == 429, r.text
    e = err(r)
    assert (e["code"], e["limit"]) == ("runner_rate_limited", "interval")
    assert 1 <= e["retry_after_s"] <= 20 and r.headers["Retry-After"] == str(e["retry_after_s"])
    assert "linkedin-com allows one read every 20 s per person" in e["message"]
    assert job_count() == jobs and len(browser.calls) == 1

    # 3. past the interval: served again
    clock.advance(21)
    r = read(key, profile="williamhgates")
    assert r.status_code == 200, r.text
    assert r.json()["data"]["output"]["name"] == NAME and len(browser.calls) == 2

    # 4. the profile is signed out: 503 runner_needs_login with the hint, and the runner shows logged_out
    browser.signed_out = True
    clock.advance(21)
    r = read(key, profile="williamhgates")
    assert r.status_code == 503, r.text
    e = err(r)
    assert e["code"] == "runner_needs_login" and "uv run scraper0 agent login linkedin-com" in e["message"]
    failed = job(e["job_id"])
    assert (failed.status, failed.error_code) == ("failed", "runner_needs_login")
    assert failed.result["error"]["step"] == "session" and failed.result.get("data") is None
    assert e["usage"]["page_loads"] == 1 and failed.result["usage"]["page_loads"] == 1      # P3.6: the goto counted
    assert e["safety"]["kind"] == "logout" and e["safety"]["cooldown_until"]               # P3.5: 5 min pause
    assert TOKEN not in stored(e["job_id"]) and TOKEN not in r.text
    view = runner_view(acme, agent.id)
    assert view["sessions"][SITE]["state"] == "logged_out" and view["sessions"][SITE]["checked_at"]
    assert agent.alive() and agent.error is None                     # a failed job does not stop the agent

    # 5. `agent login` reports the sign-in: the runner shows ok again
    reported = agent.client.report_session(SITE, "ok")
    assert reported["sessions"][SITE]["state"] == "ok"
    view = runner_view(acme, agent.id)
    assert view["sessions"][SITE]["state"] == "ok"
    assert view["pacing"][SITE]["cooldown"] is None                  # agent login clears the logout pause
    assert view["pacing"][SITE]["page_loads_today"] == 3             # three reads ran, the refused one counted none

    # nothing the agent printed carries the token, and the stored jobs never held it
    printed = capsys.readouterr().err
    assert "agent_claimed" in printed and "agent_job_done" in printed and TOKEN not in printed
    with session_scope() as s:
        everything = json.dumps([[j.input, j.result, j.progress, j.error] for j in s.scalars(select(Job))],
                                default=str)
    assert TOKEN not in everything and job_count() == 3

    # 6. removing Bob from the workspace revokes his runner: its token stops working and the agent ends
    with session_scope() as s:
        bob_id = s.get(Runner, agent.id).user_id
    assert acme.delete(f"/v1/members/{bob_id}", headers=H).status_code == 204
    with session_scope() as s:
        assert s.get(Runner, agent.id).revoked_at is not None
    agent.join(10)
    assert isinstance(agent.error, AgentAuthError) and agent.error.code == "runner_revoked"
    stale = AgentClient(SERVER, agent.token, http=TestClient(journey["app"]))
    with pytest.raises(AgentAuthError) as revoked:
        stale.me()
    assert revoked.value.code == "runner_revoked"
    clock.advance(21)
    r = read(key, profile="williamhgates")
    assert r.status_code == 404 and err(r)["code"] == "runner_not_found", r.text


def test_refused_input_and_an_unknown_person_queue_nothing_and_use_no_pacing_slot(journey):
    """The server's checks run before pacing and before anything is queued (P2.2): input the plan's `normalize`
    refuses, a missing input and a person with no runner are refused with no job, and the next valid read is served
    at once (no pacing slot was spent on them)."""
    key, acme, agent, browser = (journey[k] for k in ("key", "acme", "agent", "browser"))
    wait_status(acme, agent.id, "online")
    for bad in ({"profile": "https://evil.example.org/in/williamhgates/"}, {"profile": "   "}, {},
                {"profile": "a/../../b"}):
        r = read(key, **bad)
        assert r.status_code == 422 and err(r)["code"] == "invalid_input", (bad, r.text)
        assert "job_id" not in err(r)
    r = key.post(f"/v2/sites/{SITE}/actions/{ACTION}/read",
                 json={"input": {"profile": "williamhgates"}, "run_as": "nobody@acme.org", "timeout_s": 20})
    assert r.status_code == 404 and err(r)["code"] == "runner_not_found", r.text
    assert job_count() == 0 and browser.calls == []

    r = read(key, profile="williamhgates")
    assert r.status_code == 200 and r.json()["data"]["output"]["name"] == NAME, r.text
    assert job_count() == 1 and len(browser.calls) == 1
