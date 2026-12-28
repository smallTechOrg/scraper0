"""The Phase 3 LinkedIn reads in a real browser (spec/local-runner.md P3.1 to P3.5, roadmap Phase 3 slice L):
headless Chromium, the runner's `LocalBrowser` on a temporary profile with `pace_scale` 0.01, `allow` denying
every address and the synthetic tests/fake_linkedin.py as the only `allow_hosts` entry, so no public address is
reachable. Never LinkedIn, never the person's real profile.

Covers: a `search_posts` pass (scrolling, "see more", "Copy link to post" through the clipboard hook, the page's own
clipboard never called, only toggles, menu triggers and "Copy link to post" clicked), every card read and the
end of the list, no results, the three card layouts, `recent_activity` for a person and a company,
`company_page_text` with its lazy section, `search_people.current` on one line, each safety page as its own stop
with the posts read so far, a session cookie that vanished, no token of the fixture in anything the runner sends,
and the journey through the app (an asynchronous `search_posts`, then a captcha and the cool-down it starts)."""
import copy
import json
import time
from urllib.parse import quote

import pytest
from fake_linkedin import ACTIVITY_POSTS, COMPANY, COMPANY_HOME, COMPANY_POSTS, GATES, PROFILE, SEARCH_POSTS, FakeLinkedIn
from runner_fake import BASE_URL, TOKEN, FakeRunnerServer, plan_job
from test_local_runner_e2e import ADMIN, H, Agent, onboard, pairing_code, stored, wait_job, wait_status

from scraper0 import site_plans
from scraper0.agent import loop, store
from scraper0.agent import browser as browser_mod
from scraper0.agent import cli as agent_cli
from scraper0.agent.browser import LocalBrowser, RenderError
from scraper0.agent.client import AgentClient
from scraper0.core import action_plans as ap
from scraper0.core import page_input
from scraper0.core.collectors import feed_posts
from scraper0.services import runners

pytestmark = pytest.mark.browser

SITE = "linkedin-com"
SIX = ("read_profile", "read_company", "search_people", "search_posts", "recent_activity", "company_page_text")
ENTITY = {"read_profile": "profile", "read_company": "company", "search_people": "person", "search_posts": "post",
          "recent_activity": "post", "company_page_text": "company_page"}
PACE_SCALE = 0.01
KEYWORDS = "hiring ai trainer"


def load(name: str) -> dict:
    return site_plans.load(SITE, name)


def norm(text: str | None) -> str:
    return " ".join((text or "").split())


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
    """LocalBrowsers that can reach the fixture and nothing else (no other host, no public address)."""
    made: list[LocalBrowser] = []

    def make(profile):
        b = LocalBrowser(profile, browser="chromium", headless=True, allow_hosts=(li.host,), allow=lambda _url: False,
                         pace_scale=PACE_SCALE)
        made.append(b)
        return b
    yield make
    for b in made:
        b.close()


@pytest.fixture
def signed_in(li, opened, tmp_path):
    browser = opened(tmp_path / "profile")
    calls = li.voyager_calls
    assert browser.sign_in(ap.sign_in_descriptor(load("search_posts"), li.base_url), timeout_s=30, poll_s=0.2)
    # the feed's own call first: a test that arms "a security check after one call" must not count it (seen on Windows)
    end = time.monotonic() + 10
    while li.voyager_calls == calls and time.monotonic() < end:
        time.sleep(0.02)
    assert browser.pace_scale_for(li.base_url) == PACE_SCALE      # honoured: the fixture is an allow_hosts entry
    return browser


def run(browser: LocalBrowser, li: FakeLinkedIn, name: str, timeout_s: float = 240, **raw):
    plan = load(name)
    data, _ = ap.check_inputs(plan, raw, None)
    return browser.run_plan(plan, data, li.base_url, timeout_s=timeout_s)


def fails(browser: LocalBrowser, li: FakeLinkedIn, name: str, **raw) -> RenderError:
    with pytest.raises(RenderError) as e:
        run(browser, li, name, **raw)
    return e.value


def menu_clicks(li: FakeLinkedIn) -> list[dict]:
    return [c for c in li.clicks() if c["kind"] in ("menu_trigger", "menu_item")]


