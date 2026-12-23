"""The shipped LinkedIn plans in a real browser (spec/local-runner.md P2.10, roadmap Phase 2 slice L): headless
Chromium, the runner's `LocalBrowser` on a temporary profile, against the synthetic LinkedIn-like site of
tests/fake_linkedin.py on 127.0.0.1. Never LinkedIn, never the person's real profile.

Covers: signing in by the plan's descriptor (and the session surviving a restart), the three plans reading exactly
the fixture's values (with LinkedIn's legacy classes and with the fallback markup), the failures a person meets
(an unknown handle, an expired session, a security check, a redirect off the site, a plan leaving the site), that
no token of the fixture reaches what the runner sends, and the whole journey through the app.

Phase 3 (P3.5, P3.13): the plans carry pace and the LinkedIn safety rules, so the runner here paces at
`pace_scale` 0.01 (honoured only because the fixture is one of its `allow_hosts`), a security check page is
`site_checkpoint` (it used to be `runner_needs_login`), and a wrapped "Current:" line is read on one line."""
import copy
import json
import time

import pytest
from fake_linkedin import COMPANY, PEOPLE, PROFILE, FakeLinkedIn
from runner_fake import BASE_URL, TOKEN, FakeRunnerServer, plan_job
from test_local_runner_e2e import ADMIN, H, Agent, onboard, pairing_code, runner_view, stored, wait_status

from scraper0 import site_plans
from scraper0.agent import loop, store
from scraper0.agent import cli as agent_cli
from scraper0.agent.browser import LocalBrowser, RenderError
from scraper0.agent.client import AgentClient
from scraper0.agent.plans import to_plan_wire
from scraper0.core import action_plans as ap
from scraper0.core.redact import Redactor
from scraper0.services import runners

pytestmark = pytest.mark.browser

SITE = "linkedin-com"
PLANS = ("read_profile", "read_company", "search_people")
NOT_PROFILE = "LinkedIn shows no profile at that address"
NOT_COMPANY = "LinkedIn shows no company at that address"


def load(name: str) -> dict:
    return site_plans.load(SITE, name)


def expected_profile(base: str) -> dict:
    keys = ("name", "headline", "location", "followers", "connections", "about", "current_title", "current_company")
    return {"profile_url": f"{base}/in/williamhgates/", "handle": "williamhgates", **{k: PROFILE[k] for k in keys}}


def expected_company(base: str) -> dict:
    keys = ("name", "tagline", "overview", "website", "industry", "company_size", "headquarters", "founded",
            "specialties", "followers")
    return {"company_url": f"{base}/company/microsoft/", "slug": "microsoft", **{k: COMPANY[k] for k in keys}}


PACE_SCALE = 0.01


def expected_people(base: str) -> list[dict]:
    """`current` collapsed onto one line (P3.13): the fixture wraps Asha's as "Senior PM at" / "Flipkart"."""
    return [{"name": p["name"], "profile_url": f"{base}/in/{p['handle']}", "headline": p["headline"],
             "location": p["location"], "current": " ".join(p["current"]) if p.get("current") else None}
            for p in PEOPLE]


def leaks(li: FakeLinkedIn, blob) -> list[str]:
    text = blob if isinstance(blob, str) else json.dumps(blob, default=str)
    return [v for v in li.token_values() if v in text]


# ------------------------------------------------------------------ fixtures

@pytest.fixture(autouse=True)
def never_the_real_home(tmp_path, monkeypatch):
    monkeypatch.setenv(store.HOME_ENV, str(tmp_path / "agent-home-env"))
    monkeypatch.delenv(agent_cli.SERVER_ENV, raising=False)


@pytest.fixture
def li():
    site = FakeLinkedIn(autologin=True).start()
    yield site
    site.stop()


@pytest.fixture
def opened(li):
    """LocalBrowsers made by a test, closed whatever happens: they reach the fixture and its "other host" (its
    `allow_hosts`) and nothing else (`allow` denies every other address, so no public address is reachable)."""
    made: list[LocalBrowser] = []

    def make(profile):
        b = LocalBrowser(profile, browser="chromium", headless=True, allow_hosts=(li.host, li.other_host),
                         allow=lambda _url: False, pace_scale=PACE_SCALE)
        made.append(b)
        return b
    yield make
    for b in made:
        b.close()


