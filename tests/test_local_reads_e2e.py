"""LinkedIn reads for sales0 end to end (spec/local-runner.md Phase 3, roadmap Phase 3 slice E;
spec/sales0-integration.md): the real FastAPI app, the real agent (`AgentClient` over the runner protocol to that
app, `loop.run_forever` on a thread) and a fake browser whose `run_plan` returns canned `feed_posts` runs. A
signed-in profile's session value (what `cookie_secrets` returns) is planted in a post's text, in its
`raw_card.outer_html`, in a progress note and in a stop's evidence, so only the agent's exact-value pass can strip it.

Driven exactly as sales0's adapter does: an API key, `run_as`, `timeout_s: 0` → 202 → poll `GET /v1/jobs/{id}`;
`GET /v1/runners` before a run; a safety stop → the job's `error_code`, `result.partial.output.posts`,
`result.safety.cooldown_until`; the next submit → 429 `limit: "cooldown"` with `Retry-After`; the clock past the
cool-down → 202 again; the page budget (`daily_page_loads` 2 through `PATCH`) → the third call 429
`limit: "page_loads"`. Offline: no browser, no network."""
import json
import threading
import time
from datetime import timedelta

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
from scraper0.core.redact import GENERIC, MARK
from scraper0.db.models import Job
from scraper0.db.models import now as db_now
from scraper0.db.session import session_scope
from scraper0.services import pacing

BASE = "https://www.linkedin.com"
SITE = "linkedin-com"
ACTION = "search_posts"
BOB = "b@acme.org"
KEYWORDS = "hiring ai trainer"
# the profile's session value: no recognisable shape, so only the exact values `cookie_secrets` returns strip it
TOKEN = "PLANTEDliAtValue4e8b1c9d2a7f"
SEARCH_URL = (f"{BASE}/search/results/content/?keywords=hiring%20ai%20trainer&datePosted=%22past-week%22"
              f"&sortBy=%22date_posted%22&origin=FACETED_SEARCH")
USAGE_OK = {"page_loads": 1, "scrolls": 2, "expands": 3, "menus": 2}
USAGE_STOP = {"page_loads": 1, "scrolls": 1, "expands": 1, "menus": 0}


def post(n: int) -> dict:
    """One Post of P3.2, as the collector returns it; the session value planted in its text and its card HTML."""
    urn = f"urn:li:activity:7{n:018d}"
    return {
        "source_ref": urn, "url": f"{BASE}/feed/update/{urn}/", "link_kind": "post",
        "author_name": f"Author {n}", "author_headline": "Head of Talent", "author_profile_url": f"{BASE}/in/author{n}",
        "posted_relative": "2d", "posted_date": "2026-12-21",
        "text": f"We are hiring AI trainers ({n}). debug li_at {TOKEN}", "search_url": SEARCH_URL, "truncated": False,
        "raw_card": {"inner_text": f"Author {n}\nWe are hiring AI trainers ({n})", "reactions": 12, "comments": 3,
                     "outer_html": f'<div data-view-name="feed-full-update"><span>{TOKEN}</span>'
                                   f'<p>We are hiring AI trainers ({n})</p></div>',
                     "outer_html_len": 90, "strategy": "sdui", "card_index": n,
                     "copied_url": "https://lnkd.in/p/abc123" if n % 2 else None},
    }


def feed(posts: list[dict], stop_reason: str | None) -> dict:
    """The plan's output for a pass: the FeedResult fields plus keywords, date_posted, sort and page_loads."""
    return {"keywords": KEYWORDS, "date_posted": "past-week", "sort": "date_posted", "search_url": SEARCH_URL,
            "posts": posts, "cards_found": len(posts), "no_results": False, "drift_warning": False,
            "strategy": "sdui", "scrolls": 2, "expanded": 3, "parse_errors": 0, "field_misses": {},
            "permalink_attempts": 2, "permalinks_found": 2, "short_links": 1, "stop_reason": stop_reason,
            "page_loads": 1}