def check_post(post: dict, want: dict, base: str) -> None:
    kind = "company" if want["kind"] == "company" else "in"
    assert post["author_name"] == want["name"]
    assert post["author_profile_url"] == f"{base}/{kind}/{want['handle']}/"     # absolute, no query
    assert post["author_headline"] == want["headline"]
    assert post["posted_relative"] == want["age"]
    assert norm(post["text"]) == norm(want["text"])                         # the full text, after "see more"
    assert "…more" not in post["text"] and post["truncated"] is False
    assert post["search_url"].startswith(base + "/")


# ------------------------------------------------------------------ search_posts

def test_one_search_pass_reads_posts_with_see_more_and_permalinks(li, signed_in):
    """max_posts 8, max_permalinks 4: one wheel gesture loads the second four cards; "see more" opens every
    text; "Copy link to post" gives two same-site post links (even cards) and two short links (odd cards)."""
    base = li.base_url
    t0 = time.monotonic()
    out = run(signed_in, li, "search_posts", keywords=KEYWORDS, max_posts=8, max_permalinks=4)
    o = out.output
    assert time.monotonic() - t0 < 120
    assert li.post_searches == [KEYWORDS]
    assert o["keywords"] == KEYWORDS and o["date_posted"] == "past-week" and o["sort"] == "date_posted"
    assert o["search_url"] == (f"{base}/search/results/content/?keywords=hiring%20ai%20trainer"
                               "&datePosted=%22past-week%22&sortBy=%22date_posted%22&origin=FACETED_SEARCH")
    assert (o["strategy"], o["stop_reason"], o["no_results"], o["drift_warning"]) == ("sdui", "cap", False, False)
    assert o["cards_found"] >= 8 and o["parse_errors"] == 0 and o["field_misses"] == {}
    assert o["scrolls"] >= 1 and o["expanded"] == 8
    assert (o["permalink_attempts"], o["permalinks_found"], o["short_links"]) == (4, 4, 2)
    assert o["page_loads"] == 1 and out.usage["page_loads"] == 1
    assert out.usage["expands"] == 8 and out.usage["menus"] >= 4

    posts = o["posts"]
    assert len(posts) == 8
    for post, want in zip(posts, SEARCH_POSTS[:8]):
        check_post(post, want, base)
        raw = post["raw_card"]
        assert (raw["reactions"], raw["comments"], raw["reposts"]) == (want["reactions"], want["comments"],
                                                                     want["reposts"])
        assert raw["hashtags"] == ["#" + t for t in want["hashtags"]]
        i = want["index"]
        if i in (0, 2):                    # "Copy link to post" copied a same-site post link: the permalink
            assert post["url"] == f"{base}/feed/update/{want['urn']}/" and post["link_kind"] == "post"
            assert post["source_ref"] == want["urn"] and "copied_url" not in raw
        elif i in (1, 3):                  # a short link: kept in raw_card, never followed (A67)
            assert raw["copied_url"] == want["short"]
            assert post["link_kind"] == "profile" and post["url"] == f"{base}/in/{want['handle']}/"
            assert post["source_ref"] == f"ck:{want['key']}"
        else:                              # beyond max_permalinks: no menu opened
            assert post["link_kind"] == "profile" and "copied_url" not in raw
            assert post["source_ref"] == f"ck:{want['key']}"
        assert want["urn"] not in json.dumps(raw) or i in (0, 2)          # the card's HTML never named it

    li.wait_quiet()
    kinds = [c["kind"] for c in li.clicks()]
    assert set(kinds) <= {"see_more", "menu_trigger", "menu_item"}       # nothing else was clicked
    assert kinds.count("see_more") == 8 and kinds.count("menu_trigger") == 4
    items = [c["label"] for c in li.clicks() if c["kind"] == "menu_item"]
    assert items == ["Copy link to post"] * 4                            # never "Save" or "Not interested"
    assert li.clipboard_calls() == []                                    # the page's own clipboard: never called