@pytest.fixture
def signed_in(li, opened, tmp_path):
    browser = opened(tmp_path / "profile")
    assert browser.sign_in(ap.sign_in_descriptor(load("read_profile"), li.base_url), timeout_s=30, poll_s=0.2)
    return browser


def run(browser: LocalBrowser, li: FakeLinkedIn, name: str, raw: str, plan: dict | None = None):
    plan = plan or load(name)
    field = next(iter(plan["inputs"]))
    data, _ = ap.check_inputs(plan, {field: raw}, None)
    return browser.run_plan(plan, data, li.base_url, timeout_s=60)


# ------------------------------------------------------------------ sign-in

def test_sign_in_with_autologin_and_the_session_persists_in_the_profile(li, opened, tmp_path):
    descriptor = ap.sign_in_descriptor(load("read_profile"), li.base_url)
    waited: list[int] = []
    browser = opened(tmp_path / "profile")
    assert browser.sign_in(descriptor, timeout_s=30, poll_s=0.2, on_wait=lambda: waited.append(1)) is True
    assert waited == [1] and li.logins == 1                      # it had to sign in, once
    assert "/login" in li.hits and "POST /checkpoint/lg/login-submit" in li.hits
    browser.close()

    again = opened(tmp_path / "profile")                         # a restart on the same profile
    waited.clear()
    assert again.sign_in(descriptor, timeout_s=30, poll_s=0.2, on_wait=lambda: waited.append(1)) is True
    assert waited == [] and li.logins == 1                       # already signed in: the cookie persisted
    out = run(again, li, "read_profile", "williamhgates")
    assert out.output["name"] == "Bill Gates" and out.session == "ok"


def test_sign_in_times_out_when_nobody_signs_in(li, opened, tmp_path):
    li.autologin = False
    browser = opened(tmp_path / "profile")
    descriptor = ap.sign_in_descriptor(load("read_profile"), li.base_url)
    t0 = time.monotonic()
    assert browser.sign_in(descriptor, timeout_s=1.5, poll_s=0.2) is False
    assert time.monotonic() - t0 < 40 and li.logins == 0


# ------------------------------------------------------------------ the three plans

def test_the_three_plans_read_the_fixture(li, signed_in):
    base = li.base_url
    profile = run(signed_in, li, "read_profile", "https://www.linkedin.com/in/williamhgates/?trk=x")
    assert profile.output == expected_profile(base)
    assert profile.session == "ok" and profile.final_url == f"{base}/in/williamhgates/"
    assert profile.calls == [] and profile.stats["ai_calls"] == 0

    company = run(signed_in, li, "read_company", "https://www.linkedin.com/company/microsoft/")
    assert company.output == expected_company(base)
    assert company.final_url == f"{base}/company/microsoft/about/"

    search = run(signed_in, li, "search_people", "product manager bangalore")
    assert search.output == {"keywords": "product manager bangalore", "results": expected_people(base)}
    assert all("?" not in r["profile_url"] and "miniProfileUrn" not in r["profile_url"]
               for r in search.output["results"])
    assert li.searches[-1] == "product manager bangalore"
    assert li.logins == 1                                         # every read used the profile's one session


def test_search_keywords_are_encoded_and_other_keywords_find_nobody(li, signed_in):
    out = run(signed_in, li, "search_people", "a&b")
    assert out.output == {"keywords": "a&b", "results": []}
    assert li.searches[-1] == "a&b"                               # the site got "a&b", not "a" and a "b" param
    out = run(signed_in, li, "search_people", "a&b #c")
    assert out.output == {"keywords": "a&b #c", "results": []} and li.searches[-1] == "a&b #c"


