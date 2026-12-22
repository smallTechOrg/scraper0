"""The shipped LinkedIn read plans (spec/local-runner.md P2.10, roadmap Phase 2 slice L), offline: each plan
validates, can run on a local runner and not on the cloud, carries P2.10's sign-in descriptor and contract, and its
inputs normalise and build URLs as P2.10 says. No browser and no network: the browser half is
tests/test_local_plans_browser.py, against the synthetic tests/fake_linkedin.py, never LinkedIn."""
import json
import re

import pytest

from scraper0 import site_plans
from scraper0.core import action_plans as ap
from scraper0.core.plans import PlanError

SITE = "linkedin-com"
BASE = "https://www.linkedin.com"
FIXTURE = "http://127.0.0.1:8765"
PLANS = ("read_profile", "read_company", "search_people")
OUTPUTS = {
    "read_profile": ["profile_url", "handle", "name", "headline", "location", "followers", "connections", "about",
                     "current_title", "current_company"],
    "read_company": ["company_url", "slug", "name", "tagline", "overview", "website", "industry", "company_size",
                     "headquarters", "founded", "specialties", "followers"],
    "search_people": ["keywords", "results"],
}
INPUT = {"read_profile": "profile", "read_company": "company", "search_people": "keywords"}
# today's LinkedIn (generated class names) first, the older global-nav markup after as fallbacks
SIGNED_IN_ANCHORS = ['[data-testid="primary-nav"]', 'header a[href*="/notifications/"]', 'header a[href*="/mynetwork"]',
                     "img.global-nav__me-photo", "button.global-nav__primary-link-me-menu-trigger", "#global-nav",
                     "header.global-nav"]
TOPCARD = "[componentkey$='Topcard']"
SIGNED_OUT_URLS = ["/authwall", "/login", "/uas/login", "/checkpoint/", "/signup"]


def load(name: str) -> dict:
    return site_plans.load(SITE, name)


def step(plan: dict, sid: str) -> dict:
    return next(s for s in plan["steps"] if s["id"] == sid)


def walk(value):
    if isinstance(value, dict):
        yield value
        for v in value.values():
            yield from walk(v)
    elif isinstance(value, list):
        for v in value:
            yield from walk(v)


# ------------------------------------------------------------------ shape, where it runs, the sign-in

@pytest.mark.parametrize("name", PLANS)
def test_plan_validates_runs_locally_and_not_on_the_cloud(name):
    plan = load(name)
    assert ap.validate(plan) is plan
    assert plan["mode"] == "lookup" and "auth" not in plan
    assert ap.local_problem(plan) is None
    assert ap.cloud_problem(plan) == "it can sign in only on a person's machine"
    assert not ap.uses_ai(plan)
    kinds = [(s["type"], s.get("do")) for s in walk(plan["steps"]) if "type" in s]
    assert ("captcha", None) not in kinds and ("browser", "upload") not in kinds
    assert not any(s.get("uses_ai") for s in walk(plan))


@pytest.mark.parametrize("name", PLANS)
def test_every_url_is_built_from_the_site_base_url(name):
    plan = load(name)
    gotos = [s for s in walk(plan["steps"]) if s.get("do") == "goto"]
    assert gotos and all(s["url"].startswith("{site.base_url}/") for s in gotos)
    assert all(s.get("wait_until") == "domcontentloaded" for s in gotos)
    templates = [o["template"] for o in plan["output"].values() if "template" in o]
    assert all(t.startswith("{site.base_url}/") for t in templates)
    assert "linkedin.com" not in json.dumps([s.get("url") for s in gotos] + templates)
    # no fixed sleep longer than 2 s
    assert all(s.get("ms", 0) <= 2000 for s in walk(plan["steps"]) if s.get("do") == "wait")
    assert all(s.get("settle_ms", 0) <= 2000 for s in walk(plan["steps"]))