def test_a_pass_reads_every_card_and_ends_when_the_list_stops_growing(li, signed_in):
    out = run(signed_in, li, "search_posts", keywords="AI Trainer jobs", max_posts=80, max_permalinks=0,
              max_expands=0)
    o = out.output
    assert [p["author_name"] for p in o["posts"]] == [p["name"] for p in SEARCH_POSTS]       # 12, in page order
    assert o["stop_reason"] == "no_growth" and o["cards_found"] == 12
    assert o["expanded"] == 0 and all(p["truncated"] for p in o["posts"])                   # max_expands 0
    assert all(norm(p["text"]) == norm(w["head"]) for p, w in zip(o["posts"], SEARCH_POSTS))
    assert o["permalink_attempts"] == 0 and o["scrolls"] >= 4
    assert out.usage["page_loads"] == 1
    li.wait_quiet()
    assert li.clicks() == [] and li.clipboard_calls() == []             # no toggle, no menu, no clipboard hook


def test_other_keywords_are_no_results(li, signed_in):
    out = run(signed_in, li, "search_posts", keywords="underwater basket weaving")
    o = out.output
    assert (o["posts"], o["no_results"], o["stop_reason"], o["drift_warning"]) == ([], True, "no_results", False)
    assert o["cards_found"] == 0 and o["scrolls"] == 0 and o["page_loads"] == 1


@pytest.mark.parametrize("layout", ["urn", "listitem"])
def test_the_other_card_layouts_read_the_same_posts(li, signed_in, layout):
    """The legacy URN cards (data-urn, update-components classes, a post link) and the variant without any
    data-view-name read the same authors and texts; URN cards need no menu for their permalink."""
    li.feed_layout = layout
    out = run(signed_in, li, "search_posts", keywords=KEYWORDS, max_posts=8, max_permalinks=4)
    o = out.output
    assert o["strategy"] == layout and o["stop_reason"] == "cap" and len(o["posts"]) == 8
    for post, want in zip(o["posts"], SEARCH_POSTS[:8]):
        check_post(post, want, li.base_url)
    li.wait_quiet()
    if layout == "urn":
        assert all(p["source_ref"] == w["urn"] and p["link_kind"] == "post" for p, w in zip(o["posts"], SEARCH_POSTS))
        assert o["permalink_attempts"] == 0 and menu_clicks(li) == []
    else:
        assert (o["permalinks_found"], o["short_links"]) == (4, 2)
        assert [p["link_kind"] for p in o["posts"][:4]] == ["post", "profile", "post", "profile"]
        assert [c["label"] for c in li.clicks() if c["kind"] == "menu_item"] == ["Copy link to post"] * 4
    assert li.clipboard_calls() == []


# ------------------------------------------------------------------ recent_activity, company_page_text

@pytest.mark.parametrize("layout", ["sdui", "urn"])
def test_recent_activity_of_a_person(li, signed_in, layout):
    li.feed_layout = layout
    out = run(signed_in, li, "recent_activity", profile=f"https://www.linkedin.com/in/{GATES}/", max_scrolls=1)
    o = out.output
    assert (o["profile"], o["company"]) == (GATES, None)
    assert o["activity_url"] == o["search_url"] == f"{li.base_url}/in/{GATES}/recent-activity/all/"
    assert len(o["posts"]) == 5                    # his three and the two he reacted to (sales0 filters own_posts)
    for post, want in zip(o["posts"], ACTIVITY_POSTS):
        check_post(post, want, li.base_url)
    assert [p["author_name"] for p in o["posts"]].count("Bill Gates") == 3
    assert o["permalink_attempts"] == 0 and out.usage["page_loads"] == 1
    li.wait_quiet()
    assert menu_clicks(li) == [] and li.clipboard_calls() == []         # max_permalinks 0: no menu, ever


def test_recent_activity_of_a_company(li, signed_in):
    out = run(signed_in, li, "recent_activity", company="microsoft", max_scrolls=0)
    o = out.output
    assert (o["profile"], o["company"]) == (None, "microsoft")
    assert o["activity_url"] == f"{li.base_url}/company/microsoft/posts/"
    assert len(o["posts"]) == 4
    for post, want in zip(o["posts"], COMPANY_POSTS):
        check_post(post, want, li.base_url)
    assert o["page_loads"] == 1
    li.wait_quiet()
    assert menu_clicks(li) == []