def test_the_fallback_selectors_read_newer_markup(li, signed_in):
    """Without LinkedIn's legacy classes (only landmarks, roles and hrefs left), the later alternatives read the
    same values."""
    li.layout = "fallback"
    profile = run(signed_in, li, "read_profile", "williamhgates")
    assert profile.output == expected_profile(li.base_url)
    assert profile.stats["outcomes"]["experience"] == "ok"
    search = run(signed_in, li, "search_people", "Product Manager")
    assert search.output["results"] == expected_people(li.base_url)


@pytest.mark.parametrize("nav_delay_ms", [0, 600])
def test_todays_markup_is_read_by_the_phase_2_plans(li, signed_in, nav_delay_ms):
    """Audit L4: today's LinkedIn markup. The only sign-in anchor is `[data-testid="primary-nav"]` (no #global-nav,
    no global-nav classes, no <header>), rendered after the document (600 ms: the session check sees the page
    first); the profile has no h1 (its name is the `[componentkey$='Topcard']` h2); people rows are
    `[role='list'] > div:has(figure)`. Each plan reads exactly the fixture's values."""
    li.layout, li.nav_delay_ms = "today", nav_delay_ms
    base = li.base_url
    before = len(li.hits)
    profile = run(signed_in, li, "read_profile", "in/williamhgates")
    assert profile.output == expected_profile(base) and profile.session == "ok"
    assert profile.stats["outcomes"]["about"] == "ok" and profile.stats["outcomes"]["experience"] == "ok"
    company = run(signed_in, li, "read_company", "company/microsoft")
    assert company.output == expected_company(base) and company.session == "ok"
    search = run(signed_in, li, "search_people", "product manager bangalore")
    assert search.output == {"keywords": "product manager bangalore", "results": expected_people(base)}
    assert search.session == "ok"
    pages = [h for h in li.hits[before:] if not h.startswith(("/voyager/", "POST /__control/", "/favicon"))]
    assert pages == ["/in/williamhgates/", "/company/microsoft/about/",
                     "/search/results/people/?keywords=product%20manager%20bangalore&origin=GLOBAL_SEARCH_HEADER"]


def test_todays_markup_has_none_of_the_older_anchors(li, signed_in):
    """The variant really is today's markup: its pages have no #global-nav, global-nav class, <header> or h1, and
    no legacy profile or search classes, so the plans above passed on the newer anchors alone."""
    import urllib.request
    li.layout = "today"

    def page(path: str) -> str:
        req = urllib.request.Request(li.base_url + path, headers={"Cookie": f"li_at={li.li_at}"})
        with urllib.request.urlopen(req, timeout=10) as r:     # the fixture on 127.0.0.1, signed in
            return r.read().decode()
    profile, people = page("/in/williamhgates/"), page("/search/results/people/?keywords=product%20manager")
    for html in (profile, people):
        assert 'data-testid="primary-nav"' in html
        for older in ("global-nav", "<header", "<h1", "reusable-search", "entity-result", "text-heading-xlarge",
                      "artdeco", "pv-top-card"):
            assert older not in html, older
    assert "componentkey=\"com.linkedin.sdui.profile.card.ref.Topcard\"" in profile
    assert people.count("<figure") == 3 and 'role="list"' in people and "<li" not in people


@pytest.mark.parametrize("layout", ["classic", "fallback", "today"])
@pytest.mark.parametrize("experience", ["single", "grouped"])
def test_current_role_reads_single_and_grouped_experience(li, signed_in, layout, experience):
    """LinkedIn shows one role on its own (title in bold, company under it) but several roles at one company as a
    group (company in bold, roles in a nested list). Both read the same current title and company, with LinkedIn's
    legacy classes and without them; in the single layout an earlier grouped company further down does not count."""
    li.layout, li.experience = layout, experience
    before = len(li.hits)
    out = run(signed_in, li, "read_profile", "williamhgates")
    assert (out.output["current_title"], out.output["current_company"]) == ("Co-chair", "Gates Foundation")
    assert out.output == expected_profile(li.base_url)
    outcomes = out.stats["outcomes"]
    assert outcomes["experience"] == "ok"
    assert (outcomes["experience_group"] == "ok") is (experience == "grouped")
    assert [h for h in li.hits[before:] if h.startswith("/in/")] == ["/in/williamhgates/"]   # one goto