@pytest.mark.parametrize("name", PLANS)
def test_session_step_is_the_one_of_p2_10(name):
    plan = load(name)
    assert [s["id"] for s in plan["steps"][:2]] == ["open", "session"]
    assert plan["steps"][0]["do"] == "goto"
    sess = step(plan, "session")
    assert sess["type"] == "session" and sess["key"] == "linkedin" and not sess.get("login")
    assert sess["sign_in"] == {"url": "{site.base_url}/login", "check_url": "{site.base_url}/feed/"}
    cond = sess["logged_in"]
    assert [a["css"] for a in cond["visible"]] == SIGNED_IN_ANCHORS
    assert cond["timeout_ms"] == 15000
    unless = cond["unless"]["any"]
    assert [u["url_contains"] for u in unless if "url_contains" in u] == SIGNED_OUT_URLS
    [shown] = [u["visible"] for u in unless if "visible" in u]
    assert [a["css"] for a in shown] == ["input#session_key", "form.login__form"]


@pytest.mark.parametrize("name", PLANS)
@pytest.mark.parametrize("base", [BASE, FIXTURE, FIXTURE + "/"])
def test_sign_in_descriptor(name, base):
    d = ap.sign_in_descriptor(load(name), base)
    root = base.rstrip("/")
    assert d["sign_in_url"] == f"{root}/login" and d["check_url"] == f"{root}/feed/"
    assert d["logged_in"] == step(load(name), "session")["logged_in"]


@pytest.mark.parametrize("name", PLANS)
def test_plans_have_the_contract_of_p2_10(name):
    plan = load(name)
    ins, outs = ap.schemas(plan)
    field = INPUT[name]
    assert list(plan["inputs"]) == [field] and plan["inputs"][field]["required"] is True
    assert ins["properties"]["input"]["required"] == [field]
    assert ins["properties"]["input"]["properties"][field]["type"] == "string"
    assert "auth" not in ins["properties"]
    assert list(outs["properties"]) == OUTPUTS[name]
    for key, schema in outs["properties"].items():
        if key == "results":
            assert schema == {"type": "array", "items": {"type": "object"}}
        elif key == "name":
            assert schema == {"type": "string"}                   # required: a page without it is a failure
        else:
            assert schema == {"type": ["string", "null"]}
    assert ap.example_input(plan)[field] == {"read_profile": "williamhgates", "read_company": "microsoft",
                                             "search_people": "product manager bangalore"}[name]