def test_recent_activity_of_an_unknown_person_is_site_http_error(li, signed_in):
    e = fails(signed_in, li, "recent_activity", profile="nobody-here-123")
    assert e.code == "site_http_error"                       # the 404 document stops it (http_error: stop)
    assert e.usage["page_loads"] == 1


def test_company_page_text_reads_the_page_and_its_lazy_posts(li, signed_in):
    out = run(signed_in, li, "company_page_text", company="https://www.linkedin.com/company/microsoft/about/")
    o = out.output
    assert o["company"] == "microsoft" and o["company_url"] == f"{li.base_url}/company/microsoft/"
    assert o["url"] == f"{li.base_url}/company/microsoft/" and o["title"] == "Microsoft | LinkedIn"
    assert "Software Development" in o["text"]
    for line in (COMPANY_HOME["lazy_heading"], *COMPANY_HOME["lazy_posts"]):     # rendered after the one scroll
        assert line in o["text"].splitlines()
    assert len(o["text"]) <= 20_000 and "\n\n" not in o["text"]
    assert all(line == " ".join(line.split()) for line in o["text"].splitlines())
    assert "csrf" not in o["text"].lower()
    assert o["page_loads"] == 1 and out.usage["scrolls"] == 1
    li.wait_quiet()
    assert li.clicks() == []                                  # it clicks nothing


def test_company_page_text_of_an_unknown_company_is_plan_failed(li, signed_in):
    e = fails(signed_in, li, "company_page_text", company="no-such-company")
    assert e.code == "plan_failed" and e.step == "found"
    assert "LinkedIn shows no company at that address" in e.message


# ------------------------------------------------------------------ slugs that look like sign-in URLs (audit L3)

LOGIN_LIKE = ["loginradius", "signupgenius", "checkpoint"]


@pytest.mark.parametrize("slug", LOGIN_LIKE)
def test_a_signed_in_company_page_whose_slug_looks_like_a_sign_in_url_is_read(li, signed_in, slug):
    """`/company/loginradius/` contains "/login", `/company/checkpoint/` "/checkpoint/": the session check has no
    url_contains entries any more, so a signed-in page whose nav renders after the document (600 ms) is read, not
    reported as signed out. The P3.5 URL rules look at the first path segment, so they pass it too."""
    li.layout, li.nav_delay_ms = "today", 600
    before = li.logins
    text = run(signed_in, li, "company_page_text", company=f"https://www.linkedin.com/company/{slug}/")
    assert text.session == "ok" and text.output["company"] == slug
    assert text.output["url"] == f"{li.base_url}/company/{slug}/" and COMPANY["name"] in text.output["text"]
    posts = run(signed_in, li, "recent_activity", company=slug, max_scrolls=0)
    assert posts.session == "ok" and posts.output["activity_url"] == f"{li.base_url}/company/{slug}/posts/"
    assert len(posts.output["posts"]) == len(COMPANY_POSTS)
    about = run(signed_in, li, "read_company", company=f"company/{slug}")
    assert about.session == "ok" and about.output["slug"] == slug and about.output["name"] == COMPANY["name"]
    assert li.logins == before                                  # nobody had to sign in again


def test_a_profile_handle_containing_login_is_read(li, signed_in):
    li.layout, li.nav_delay_ms = "today", 600
    out = run(signed_in, li, "read_profile", profile="/in/loginova-maria/")
    assert out.session == "ok" and out.output["handle"] == "loginova-maria" and out.output["name"] == PROFILE["name"]
    act = run(signed_in, li, "recent_activity", profile="loginova-maria", max_scrolls=0)
    assert act.output["activity_url"] == f"{li.base_url}/in/loginova-maria/recent-activity/all/"


def test_the_old_url_contains_check_reported_such_a_page_as_signed_out(li, signed_in):
    """Why the entries went: the same page with `{"url_contains": "/login"}` back in `unless` stops the run as
    runner_needs_login (and a 5-minute pause on a real runner) though the profile is signed in."""
    li.layout, li.nav_delay_ms = "today", 600
    plan = copy.deepcopy(load("company_page_text"))
    sess = next(s for s in plan["steps"] if s["id"] == "session")
    sess["logged_in"]["unless"]["any"].insert(0, {"url_contains": "/login"})
    data, _ = ap.check_inputs(plan, {"company": "loginradius"}, None)
    with pytest.raises(RenderError) as e:
        signed_in.run_plan(plan, data, li.base_url, timeout_s=60)
    assert e.value.code == "runner_needs_login" and e.value.step == "session"