# ------------------------------------------------------------------ failures

def test_an_unknown_handle_is_plan_failed_with_the_plans_message(li, signed_in):
    t0 = time.monotonic()
    with pytest.raises(RenderError) as e:
        run(signed_in, li, "read_profile", "nobody-here-123")
    assert e.value.code == "plan_failed" and e.value.step == "found"
    assert NOT_PROFILE in e.value.message
    assert time.monotonic() - t0 < 10                            # the not-found text stops the wait at once
    with pytest.raises(RenderError) as e:
        run(signed_in, li, "read_company", "no-such-company")
    assert e.value.code == "plan_failed" and e.value.step == "found" and NOT_COMPANY in e.value.message


@pytest.mark.parametrize("name,raw", [("read_profile", "williamhgates"), ("read_company", "microsoft"),
                                      ("search_people", "product manager")])
def test_an_expired_session_is_runner_needs_login(li, signed_in, name, raw):
    li.expire_sessions()
    t0 = time.monotonic()
    with pytest.raises(RenderError) as e:
        run(signed_in, li, name, raw)
    # Phase 3: the safety check right after the goto sees the authwall URL (before the session step would)
    assert e.value.code == "runner_needs_login" and e.value.step in ("open", "session")
    assert "/authwall" in e.value.evidence["url"]
    assert time.monotonic() - t0 < 10                            # the authwall URL answers the check at once


@pytest.mark.parametrize("name,raw", [("read_profile", "williamhgates"), ("read_company", "microsoft"),
                                      ("search_people", "product manager")])
def test_a_security_check_is_site_checkpoint(li, signed_in, name, raw):
    """P3.5 / A62: the checkpoint URL rule stops the run right after the goto, nav or not (A55's limit is gone)."""
    li.challenge = True
    before = len([h for h in li.hits if not h.startswith("POST /__control/")])
    with pytest.raises(RenderError) as e:
        run(signed_in, li, name, raw)
    assert e.value.code == "site_checkpoint"
    assert "/checkpoint/challenge/" in e.value.evidence["url"]
    assert "security check" in e.value.message
    assert e.value.usage and e.value.usage["page_loads"] == 1
    opened = [h for h in li.hits[before:] if not h.startswith(("POST /__control/", "/voyager/", "/favicon"))]
    assert len([h for h in opened if not h.startswith("/checkpoint/")]) == 1   # one goto, nothing more opened


def test_a_redirect_off_the_site_is_off_site_redirect(li, signed_in):
    with pytest.raises(RenderError) as e:
        run(signed_in, li, "read_profile", "redirect-away")
    assert e.value.code == "off_site_redirect" and e.value.step == "open"
    assert e.value.evidence["final_url"].startswith(li.other_url)


def test_a_plan_whose_goto_leaves_the_site_is_url_blocked(li, signed_in):
    plan = copy.deepcopy(load("read_profile"))
    plan["steps"][0]["url"] = li.other_url + "/in/{input.profile}/"
    before = list(li.hits)
    with pytest.raises(RenderError) as e:
        run(signed_in, li, "read_profile", "williamhgates", plan=plan)
    assert e.value.code == "url_blocked" and e.value.step == "open"
    assert e.value.evidence == {"url": f"{li.other_url}/in/williamhgates/"}
    assert li.hits == before                                      # nothing was opened


# ------------------------------------------------------------------ what leaves the machine