class FeedBrowser:
    """What `loop.run_once` needs of a browser for plan jobs. Each `run_plan` takes the next canned answer from
    `script` ("ok" when it is empty): "ok" returns 3 posts; "rate_limited" stops as LinkedIn's 429 would, with the
    post read before it as `partial`."""
    def __init__(self):
        self.calls: list[dict] = []
        self.script: list[str] = []
        self.lock = threading.Lock()

    def cookie_secrets(self, url):
        return [TOKEN]

    def render(self, url, timeout_s=75, block_resources=True):          # never used by a plan job
        raise AssertionError("a plan job must not render")

    def run_plan(self, plan, input, base_url, timeout_s=90, progress=None, budget=None):
        with self.lock:
            self.calls.append({"plan": plan, "input": dict(input), "base_url": base_url, "timeout_s": timeout_s,
                               "budget": budget})
            what = self.script.pop(0) if self.script else "ok"
        if progress is not None:
            progress(f"opened {SEARCH_URL}&trk={TOKEN}", {"step": "open", "page_loads": 1})
            progress("collecting posts", {"step": "posts", "page_loads": 1, "scrolls": 1, "cards": 4, "posts": 1})
        if what == "rate_limited":
            raise RenderError(
                "site_rate_limited",
                "linkedin-com showed a rate limit (HTTP 429) at /voyager/api/search/posts: the runner stopped at "
                "once and opened nothing more. Resolve it in the runner's window.",
                {"url": f"{BASE}/search/results/content/?trk={TOKEN}", "title": "LinkedIn"}, step="posts",
                partial=feed([post(1)], None), usage=dict(USAGE_STOP))
        return PlanRun(output=feed([post(1), post(2), post(3)], "cap"), session="ok",
                       final_url=f"{SEARCH_URL}&trk={TOKEN}", calls=[],
                       stats={"outcomes": {}, "alternatives": {}, "targets": {}, "retries": 0, "failed_step": None,
                              "ms": 50},
                       usage=dict(USAGE_OK), collect=True)


class Clock:
    """The pacing clock (services.pacing.now), moved forward by the test; everything else keeps the real time."""
    def __init__(self, monkeypatch):
        self.offset = timedelta()
        monkeypatch.setattr(pacing, "now", lambda: db_now() + self.offset)

    def advance(self, seconds: float) -> None:
        self.offset += timedelta(seconds=seconds)


@pytest.fixture
def journey(app, no_ai, monkeypatch):  # noqa: F811
    """acme (admin a@acme.org, an API key) with member b@acme.org; LinkedIn's seeded search_posts draft locked by
    the admin; Bob's runner paired and its agent loop running with a FeedBrowser. The agent always stops."""
    clock = Clock(monkeypatch)
    admin = sign_in(app, ADMIN, "admin")
    acme, key = onboard(app, admin, "acme")
    bob = member(app, acme, BOB)
    d = acme.get(f"/v2/sites/{SITE}").json()["data"]
    assert (d["run_on"], d["pacing"]["min_interval_s"], d["pacing"]["daily_page_loads"]) == ("local", 20, 2000)
    assert {a["name"]: (a["run_on"], a["status"]) for a in d["actions"]}[ACTION] == ("local", "draft")
    r = acme.post(f"/v2/sites/{SITE}/actions/{ACTION}/versions/1/lock", headers=H)
    assert r.status_code == 200, r.text
    browser = FeedBrowser()
    agent = Agent(app, pairing_code(bob, "Bob's laptop"), browser, name="Bob's laptop")
    assert agent.email == BOB
    agent.start()
    try:
        yield {"app": app, "acme": acme, "key": key, "agent": agent, "browser": browser, "clock": clock}
    finally:
        agent._stop.set()
        if agent._thread is not None:
            agent._thread.join(15)


def submit(key: TestClient, **input):
    """One pass as sales0 submits it: asynchronously, for Bob."""
    body = {"keywords": KEYWORDS, "date_posted": "past-week", "sort": "date_posted", "max_posts": 3, **input}
    return key.post(f"/v2/sites/{SITE}/actions/{ACTION}/read", json={"input": body, "run_as": BOB, "timeout_s": 0})


def poll(key: TestClient, job_id: str, within_s: float = 15) -> dict:
    """GET /v1/jobs/{id} until it ends (sales0 polls every 5 s; the test every 50 ms)."""
    deadline = time.monotonic() + within_s
    while True:
        r = key.get(f"/v1/jobs/{job_id}")
        assert r.status_code == 200, r.text
        d = r.json()["data"]
        if d["status"] in ("succeeded", "failed", "cancelled"):
            return d
        assert time.monotonic() < deadline, f"job {job_id} stayed {d['status']}"
        time.sleep(0.05)


def bob_runner(key: TestClient) -> dict:
    """GET /v1/runners with the API key (sales0's discovery call) → Bob's runner."""
    r = key.get("/v1/runners")
    assert r.status_code == 200, r.text
    [mine] = [x for x in r.json()["data"] if x["account"]["email"] == BOB]
    return mine


def job_count() -> int:
    with session_scope() as s:
        return s.scalar(select(func.count()).select_from(Job))