def test_steps_and_anchors():
    profile, company, search = (load(n) for n in PLANS)
    assert [s["id"] for s in profile["steps"]] == ["open", "session", "found", "top", "scroll", "about", "experience",
                                                   "experience_group"]
    assert [s["id"] for s in company["steps"]] == ["open", "session", "found", "top", "header"]
    assert [s["id"] for s in search["steps"]] == ["open", "session", "loaded", "people"]

    assert step(profile, "found")["message"] == "LinkedIn shows no profile at that address"
    assert step(company, "found")["message"] == "LinkedIn shows no company at that address"
    # LinkedIn's page has no h1 any more: the name is the top card's h2 (profile) or main's h2 (company)
    assert step(profile, "found")["all"][0]["visible"][:2] == [{"css": f"{TOPCARD} h2"}, {"css": "main h1"}]
    assert step(company, "found")["all"][0]["visible"][:2] == [{"css": "main h2"}, {"css": "main h1"}]
    for plan in (profile, company):
        assert step(plan, "top")["target"] == {"css": "main"} and step(plan, "top")["fields"]["name"]["required"]
    assert step(profile, "top")["fields"]["name"]["css"] == [f"{TOPCARD} h2", "h1"]
    assert step(company, "top")["fields"]["name"]["css"] == ["h1", "h2"]
    top = step(profile, "top")["fields"]
    assert top["headline"]["css"][:2] == [f"{TOPCARD} div:has(h2) + p", "div.text-body-medium.break-words"]
    assert top["location"]["css"][:2] == [f"{TOPCARD} div:has(h2) ~ div > p:first-child",
                                          "span.text-body-small.inline.t-black--light.break-words"]
    assert top["current_company"]["css"] == [f"{TOPCARD} div:has(h2) + p + p"]
    assert step(profile, "about")["target"] == [{"css": "[componentkey$='About']"}, {"css": "section:has(#about)"}]
    assert step(profile, "about")["optional"]
    assert step(profile, "experience")["target"] == [{"css": "[componentkey$='Experience']"},
                                                     {"css": "section:has(#experience)"}]
    assert step(profile, "experience")["optional"]
    # several roles at one company: only a first Experience item with a nested list of bold role lines is a group;
    # its bold first line is the company, the nested list's first bold line the current title, and the group's
    # values win over the single-role reading
    group = step(profile, "experience_group")
    assert group["target"] == {"css": "section:has(#experience) ul > li:first-child:has(li div.t-bold)"}
    assert group["optional"] and group["timeout_ms"] <= 1000
    assert group["fields"]["current_title"]["css"][0] == "li li div.t-bold span[aria-hidden='true']"
    assert group["fields"]["current_company"]["css"][0] == "div.t-bold span[aria-hidden='true']"
    assert profile["output"]["current_title"] == {
        "first_of": ["vars.experience_group.current_title", "vars.experience.current_title"]}
    assert profile["output"]["current_company"] == {"first_of": [
        "vars.experience_group.current_company", "vars.experience.current_company", "vars.top.current_company"]}
    header = step(company, "header")
    assert header["optional"] and header["target"] == {"css": "main"}
    for key in ("industry", "headquarters", "company_size"):
        assert company["output"][key] == {"first_of": [f"vars.header.{key}", f"vars.top.{key}"]}

    labels = step(company, "top")["fields"]
    for key, label in (("overview", "Overview"), ("website", "Website"), ("industry", "Industry"),
                       ("company_size", "Company size"), ("headquarters", "Headquarters"),
                       ("founded", "Founded"), ("specialties", "Specialties")):
        assert labels[key]["regex"].startswith(label)

    goto = step(search, "open")
    assert goto["encode"] is True
    assert goto["url"] == "{site.base_url}/search/results/people/?keywords={input.keywords}&origin=GLOBAL_SEARCH_HEADER"
    people = step(search, "people")
    assert people["max"] == 10
    assert people["each"][:2] == ["[role='list'] > div:has(figure)", "li.reusable-search__result-container"]
    assert people["fields"]["profile_url"]["url"] is True and people["fields"]["profile_url"]["attr"] == "href"
    assert people["fields"]["name"]["required"] is True
    assert search["output"]["results"]["type"] == "list"


def test_the_regexes_read_the_visible_text_shapes():
    """The text-based fields against the text a page's inner_text gives (heading, newline, value)."""
    top = step(load("read_profile"), "top")["fields"]
    text = "Bill Gates\nChair\n39,000,000 followers\n500+ connections"
    assert re.search(top["followers"]["regex"], text).group(1) == "39,000,000"
    assert re.search(top["connections"]["regex"], text).group(1) == "500+"
    assert re.search(top["followers"]["regex"], "1.2M followers").group(1) == "1.2M"
    company = step(load("read_company"), "top")["fields"]
    about = ("Overview\nWe build things.\nWebsite\nhttps://news.microsoft.com/\nIndustry\nSoftware Development\n"
             "Company size\n10,001+ employees\n228,104 associated members\nHeadquarters\nRedmond, Washington\n"
             "Founded\n1975\nSpecialties\nCloud, AI")
    got = {k: re.search(company[k]["regex"], about).group(1) for k in
           ("overview", "website", "industry", "company_size", "headquarters", "founded", "specialties")}
    assert got == {"overview": "We build things.", "website": "https://news.microsoft.com/",
                   "industry": "Software Development", "company_size": "10,001+ employees",
                   "headquarters": "Redmond, Washington", "founded": "1975", "specialties": "Cloud, AI"}


# ------------------------------------------------------------------ inputs

@pytest.mark.parametrize("raw", ["https://www.linkedin.com/in/williamhgates/", "https://linkedin.com/in/williamhgates",
                                 "http://in.linkedin.com/in/williamhgates/?trk=x", "williamhgates",
                                 "  williamhgates  ", "HTTPS://WWW.LINKEDIN.COM/in/williamhgates#about"])