def test_no_token_of_the_fixture_reaches_what_the_runner_sends(li, signed_in):
    """The real agent loop (`run_once`) against a fake scraper0: the three reads, an unknown handle, a security
    check whose URL carries the CSRF value, and an expired session. No token value of the fixture is in any
    PlanWire, failure report or progress note; the CSRF value really was on the pages and in the voyager call."""
    server = FakeRunnerServer().paired()
    client = AgentClient(BASE_URL, TOKEN, http=server.http())
    base = li.base_url
    jobs = [plan_job("p1", plan=load("read_profile"), base_url=base, input={"profile": "williamhgates"}),
            plan_job("p2", plan=load("read_company"), base_url=base, input={"company": "microsoft"}),
            plan_job("p3", plan=load("search_people"), base_url=base, input={"keywords": "product manager"}),
            plan_job("p4", plan=load("read_profile"), base_url=base, input={"profile": "nobody-here"})]
    for job in jobs:
        server.add_job(job)
        assert loop.run_once(client, signed_in, heartbeat_s=0.2) == job["id"]
    assert [server.jobs[j]["status"] for j in ("p1", "p2", "p3", "p4")] == ["succeeded"] * 3 + ["failed"]
    wire = server.jobs["p1"]["result"]
    assert set(wire) == {"output", "session", "final_url", "calls", "stats"}
    assert wire["output"] == expected_profile(base) and wire["session"] == "ok" and wire["calls"] == []
    assert wire["stats"]["ai_calls"] == 0
    assert server.jobs["p2"]["result"]["output"] == expected_company(base)
    assert server.jobs["p3"]["result"]["output"]["results"] == expected_people(base)
    assert server.jobs["p4"]["error"]["code"] == "plan_failed" and NOT_PROFILE in server.jobs["p4"]["error"]["message"]

    li.challenge = True
    server.add_job(plan_job("p5", plan=load("read_profile"), base_url=base, input={"profile": "williamhgates"}))
    loop.run_once(client, signed_in, heartbeat_s=0.2)
    err = server.jobs["p5"]["error"]
    assert err["code"] == "site_checkpoint"
    assert "/checkpoint/challenge/" in err["evidence"]["url"]
    li.challenge = False
    li.expire_sessions()
    server.add_job(plan_job("p6", plan=load("search_people"), base_url=base, input={"keywords": "product manager"}))
    loop.run_once(client, signed_in, heartbeat_s=0.2)
    assert server.jobs["p6"]["error"]["code"] == "runner_needs_login"

    # the tokens were really there to leak: on the pages, in the voyager call, in the challenge URL
    assert li.jsessionid and any(v["csrf_header"] == li.jsessionid for v in li.voyager)
    assert any("csrfToken=" in h and "/checkpoint/" in h for h in li.hits)
    assert leaks(li, server.calls) == []
    assert leaks(li, b"".join(server.raw).decode("utf-8", "replace")) == []
    for job in server.jobs.values():
        assert "html" not in (job["result"] or {}) and "<main" not in json.dumps(job)


def test_to_plan_wire_strips_a_token_the_page_put_in_the_output(li, signed_in):
    """A plan that (wrongly) reads the CSRF meta tag and the hidden blob: the job's redactor, built from the profile's
    cookies, removes both before anything is sent."""
    plan = copy.deepcopy(load("read_profile"))
    plan["steps"].append({"id": "leak", "type": "extract", "target": {"css": "html"}, "state": "attached",
                          "fields": {"csrf": {"css": "meta[name='csrf-token']", "attr": "content"},
                                     "blob": {"css": "code", "from": "html"}}})
    plan["output"].update({"csrf": {"from": "vars.leak.csrf"}, "blob": {"from": "vars.leak.blob"}})
    out = run(signed_in, li, "read_profile", "williamhgates", plan=plan)
    assert out.output["csrf"] == li.jsessionid                    # the raw run did read it …
    wire = to_plan_wire(out, Redactor(signed_in.cookie_secrets(li.base_url)))
    assert leaks(li, wire) == []                                  # … and none of it is in the wire
    assert wire["output"]["name"] == "Bill Gates"


# ------------------------------------------------------------------ the whole journey through the app

@pytest.fixture
def app(monkeypatch):
    from scraper0.api import routes_public
    from scraper0.api.app import create_app
    from scraper0.bootstrap import seed
    monkeypatch.setattr(runners, "CLAIM_RECHECK_S", 0.02)
    routes_public._rl.clear()
    seed()
    return create_app(run_startup=False)