def queued(r) -> str:
    assert r.status_code == 202, r.text
    assert set(r.json()["data"]) >= {"job_id"}
    return r.json()["data"]["job_id"]


def test_a_search_pass_as_sales0_calls_it_then_a_safety_stop_and_its_cooldown(journey):
    key, acme, agent, browser, clock = (journey[k] for k in ("key", "acme", "agent", "browser", "clock"))
    assert GENERIC.text(TOKEN) == TOKEN               # no shape gives it away: only the exact value strips it
    wait_status(acme, agent.id, "online")

    # sales0 checks the account first: online, signed-in state unknown yet, nothing used, no cool-down
    mine = bob_runner(key)
    assert mine["status"] == "online" and not mine["busy"]
    assert mine["pacing"].get(SITE, {"page_loads_today": 0, "cooldown": None})["cooldown"] is None

    # 1. the asynchronous submit: 202 at once, then the poll ends succeeded with the posts and usage
    t0 = time.monotonic()
    job_id = queued(submit(key, max_permalinks=2))
    assert time.monotonic() - t0 < 5
    d = poll(key, job_id)
    assert d["status"] == "succeeded", d
    out, usage = d["result"]["data"], d["result"]["usage"]
    assert usage == USAGE_OK and usage["page_loads"] == 1
    assert (out["keywords"], out["stop_reason"], out["page_loads"], out["strategy"]) == (KEYWORDS, "cap", 1, "sdui")
    assert [p["author_name"] for p in out["posts"]] == ["Author 1", "Author 2", "Author 3"]
    first = out["posts"][0]
    assert first["text"] == f"We are hiring AI trainers (1). debug li_at {MARK}"
    assert TOKEN not in first["raw_card"]["outer_html"] and "We are hiring AI trainers (1)" in first[
        "raw_card"]["outer_html"]
    assert first["raw_card"]["copied_url"] == "https://lnkd.in/p/abc123"          # a short link travels as-is
    assert first["url"].startswith(f"{BASE}/feed/update/urn:li:activity:")
    # what the runner was given: the normalised input, the plan's own time limit and the job's page budget
    [call] = browser.calls
    assert call["base_url"] == BASE and call["budget"] == 1 and call["timeout_s"] == 900
    assert (call["input"]["keywords"], call["input"]["max_posts"], call["input"]["max_permalinks"]) == (KEYWORDS, 3, 2)
    # the progress events carry the collector's counters; nothing stored or streamed holds the value
    events = job_events(key, job_id)
    progress = [data for kind, data in events if kind == "progress"]
    assert any(isinstance(p, dict) and (p.get("data") or p).get("posts") == 1 for p in progress), events
    assert TOKEN not in json.dumps(events) and TOKEN not in stored(job_id)
    assert TOKEN not in json.dumps(d)
    assert bob_runner(key)["pacing"][SITE]["page_loads_today"] == 1

    # 2. LinkedIn rate-limits the next pass: the job fails site_rate_limited with the post read before it
    browser.script.append("rate_limited")
    clock.advance(21)
    job_id = queued(submit(key))
    d = poll(key, job_id)
    assert (d["status"], d["error_code"]) == ("failed", "site_rate_limited"), d
    res = d["result"]
    [kept] = res["partial"]["output"]["posts"]
    assert kept["author_name"] == "Author 1" and TOKEN not in json.dumps(kept) and MARK in kept["text"]
    assert res["usage"] == USAGE_STOP
    assert res["safety"]["kind"] == "rate_limited" and res["safety"]["cooldown_until"]
    assert res["error"]["code"] == "site_rate_limited" and res["error"]["step"] == "posts"
    assert "a rate limit (HTTP 429)" in d["error"] and "Resolve it in the runner's window" in d["error"]
    assert TOKEN not in json.dumps(d) and TOKEN not in stored(job_id)
    assert agent.alive() and agent.error is None                     # a safety stop does not stop the agent

    # 3. the account is cooling down: /v1/runners shows it, the next submit is refused at once with no job
    cool = bob_runner(key)["pacing"][SITE]
    assert cool["cooldown"]["kind"] == "rate_limited" and cool["cooldown"]["until"]
    assert cool["page_loads_today"] == 2
    clock.advance(21)                                                # past the interval, not the cool-down
    jobs = job_count()
    r = submit(key)
    assert r.status_code == 429, r.text
    e = err(r)
    assert (e["code"], e["limit"], e["cooldown_kind"]) == ("runner_rate_limited", "cooldown", "rate_limited")
    assert 0 < e["retry_after_s"] <= 900 and r.headers["Retry-After"] == str(e["retry_after_s"])
    assert "job_id" not in e and job_count() == jobs and len(browser.calls) == 2

    # 4. the clock past the cool-down: queued and served again
    clock.advance(e["retry_after_s"] + 1)
    job_id = queued(submit(key))
    d = poll(key, job_id)
    assert d["status"] == "succeeded" and len(d["result"]["data"]["posts"]) == 3, d
    after = bob_runner(key)["pacing"][SITE]
    assert after["cooldown"] is None and after["page_loads_today"] == 3

    # nothing anywhere in the database holds the value
    with session_scope() as s:
        everything = json.dumps([[j.input, j.result, j.progress, j.error] for j in s.scalars(select(Job))],
                                default=str)
    assert TOKEN not in everything and job_count() == 3