# ------------------------------------------------------------------ non-ASCII, `.` and `~` slugs (audit L2)

@pytest.mark.parametrize("field,slug,path", [
    ("company", "soci\u00e9t\u00e9-exemple", "/company/soci%C3%A9t%C3%A9-exemple/posts/"),
    ("profile", "jos\u00e9-garc\u00eda", "/in/jos%C3%A9-garc%C3%ADa/recent-activity/all/"),
    ("company", "acme.labs~eu", "/company/acme.labs~eu/posts/")])
def test_decoded_and_encoded_slugs_reach_the_same_page_percent_encoded(li, signed_in, field, slug, path):
    """sales0 hands over decoded slugs; links read off LinkedIn's pages carry them percent-encoded. Both forms
    open the same address, which the browser sends with the non-ASCII characters UTF-8 percent-encoded (never
    raw, never double-encoded); `.` and `~` stay as they are."""
    for raw in (slug, quote(slug, safe="~"), f"https://www.linkedin.com/{'in' if field == 'profile' else 'company'}/"
                f"{quote(slug, safe='~')}/"):
        before = len(li.hits)
        out = run(signed_in, li, "recent_activity", max_scrolls=0, **{field: raw})
        o = out.output
        assert out.session == "ok" and o[field] in (slug, quote(slug, safe="~"))
        # activity_url is the goto's URL as the plan rendered it (the slug as given): the same address
        assert quote(o["activity_url"], safe=":/%~") == li.base_url + path
        assert len(o["posts"]) == (len(COMPANY_POSTS) if field == "company" else len(ACTIVITY_POSTS))
        opened = [h for h in li.hits[before:] if not h.startswith(("/voyager/", "POST /__control/", "/favicon"))]
        assert opened == [path] and "%25" not in opened[0]
        assert all(ord(c) < 128 for c in opened[0])


def test_a_non_ascii_company_page_text_and_about_page(li, signed_in):
    slug = "soci\u00e9t\u00e9-exemple"
    out = run(signed_in, li, "company_page_text", company=slug)
    assert out.output["company"] == slug
    assert quote(out.output["url"], safe=":/%~") == f"{li.base_url}/company/soci%C3%A9t%C3%A9-exemple/"
    assert "/company/soci%C3%A9t%C3%A9-exemple/" in li.hits
    about = run(signed_in, li, "read_company", company=f"/company/{slug}/about/")
    assert about.output["slug"] == slug and about.output["name"] == COMPANY["name"]
    assert about.final_url == f"{li.base_url}/company/soci%C3%A9t%C3%A9-exemple/about/"


def test_search_people_reads_current_on_one_line(li, signed_in):
    out = run(signed_in, li, "search_people", keywords="product manager")
    assert out.output["results"][0]["current"] == "Senior PM at Flipkart"


# ------------------------------------------------------------------ safety stops (P3.5)

SEARCH_ALL = {"keywords": KEYWORDS, "max_posts": 80, "max_permalinks": 0}