def test_journey_through_the_app(app, li, opened, tmp_path, monkeypatch):
    """The three shipped plans created on a fixture-based site and locked, read through /v2 by the real agent loop
    and LocalBrowser; then the session expires → 503 runner_needs_login and `logged_out`. No AI, no token stored."""
    from zer0_fake import sign_in as zer0_sign_in

    from scraper0.core import llm
    admin = zer0_sign_in(app, ADMIN, "admin")
    acme, key = onboard(app, admin, "acme")
    made = acme.post("/v2/sites", json={"base_url": li.base_url}, headers=H)
    assert made.status_code in (200, 201), made.text
    site_id = made.json()["data"]["site_id"]
    assert site_id == f"127-0-0-1-{li.base_url.rsplit(':', 1)[1]}"
    for name, entity in zip(PLANS, ("profile", "company", "person")):
        r = acme.post(f"/v2/sites/{site_id}/actions",
                      json={"name": name, "entity": entity, "plan": load(name), "run_on": "local"}, headers=H)
        assert r.status_code == 201, r.text
        assert r.json()["data"]["run_on"] == "local"
        r = acme.post(f"/v2/sites/{site_id}/actions/{name}/versions/1/lock", headers=H)
        assert r.status_code == 200, r.text

    browser = opened(tmp_path / "agent-home" / "chrome-profile")
    assert browser.sign_in(ap.sign_in_descriptor(load("read_profile"), li.base_url), timeout_s=30, poll_s=0.2)
    agent = Agent(app, pairing_code(acme), browser)
    ai_calls: list = []

    def no_ai(*a, **kw):
        ai_calls.append(a)
        raise AssertionError("an LLM call was made on the local run path")
    monkeypatch.setattr(llm, "complete", no_ai)
    agent.start(heartbeat_s=0.5)
    try:
        wait_status(acme, agent.id, "online", within_s=10)
        def read(action, field, value):
            return key.post(f"/v2/sites/{site_id}/actions/{action}/read",
                            json={"input": {field: value}, "run_as": agent.email, "timeout_s": 60})

        job_ids = []
        r = read("read_profile", "profile", "https://www.linkedin.com/in/williamhgates/")
        assert r.status_code == 200, r.text
        d = r.json()["data"]
        assert (d["action"], d["version"], d["run_as"]) == ("read_profile", 1, agent.email)
        assert d["output"] == expected_profile(li.base_url) and "calls" not in d
        job_ids.append(d["job_id"])
        r = read("read_company", "company", "microsoft")
        assert r.status_code == 200, r.text
        assert r.json()["data"]["output"] == expected_company(li.base_url)
        job_ids.append(r.json()["data"]["job_id"])
        r = read("search_people", "keywords", "product manager")
        assert r.status_code == 200, r.text
        assert r.json()["data"]["output"] == {"keywords": "product manager", "results": expected_people(li.base_url)}
        job_ids.append(r.json()["data"]["job_id"])

        for job_id in job_ids:
            pub = key.get(f"/v1/jobs/{job_id}").json()["data"]
            assert (pub["status"], pub["error_code"]) == ("succeeded", None)
            assert not (pub["result"].get("ai") or {}).get("calls")
            assert pub["result"]["plan_run"]["stats"]["ai_calls"] == 0
            assert pub["result"]["plan_run"]["session"] == "ok"
        view = runner_view(acme, agent.id)
        assert view["sessions"][site_id]["state"] == "ok"

        li.expire_sessions()
        r = read("read_profile", "profile", "williamhgates")
        assert r.status_code == 503, r.text
        assert r.json()["error"]["code"] == "runner_needs_login"
        assert runner_view(acme, agent.id)["sessions"][site_id]["state"] == "logged_out"
    finally:
        agent.stop()
    assert ai_calls == []
    from sqlalchemy import select

    from scraper0.db.models import Job
    from scraper0.db.session import session_scope
    with session_scope() as s:
        all_jobs = [j.id for j in s.scalars(select(Job))]
    assert len(all_jobs) >= 4
    for job_id in all_jobs:
        assert leaks(li, stored(job_id)) == [], job_id