def test_profile_input_normalises_to_the_handle(raw):
    inp, _ = ap.check_inputs(load("read_profile"), {"profile": raw}, None)
    assert inp == {"profile": "williamhgates"}
    again, _ = ap.check_inputs(load("read_profile"), inp, None)         # the agent checks the queued input again
    assert again == inp


# percent-encoded dot segments, slashes and backslashes (a browser resolves `/in/%2e%2e/` to the site root), and
# a `%` that is not a well-formed escape
ENCODED_TRAVERSAL = ["%2e%2e", "%2E%2E", "%2e%2E", ".%2e", "abc%2e", "a%2fb", "a%2Fb", "a%5cb", "abc%", "abc%zz",
                     "abc%2"]


@pytest.mark.parametrize("raw", ["https://evil.org/in/x", "../x", "a/b", "https://www.linkedin.com/company/x",
                                 "https://www.linkedin.com/in/", "ab", "x" * 101, "william gates",
                                 "https://www.linkedin.com.evil.org/in/williamhgates", *ENCODED_TRAVERSAL,
                                 "https://www.linkedin.com/in/%2e%2e/", "https://www.linkedin.com/in/%2E%2E",
                                 "https://www.linkedin.com/in/a%2f..%2f..%2flogout/"])
def test_profile_input_refuses_what_is_not_a_profile(raw):
    with pytest.raises(PlanError, match="profile: invalid value"):
        ap.check_inputs(load("read_profile"), {"profile": raw}, None)


@pytest.mark.parametrize("name,field,prefix", [("read_profile", "profile", "https://www.linkedin.com/in/"),
                                               ("read_company", "company", "https://www.linkedin.com/company/")])
def test_percent_encoded_names_are_kept(name, field, prefix):
    """Real handles carry percent-encoded non-ASCII names (`/in/j%C3%B6rg-m%C3%BCller/`): they stay accepted, as
    typed, and normalise to themselves; a `%2e` in the query string does not matter."""
    plan = load(name)
    for raw in ("j%C3%B6rg-m%C3%BCller", prefix + "j%C3%B6rg-m%C3%BCller/", prefix + "j%c3%b6rg-m%c3%bcller",
                prefix + "j%C3%B6rg-m%C3%BCller/?trk=%2e%2e"):
        inp, _ = ap.check_inputs(plan, {field: raw}, None)
        assert inp[field].lower() == "j%c3%b6rg-m%c3%bcller"
        assert ap.check_inputs(plan, inp, None)[0] == inp
    [url] = ap.static_goto_urls(plan, {field: "j%C3%B6rg"}, {"base_url": BASE})
    assert "/j%C3%B6rg/" in url and "%25" not in url                    # not double-encoded


@pytest.mark.parametrize("raw", ["https://www.linkedin.com/company/microsoft/", "https://linkedin.com/company/microsoft",
                                 "http://in.linkedin.com/company/microsoft/about/?trk=x", "microsoft",
                                 "https://www.linkedin.com/company/microsoft/posts/?feedView=all"])
def test_company_input_normalises_to_the_slug(raw):
    inp, _ = ap.check_inputs(load("read_company"), {"company": raw}, None)
    assert inp == {"company": "microsoft"}
    assert ap.check_inputs(load("read_company"), inp, None)[0] == inp


@pytest.mark.parametrize("raw", ["https://evil.org/company/microsoft", "../x", "https://www.linkedin.com/in/microsoft",
                                 "m", "", *ENCODED_TRAVERSAL, "https://www.linkedin.com/company/%2e%2e/about/",
                                 "https://www.linkedin.com/company/%2E%2E"])
def test_company_input_refuses_what_is_not_a_company(raw):
    with pytest.raises(PlanError, match="company: (invalid value|required)"):
        ap.check_inputs(load("read_company"), {"company": raw}, None)