@pytest.mark.parametrize("control,code,posts", [
    (("rate_limit", 2), "site_rate_limited", 8),     # /me, the first wheel's load, then a 429: the first wheel's posts
    (("rate_limit", 1), "site_rate_limited", 4),     # the first wheel's load is refused: the cards at load
    (("doc_999", None), "site_rate_limited", 0),
    (("captcha", None), "site_captcha", 0),
    (("captcha", 1), "site_captcha", 4),             # the page shows a captcha after the first wheel
    (("checkpoint", None), "site_checkpoint", 0),
    (("checkpoint", 1), "site_checkpoint", 4),       # the first wheel's call is sent to a security check
    (("logout_after", 1), "runner_needs_login", 4),  # the session ends on the first wheel; the page goes to /login
    (("doc_403", None), "site_http_error", 0),
])
def test_each_safety_page_stops_the_run_at_once_with_the_posts_read_so_far(li, signed_in, control, code, posts):
    kind, after = control
    li.safety(kind, after)
    e = fails(signed_in, li, "search_posts", **SEARCH_ALL)
    assert e.code == code, (e.code, e.message)
    assert e.usage["page_loads"] == 1
    got = ((e.partial or {}).get("posts") or [])
    assert len(got) == posts, [p.get("author_name") for p in got]
    assert [p["author_name"] for p in got] == [p["name"] for p in SEARCH_POSTS[:posts]]
    if posts:
        assert e.partial["keywords"] == KEYWORDS and e.partial["page_loads"] == 1
    li.wait_quiet()
    assert li.clicks() == []                                  # nothing more was done on the page
    assert li.clipboard_calls() == []
    assert e.message


def never_confirmed(monkeypatch):
    """Every scroll is really sent, but its confirmation never comes: what Chrome on a Mac does when the page is
    replaced in that very moment."""
    import asyncio

    from playwright._impl.input import Mouse
    send = Mouse.wheel

    async def wheel(self, *a, **kw):
        await send(self, *a, **kw)
        await asyncio.sleep(3600)
    monkeypatch.setattr(Mouse, "wheel", wheel)


def no_input_limit(monkeypatch):
    """As a call that has no limit of its own; the runner's kill comes 1 s after the run's limit."""
    monkeypatch.setattr(page_input, "wheel", lambda page, dy: page.mouse.wheel(0, dy))
    monkeypatch.setattr(browser_mod, "PLAN_GRACE_S", 1)
    monkeypatch.setattr(feed_posts, "DEADLINE_S", 1)        # else so short a run ends before its first scroll


def test_a_security_check_that_swallows_a_scroll_is_still_reported_at_once(li, signed_in, monkeypatch):
    never_confirmed(monkeypatch)
    li.safety("checkpoint", 1)
    t0 = time.monotonic()
    e = fails(signed_in, li, "search_posts", **SEARCH_ALL)
    assert e.code == "site_checkpoint", (e.code, e.message)
    assert [p["author_name"] for p in e.partial["posts"]] == [p["name"] for p in SEARCH_POSTS[:4]]
    assert time.monotonic() - t0 < 30 and signed_in.restarts == 0       # stopped by itself: nothing was killed


def test_a_security_check_that_empties_the_page_is_not_taken_for_a_new_layout(li, signed_in, monkeypatch):
    """The page is on its way to a security check when the cards are counted again: none are found (seen on Windows).
    That is the check, not a page whose layout changed."""
    signals, seen = feed_posts._Run.signals, []

    def leaving(self):
        seen.append(1)
        if len(seen) < 2:
            return signals(self)
        self.page.evaluate("setTimeout(() => location.assign('/checkpoint/challenge/AgG1Hc'), 200)")
        return 0, False
    monkeypatch.setattr(feed_posts._Run, "signals", leaving)
    e = fails(signed_in, li, "search_posts", **SEARCH_ALL)
    assert e.code == "site_checkpoint", (e.code, e.message)


def test_a_run_that_had_to_be_killed_after_a_security_check_reports_the_check(li, signed_in, monkeypatch):
    """The safety net, for a call that has no limit: the browser is killed at the run's own limit, and the person's
    account is paused as for any security check (a `job_timeout` would let the next read go on)."""
    never_confirmed(monkeypatch)
    no_input_limit(monkeypatch)
    li.safety("checkpoint", 1)
    with pytest.raises(RenderError) as got:
        run(signed_in, li, "search_posts", timeout_s=12, **SEARCH_ALL)
    e = got.value
    assert e.code == "site_checkpoint" and signed_in.restarts == 1, (e.code, e.message)
    assert [p["author_name"] for p in e.partial["posts"]] == [p["name"] for p in SEARCH_POSTS[:4]]
    assert e.step and e.usage["page_loads"] == 1
    assert "?" not in e.evidence["url"] and leaks(li, [e.message, e.evidence]) == []