def test_the_daily_page_budget_refuses_the_third_call(journey):
    """`daily_page_loads` 2 through PATCH: two passes run (one page load each), the third is refused at once with
    `limit: "page_loads"` and a Retry-After to midnight India time, and nothing is queued for it."""
    key, acme, agent, browser, clock = (journey[k] for k in ("key", "acme", "agent", "browser", "clock"))
    wait_status(acme, agent.id, "online")
    r = acme.patch(f"/v2/sites/{SITE}", json={"pacing": {"daily_page_loads": 2}}, headers=H)
    assert r.status_code == 200, r.text
    assert r.json()["data"]["pacing"]["daily_page_loads"] == 2
    r = key.patch(f"/v2/sites/{SITE}", json={"pacing": {"daily_page_loads": 5000}}, headers=H)
    assert r.status_code in (403, 422), r.text                       # only tighter, and never by an API key

    for _ in range(2):
        d = poll(key, queued(submit(key)))
        assert d["status"] == "succeeded" and d["result"]["usage"]["page_loads"] == 1, d
        clock.advance(21)
    assert bob_runner(key)["pacing"][SITE] == {"page_loads_today": 2, "page_loads_cap": 2, "cooldown": None}

    jobs = job_count()
    r = submit(key)
    assert r.status_code == 429, r.text
    e = err(r)
    assert (e["code"], e["limit"]) == ("runner_rate_limited", "page_loads")
    assert "2 page loads per person a day" in e["message"]
    assert 0 < e["retry_after_s"] <= 86_400 and r.headers["Retry-After"] == str(e["retry_after_s"])
    assert job_count() == jobs and len(browser.calls) == 2

    # the next India-time day: the budget is fresh
    clock.advance(e["retry_after_s"] + 1)
    d = poll(key, queued(submit(key)))
    assert d["status"] == "succeeded", d
    assert bob_runner(key)["pacing"][SITE]["page_loads_today"] == 1


def test_bad_input_and_an_unknown_person_are_refused_at_once_with_no_job(journey):
    """The adapter's bugs and configuration errors (sales0-integration.md): 422 invalid_input for each input out of
    the contract's bounds, 404 runner_not_found for a `run_as` with no runner; no job, no page load spent."""
    key, acme, agent, browser = (journey[k] for k in ("key", "acme", "agent", "browser"))
    wait_status(acme, agent.id, "online")
    for bad in ({"keywords": "x" * 201}, {"keywords": KEYWORDS, "max_posts": 81}, {"keywords": KEYWORDS,
                "max_permalinks": 16}, {"keywords": KEYWORDS, "date_posted": "past-year"}, {"keywords": KEYWORDS,
                "sort": "latest"}, {"keywords": KEYWORDS, "max_scrolls": -1}, {"max_posts": 3}):
        r = key.post(f"/v2/sites/{SITE}/actions/{ACTION}/read", json={"input": bad, "run_as": BOB, "timeout_s": 0})
        assert r.status_code == 422 and err(r)["code"] == "invalid_input", (bad, r.text)
        assert "job_id" not in err(r)
    r = key.post(f"/v2/sites/{SITE}/actions/{ACTION}/read",
                 json={"input": {"keywords": KEYWORDS}, "run_as": "nobody@acme.org", "timeout_s": 0})
    assert r.status_code == 404 and err(r)["code"] == "runner_not_found", r.text
    assert job_count() == 0 and browser.calls == []
    assert bob_runner(key)["pacing"].get(SITE, {"page_loads_today": 0})["page_loads_today"] == 0

    d = poll(key, queued(submit(key)))                               # and the next valid pass runs at once
    assert d["status"] == "succeeded" and len(browser.calls) == 1, d