def test_keywords_are_required_and_at_most_200_characters():
    plan = load("search_people")
    assert ap.check_inputs(plan, {"keywords": "x" * 200}, None)[0] == {"keywords": "x" * 200}
    with pytest.raises(PlanError, match="keywords: too long"):
        ap.check_inputs(plan, {"keywords": "x" * 201}, None)
    for blank in ("   ", " \n\t ", ""):                                   # whitespace-only is missing
        with pytest.raises(PlanError, match="keywords: required"):
            ap.check_inputs(plan, {"keywords": blank}, None)
    with pytest.raises(PlanError, match="keywords: required"):
        ap.check_inputs(plan, {}, None)
    assert ap.check_inputs(plan, {"keywords": "  a&b #c "}, None)[0] == {"keywords": "a&b #c"}


def test_keywords_without_the_normalize_guard_would_let_a_blank_through():
    """Why search_people carries `normalize` (whole value): a plain required string input accepts whitespace-only
    (it trims to ""), which would search LinkedIn for nothing. The guard turns it into `keywords: required`."""
    import copy
    plan = copy.deepcopy(load("search_people"))
    assert plan["inputs"]["keywords"]["normalize"] == {"pattern": "(?s)(?P<value>.+)"}
    assert "pattern" not in plan["inputs"]["keywords"]
    del plan["inputs"]["keywords"]["normalize"]
    assert ap.check_inputs(plan, {"keywords": "   "}, None)[0] == {"keywords": ""}


# ------------------------------------------------------------------ URLs

def test_search_url_encodes_the_keywords():
    plan = load("search_people")
    inp, _ = ap.check_inputs(plan, {"keywords": "a&b #c"}, None)
    [url] = ap.static_goto_urls(plan, inp, {"base_url": BASE})
    assert url == f"{BASE}/search/results/people/?keywords=a%26b%20%23c&origin=GLOBAL_SEARCH_HEADER"
    [url] = ap.static_goto_urls(plan, {"keywords": "pm/../../logout?x=1"}, {"base_url": FIXTURE})
    assert url == (f"{FIXTURE}/search/results/people/?keywords=pm%2F..%2F..%2Flogout%3Fx%3D1"
                   "&origin=GLOBAL_SEARCH_HEADER")


@pytest.mark.parametrize("base", [BASE, FIXTURE, BASE + "/"])
@pytest.mark.parametrize("name,raw", [("read_profile", "https://www.linkedin.com/in/williamhgates/"),
                                      ("read_company", "https://www.linkedin.com/company/microsoft/"),
                                      ("search_people", "product manager & ux / design")])
def test_static_goto_urls_stay_on_the_site(base, name, raw):
    from scraper0.core.urls import same_site_url
    plan = load(name)
    inp, _ = ap.check_inputs(plan, {INPUT[name]: raw}, None)
    urls = ap.static_goto_urls(plan, inp, {"base_url": base})
    root = base.rstrip("/")
    assert urls and all(u.startswith(root + "/") for u in urls)
    for u in urls:
        same_site_url(u, root)                                          # raises ValueError when off the site
    expected = {"read_profile": f"{root}/in/williamhgates/", "read_company": f"{root}/company/microsoft/about/"}
    if name in expected:
        assert urls == [expected[name]]


def test_seeding_adds_the_three_plans_as_local_drafts():
    from sqlalchemy import select

    from scraper0.db.models import ActionVersion, SiteAction
    from scraper0.db.session import session_scope
    from scraper0.services import sites
    sites.seed_plan_actions()
    with session_scope() as s:
        rows = {a.name: a for a in s.scalars(select(SiteAction).where(SiteAction.site_id == SITE))}
        assert set(PLANS) <= set(rows)
        for name, entity in zip(PLANS, ("profile", "company", "person")):
            a = rows[name]
            assert (a.implementation, a.run_on, a.mode, a.entity, a.status) == ("plan", "local", "lookup", entity,
                                                                                 "draft")
            [v] = s.scalars(select(ActionVersion).where(ActionVersion.action_id == a.id)).all()
            assert v.implementation_snapshot["plan"] == load(name)
    assert sites.seed_plan_actions() == 0                               # idempotent