def test_a_run_killed_with_no_safety_page_is_still_a_time_limit(li, signed_in, monkeypatch):
    never_confirmed(monkeypatch)
    no_input_limit(monkeypatch)
    with pytest.raises(RenderError) as got:
        run(signed_in, li, "search_posts", timeout_s=8, **SEARCH_ALL)
    assert got.value.code == "job_timeout" and signed_in.restarts == 1


def test_a_rate_limit_stops_scrolling_before_the_next_gesture(li, signed_in):
    li.safety("rate_limit", 2)
    before = li.voyager_calls
    e = fails(signed_in, li, "search_posts", **SEARCH_ALL)
    assert e.code == "site_rate_limited"
    assert li.voyager_calls - before == 3                     # /me, one good load, the refused one: no more


def test_a_vanished_session_cookie_is_needs_login_then_session_missing(li, signed_in):
    """The cookie deleted by a page's response mid-run → runner_needs_login; the next run opens nothing →
    runner_session_missing with no page load."""
    li.drop_cookie()
    e = fails(signed_in, li, "search_posts", keywords=KEYWORDS, max_posts=4)
    assert e.code == "runner_needs_login" and e.usage["page_loads"] == 1
    hits = len(li.hits)
    e = fails(signed_in, li, "search_posts", keywords=KEYWORDS, max_posts=4)
    assert e.code == "runner_session_missing"
    assert (e.usage or {}).get("page_loads", 0) == 0 and not e.partial
    assert [h for h in li.hits[hits:] if not h.startswith("POST /__control/")] == []     # nothing was opened


def test_a_security_check_on_a_phase_2_read_is_site_checkpoint(li, signed_in):
    li.safety("checkpoint")
    e = fails(signed_in, li, "read_company", company="microsoft")
    assert e.code == "site_checkpoint" and "/checkpoint/challenge/" in e.evidence["url"]


# ------------------------------------------------------------------ what leaves the machine

def test_no_token_of_the_fixture_reaches_what_the_runner_sends(li, signed_in):
    """The real agent loop against a fake scraper0: a pass with permalinks, an activity read, a company page, then a
    rate limit with partial posts and a captcha. No token value of the fixture is in any PlanWire, partial, failure
    report or progress note, though the tokens were on every page and in every voyager call."""
    server = FakeRunnerServer().paired()
    client = AgentClient(BASE_URL, TOKEN, http=server.http())
    base = li.base_url

    def job(job_id, name, inp, timeout_s):
        plan = load(name)
        data, _ = ap.check_inputs(plan, inp, None)
        return plan_job(job_id, plan=plan, base_url=base, input=data, action=name, options={"timeout_s": timeout_s},
                        deadline_s=timeout_s + 45, budget={"page_loads": 1}, plan_level=2)

    jobs = [job("s1", "search_posts", {"keywords": KEYWORDS, "max_posts": 6, "max_permalinks": 2}, 900),
            job("a1", "recent_activity", {"profile": GATES, "max_scrolls": 0}, 600),
            job("c1", "company_page_text", {"company": "microsoft"}, 120)]
    for j in jobs:
        server.add_job(j)
        assert loop.run_once(client, signed_in, heartbeat_s=0.2) == j["id"]
    assert [server.jobs[j]["status"] for j in ("s1", "a1", "c1")] == ["succeeded"] * 3
    s1 = server.jobs["s1"]
    assert len(s1["result"]["output"]["posts"]) == 6 and s1["usage"]["page_loads"] == 1
    assert s1["result"]["output"]["short_links"] == 1 and s1["result"]["output"]["permalinks_found"] == 2
    assert any(p["raw_card"].get("outer_html") for p in s1["result"]["output"]["posts"])   # card HTML did travel
    assert "Software Development" in server.jobs["c1"]["result"]["output"]["text"]

    li.safety("rate_limit", 2)
    server.add_job(job("s2", "search_posts", SEARCH_ALL, 900))
    loop.run_once(client, signed_in, heartbeat_s=0.2)
    s2 = server.jobs["s2"]
    assert s2["error"]["code"] == "site_rate_limited"
    assert len(s2["partial"]["output"]["posts"]) == 8 and s2["usage"]["page_loads"] == 1
    li.reset()
    li.safety("captcha")
    server.add_job(job("s3", "search_posts", SEARCH_ALL, 900))
    loop.run_once(client, signed_in, heartbeat_s=0.2)
    assert server.jobs["s3"]["error"]["code"] == "site_captcha"

    assert li.jsessionid and any(v["csrf_header"] == li.jsessionid for v in li.voyager)
    assert leaks(li, server.calls) == []
    assert leaks(li, b"".join(server.raw).decode("utf-8", "replace")) == []
    for j in server.jobs.values():
        text = json.dumps(j)
        assert "li_at" not in text and "JSESSIONID" not in text and "ajax:" not in text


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
    """The six shipped plans created on a fixture-based site and locked; `search_posts` with `timeout_s: 0` → 202 →
    the job's result through `GET /v1/jobs/{id}`; then a captcha → 503 site_captcha and the next call → 429
    `cooldown` with a Retry-After. The real agent loop and LocalBrowser; no AI; no token stored."""
    from zer0_fake import sign_in as zer0_sign_in

    from scraper0.core import llm
    admin = zer0_sign_in(app, ADMIN, "admin")
    acme, key = onboard(app, admin, "acme")
    made = acme.post("/v2/sites", json={"base_url": li.base_url}, headers=H)
    assert made.status_code in (200, 201), made.text
    site_id = made.json()["data"]["site_id"]
    for name in SIX:
        r = acme.post(f"/v2/sites/{site_id}/actions",
                      json={"name": name, "entity": ENTITY[name], "plan": load(name), "run_on": "local"}, headers=H)
        assert r.status_code == 201, r.text
        r = acme.post(f"/v2/sites/{site_id}/actions/{name}/versions/1/lock", headers=H)
        assert r.status_code == 200, r.text

    browser = opened(tmp_path / "agent-home" / "chrome-profile")
    assert browser.sign_in(ap.sign_in_descriptor(load("search_posts"), li.base_url), timeout_s=30, poll_s=0.2)
    agent = Agent(app, pairing_code(acme), browser)
    ai_calls: list = []

    def no_ai(*a, **kw):
        ai_calls.append(a)
        raise AssertionError("an LLM call was made on the local run path")
    monkeypatch.setattr(llm, "complete", no_ai)
    agent.start(heartbeat_s=0.5)
    try:
        wait_status(acme, agent.id, "online", within_s=10)

        def read(action, inp, timeout_s=0):
            return key.post(f"/v2/sites/{site_id}/actions/{action}/read",
                            json={"input": inp, "run_as": agent.email, "timeout_s": timeout_s})

        r = read("search_posts", {"keywords": KEYWORDS, "max_posts": 6, "max_permalinks": 2})
        assert r.status_code == 202, r.text
        job_id = r.json()["data"]["job_id"]
        pub = wait_job(key, job_id, ("succeeded", "failed"), within_s=180)
        assert pub["status"] == "succeeded", pub
        data = pub["result"]["data"]
        assert [p["author_name"] for p in data["posts"]] == [p["name"] for p in SEARCH_POSTS[:6]]
        assert data["page_loads"] == 1 and pub["result"]["usage"]["page_loads"] == 1
        assert data["permalinks_found"] == 2 and data["short_links"] == 1
        assert not (pub["result"].get("ai") or {}).get("calls")
        job_ids = [job_id]

        li.safety("captcha")
        r = read("company_page_text", {"company": "microsoft"}, timeout_s=60)
        assert r.status_code == 503, r.text
        err = r.json()["error"]
        assert err["code"] == "site_captcha" and err["safety"]["kind"] == "captcha"
        assert err["safety"]["retry_after_s"] and err["usage"]["page_loads"] == 1
        assert r.headers.get("Retry-After")
        job_ids.append(err["job_id"])
        li.reset()

        r = read("recent_activity", {"profile": GATES})
        assert r.status_code == 429, r.text
        err = r.json()["error"]
        assert err["code"] == "runner_rate_limited" and err["limit"] == "cooldown"
        assert err.get("cooldown_kind") == "captcha" and r.headers.get("Retry-After")
    finally:
        agent.stop()
    assert ai_calls == []
    for jid in job_ids:
        assert leaks(li, stored(jid)) == [], jid
