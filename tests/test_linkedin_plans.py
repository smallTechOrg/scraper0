"""The shipped LinkedIn read plans (spec/local-runner.md P2.10 and Phase 3 P3.1 to P3.5, roadmap slice L), offline:
each plan validates, can run on a local runner and not on the cloud, carries P2.10's sign-in descriptor and
contract, and its inputs normalise and build URLs as written. Phase 3 adds three plans (`search_posts`,
`recent_activity`, `company_page_text`) and gives all six the pace and safety rules. No browser and no network: the
browser half is tests/test_local_plans_browser.py and tests/test_linkedin_reads_browser.py, against the synthetic
tests/fake_linkedin.py, never LinkedIn."""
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
# no `url_contains` signed-out entries (audit L3): "/login" is inside /company/loginradius/; the P3.5 safety block
# classifies sign-in, authwall and checkpoint pages by path segment right after the goto, before the session step
SIGNED_OUT_URLS: list[str] = []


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
    assert not any("url_contains" in u for u in walk(cond))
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
                                 "  williamhgates  ", "HTTPS://WWW.LINKEDIN.COM/in/williamhgates#about",
                                 # audit L1: `in/<handle>`, with or without a leading slash and with a trailing path
                                 "in/williamhgates", "/in/williamhgates", "in/williamhgates/",
                                 "/in/williamhgates/recent-activity/all/", "williamhgates/", "williamhgates?trk=x",
                                 "www.linkedin.com/in/williamhgates", "linkedin.com/in/williamhgates/details/",
                                 "https://www.linkedin.com/in/williamhgates/recent-activity/all/",
                                 "https://m.linkedin.com/in/williamhgates"])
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
                                 # audit L1: a company given as a profile, a bare path of another shape, dot names
                                 "company/microsoft", "/company/microsoft/", "company/williamhgates",
                                 "linkedin.com/company/microsoft", "x/williamhgates", "feed/williamhgates",
                                 "williamhgates/recent-activity/all/", "in/", "in/ab", "...", "in/...", "in/../x",
                                 "/in//williamhgates", "in\\williamhgates", "jos\u00e9 garc\u00eda", "a\u200bbc",
                                 "in/ab/cde", "evil.org/in/williamhgates",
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
                                 "https://www.linkedin.com/company/microsoft/posts/?feedView=all",
                                 # audit L1: `company/<slug>`, with or without a leading slash and a trailing path
                                 "company/microsoft", "/company/microsoft", "company/microsoft/",
                                 "/company/microsoft/about/", "company/microsoft/posts/?feedView=all", "microsoft/",
                                 "microsoft?trk=x", "microsoft#about", "www.linkedin.com/company/microsoft/",
                                 "  company/microsoft  "])
def test_company_input_normalises_to_the_slug(raw):
    inp, _ = ap.check_inputs(load("read_company"), {"company": raw}, None)
    assert inp == {"company": "microsoft"}
    assert ap.check_inputs(load("read_company"), inp, None)[0] == inp


@pytest.mark.parametrize("raw", ["https://evil.org/company/microsoft", "../x", "https://www.linkedin.com/in/microsoft",
                                 "m", "", *ENCODED_TRAVERSAL, "https://www.linkedin.com/company/%2e%2e/about/",
                                 "https://www.linkedin.com/company/%2E%2E",
                                 # audit L1: a profile given as a company (it used to become the slug "in"), a bare
                                 # path of another shape, dot-only names
                                 "in/williamhgates", "/in/williamhgates", "in/williamhgates/", "/in/microsoft/",
                                 "linkedin.com/in/williamhgates", "x/y", "acme/about", "school/acme", "company/",
                                 "company/m", "..", "...", "company/..", "/company/../in/x", "company/./about",
                                 "micro soft", "evil.org/company/microsoft", "https://www.linkedin.com/company/"])
def test_company_input_refuses_what_is_not_a_company(raw):
    with pytest.raises(PlanError, match="company: (invalid value|required)"):
        ap.check_inputs(load("read_company"), {"company": raw}, None)


UNICODE_SLUGS = ["jos\u00e9-garc\u00eda", "soci\u00e9t\u00e9-exemple", "m\u00fcller.gmbh", "a.b~c_d", "\u5f20\u4f1f-123",
                 "jose\u0301-garci\u0301a", "ab~", "x.y"]


@pytest.mark.parametrize("slug", UNICODE_SLUGS)
@pytest.mark.parametrize("name,field,prefix", [("read_profile", "profile", "in"), ("read_company", "company", "company"),
                                               ("recent_activity", "profile", "in"),
                                               ("recent_activity", "company", "company"),
                                               ("company_page_text", "company", "company")])
def test_unicode_dot_and_tilde_slugs_are_kept(name, field, prefix, slug):
    """Audit L2: sales0 hands over handles and slugs percent-decoded (`jos\u00e9-garc\u00eda`), and real ones carry
    `.` and `~`. Bare, as `in/…` / `company/…` or as a full URL, they stay as typed and normalise to themselves."""
    plan = load(name)
    for raw in (slug, f"{prefix}/{slug}", f"/{prefix}/{slug}/", f"https://www.linkedin.com/{prefix}/{slug}/?trk=x"):
        inp, _ = ap.check_inputs(plan, {field: raw}, None)
        assert inp[field] == slug, raw
        assert ap.check_inputs(plan, inp, None)[0] == inp


@pytest.mark.parametrize("name,field,path", [("read_profile", "profile", "/in/{}/"),
                                             ("read_company", "company", "/company/{}/about/"),
                                             ("recent_activity", "profile", "/in/{}/recent-activity/all/"),
                                             ("recent_activity", "company", "/company/{}/posts/"),
                                             ("company_page_text", "company", "/company/{}/")])
def test_unicode_and_percent_encoded_slugs_open_the_same_page(name, field, path):
    """The goto has no `encode` (it would turn an already-encoded `j%C3%B6rg` into `j%25C3%25B6rg`): a decoded slug
    is put in the URL as text, the browser sends it UTF-8 percent-encoded (WHATWG URL; checked in
    tests/test_linkedin_reads_browser.py), so both forms reach the same page. Either way the URL stays on the site."""
    from urllib.parse import quote, urlsplit

    from scraper0.core.urls import same_site_url, strict_url
    plan = load(name)
    slug = "jos\u00e9-garc\u00eda"
    [decoded] = ap.static_goto_urls(plan, {field: slug}, {"base_url": BASE})
    [encoded] = ap.static_goto_urls(plan, {field: quote(slug)}, {"base_url": BASE})
    assert decoded == BASE + path.format(slug) and encoded == BASE + path.format("jos%C3%A9-garc%C3%ADa")
    assert "%25" not in encoded
    for url in (decoded, encoded):
        same_site_url(url, BASE)
        assert strict_url(url)[1] == "www.linkedin.com"
    assert quote(urlsplit(decoded).path, safe="/%") == urlsplit(encoded).path       # what the browser sends
    for dots in ("a.b~c", "~ab"):
        [url] = ap.static_goto_urls(plan, {field: dots}, {"base_url": BASE})
        assert url == BASE + path.format(dots)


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


# ================================================================== Phase 3 (P3.1 to P3.5, P3.13)

NEW = ("search_posts", "recent_activity", "company_page_text")
ALL = PLANS + NEW
PACE = {"min_ms": 3000, "max_ms": 9000}
HTTP_ERROR = {"search_posts": "stop", "recent_activity": "stop", "company_page_text": "continue",
              "read_profile": "continue", "read_company": "continue", "search_people": "continue"}
RUN_TIMEOUT = {"search_posts": 900, "recent_activity": 600, "company_page_text": 120}
CLOUD = {"search_posts": "it has a collect step (local runners only)",
         "recent_activity": "it has a collect step (local runners only)",
         "company_page_text": "it can sign in only on a person's machine"}
# P3.5, exactly (sales0's detection.py as data)
SAFETY = {
    "session_cookie": "li_at",
    "same_site": "domain",
    "rate_limit_statuses": [429, 999],
    "throttle_403_paths": ["/voyager/api/"],
    "url_rules": [
        {"kind": "captcha", "segment_contains": "captcha"},
        {"kind": "logout", "first_segment": ["login", "login-submit", "uas", "authwall", "signup", "signin", "reg"]},
        {"kind": "logout", "path_prefix": ["/checkpoint/lg/", "/checkpoint/rm/sign-in-another-account", "/m/login"]},
        {"kind": "checkpoint", "first_segment": ["checkpoint"]}],
    "markers": {"captcha": ["iframe[src*='captcha' i]", "iframe[src*='recaptcha']", "iframe[src*='arkoselabs']",
                            "iframe[src*='funcaptcha']", "iframe[title*='captcha' i]", "#captcha-internal",
                            "form[action*='captcha']"],
                "logout": ["input#username", "input[name='session_key']", "form[action*='login']", ".authwall",
                           "[data-test-id*='authwall']", "#authwall"]},
}
# sales0's values (sales0/scraper/selectors.py, urls.py, permalink.py, parsing.py), copied once: the plan's
# selectors are today's LinkedIn as sales0's live-proven worker reads it, unchanged (P3.3)
SALES0_SELECTORS = {
    "sdui_post": '[data-view-name="feed-full-update"]',
    "sdui_listitem": '[role="listitem"][componentkey]',
    "sdui_listitem_key_re": r"^expanded(.+?)FeedType_[A-Za-z_]+$",
    "key_attr": "componentkey",
    "sdui_actor": '[data-view-name="feed-actor"]',
    "sdui_text": ['[data-view-name="feed-commentary"]', '[data-testid="expandable-text-box"]'],
    "sdui_expand": '[data-testid="expandable-text-button"]',
    "sdui_text_exclude": ['[data-view-name="feed-update-image"]', '[data-view-name="feed-article"]',
                          '[data-view-name="feed-document-container"]'],
    "sdui_control_menu": '[data-view-name="feed-control-menu"]',
    "sdui_scroll_container": '[data-testid="lazy-column"]',
    "listitem_card": '[role="listitem"]',
    "listitem_post_markers": ['[data-testid="expandable-text-box"]', '[data-view-name="feed-commentary"]',
                              'button[aria-label^="Open control menu for post by"]'],
    "listitem_text": ['[data-testid="expandable-text-box"]', '[data-view-name="feed-commentary"]'],
    "listitem_menu": 'button[aria-label^="Open control menu for post by"]',
    "listitem_menu_label_re": r"^Open control menu for post by\s+(.+?)\s*$",
    "listitem_key_prefix_re": r"^(?:update-card-focus|expanded)",
    "urn_attributes": ["data-urn", "data-id"],
    "urn_prefixes": ["urn:li:activity:", "urn:li:ugcPost:", "urn:li:share:"],
    "post_links": ['a[href*="/feed/update/urn:li:activity:"]', 'a[href*="/feed/update/urn:li:ugcPost:"]',
                   'a[href*="/feed/update/urn:li:share:"]', 'a[href*="/posts/"]'],
    "card_containers": 'li, article, [role="article"], [data-view-name*="update" i], [data-view-name*="search-entity" i]',
    "feed_update_href_re": r"/feed/update/(urn:li:(?:activity|ugcPost|share):\d+)",
    "posts_slug_href_re": r"/posts/[^/?#]*-(activity|ugcPost|share)-(\d+)",
    "any_urn_re": r"urn:li:(?:activity|ugcPost|share):\d+",
    "urn_re": r"^urn:li:(?:activity|ugcPost|share):\d+$",
    "author_anchor": 'a[href*="/in/"], a[href*="/company/"]',
    "author_name_in_anchor": ['[aria-hidden="true"]', "span[dir]"],
    "author_aria_label_strip": ["View ", "\u2019s profile", "'s profile", "\u2019 profile", "' profile", ", graphic"],
    "legacy_author_name": '.update-components-actor__title span[aria-hidden="true"]',
    "legacy_author_profile_link": "a.update-components-actor__meta-link",
    "legacy_author_headline": '.update-components-actor__description span[aria-hidden="true"]',
    "legacy_relative_time": '.update-components-actor__sub-description span[aria-hidden="true"]',
    "headline_skip_re": (r"^(?:[•·]\s*)?(?:1st|2nd|3rd\+?|\d+(?:st|nd|rd|th)\+?|\+?\s*follow|following|premium|verified)$"
                         r"|degree connection$"),
    "text_selectors": ['[data-test-id*="commentary" i]', '[dir="ltr"]', "span[dir]", ".update-components-text"],
    "relative_time_short_re": r"^\s*(\d+)\s*(mins|min|mo|m|hrs|hr|h|s|d|wk|w|yrs|yr|y)\b",
    "relative_time_long_re": r"(\d+)\s+(second|minute|hour|day|week|month|year)s?\s+ago",
    "see_more_aria": ['[data-testid="expandable-text-button"]', 'button[aria-label*="see more" i]',
                      'button[aria-label*="show more" i]', '[role="button"][aria-label*="see more" i]'],
    "see_more_text_candidates": 'button, [role="button"]',
    "see_more_text_re": r"^(?:(?:…|\.\.\.)\s*(?:(?:see|show)\s*)?|(?:see|show)\s*)more$",
    "see_more_exclude_re": r"actions|options|menu|comment|reaction",
    "legacy_see_more": "button.feed-shared-inline-show-more-text__see-more-less-toggle",
    "legacy_no_results": ".search-reusable-search-no-results",
    "no_results_text_tags": "h1, h2, h3, p",
    "no_results_prefix": "no results found",
    "no_results_exact": "no results",
    "control_menu_trigger_label_re": r"control menu|more actions",
    "copy_link_text": "copy link to post",
    "doc_menu": '[role="menu"]',
    "reshare_marker": "[Reshared post]",
    "short_link_hosts": ["lnkd.in", "www.lnkd.in"],
    "source_ref_key_max_len": 197,
    "permalink_template": "{base}/feed/update/{urn}/",
    "post_path_markers": ["/feed/update/", "/posts/"],
    "profile_path_prefixes": ["/in/", "/company/"],
    "search_path_prefixes": ["/search/"],
}
FEED_FIELDS = ["search_url", "posts", "cards_found", "no_results", "drift_warning", "strategy", "scrolls", "expanded",
               "parse_errors", "field_misses", "permalink_attempts", "permalinks_found", "short_links", "stop_reason"]
NEW_OUTPUTS = {
    "search_posts": ["keywords", "date_posted", "sort", *FEED_FIELDS, "page_loads"],
    "recent_activity": ["profile", "company", "activity_url", *FEED_FIELDS, "page_loads"],
    "company_page_text": ["company", "company_url", "title", "url", "text", "page_loads"],
}


@pytest.mark.parametrize("name", NEW)
def test_new_plan_validates_runs_locally_and_not_on_the_cloud(name):
    plan = load(name)
    assert ap.validate(plan) is plan
    assert plan["mode"] == "lookup" and "auth" not in plan
    assert ap.local_problem(plan) is None
    assert ap.cloud_problem(plan) == CLOUD[name]
    assert not ap.uses_ai(plan)
    kinds = [(s["type"], s.get("do")) for s in walk(plan["steps"]) if "type" in s]
    assert ("captcha", None) not in kinds and ("browser", "upload") not in kinds
    for bad in ("click", "fill", "type", "press", "select", "check", "upload"):   # it clicks nothing itself
        assert ("browser", bad) not in kinds


@pytest.mark.parametrize("name", ALL)
def test_every_plan_is_level_2_with_the_pace_and_safety_of_p3_5(name):
    plan = load(name)
    assert ap.plan_level(plan) == 2
    assert plan["pace"] == PACE
    assert plan["safety"] == {**SAFETY, "http_error": HTTP_ERROR[name]}
    assert plan.get("run_timeout_s") == RUN_TIMEOUT.get(name)
    # every URL from the site's base URL, no LinkedIn host written in, domcontentloaded gotos
    gotos = [s for s in walk(plan["steps"]) if s.get("do") == "goto"]
    assert gotos and all(s["url"].startswith("{site.base_url}/") for s in gotos)
    assert all(s.get("wait_until") == "domcontentloaded" for s in gotos)
    assert "linkedin.com" not in json.dumps([s.get("url") for s in gotos])


@pytest.mark.parametrize("name", ALL)
def test_no_fixed_wait_over_2_s(name):
    """P2.10 / A63: `wait` steps and `settle_ms` stay ≤ 2 s; pace (randomised, before page actions) and the
    collector's polled growth and content waits are not fixed waits."""
    plan = load(name)
    for s in walk(plan["steps"]):
        if s.get("do") == "wait":
            assert s.get("ms", 0) <= 2000, s
        assert s.get("settle_ms", 0) <= 2000, s
        if s.get("type") == "pace":
            assert s["max_ms"] <= 2000, s          # the one in-plan pace step is a short rest


@pytest.mark.parametrize("name", NEW)
@pytest.mark.parametrize("base", [BASE, FIXTURE, FIXTURE + "/"])
def test_new_plans_sign_in_like_the_phase_2_plans(name, base):
    plan = load(name)
    sess = step(plan, "session")
    assert sess == step(load("read_profile"), "session")
    d = ap.sign_in_descriptor(plan, base)
    root = base.rstrip("/")
    assert d["sign_in_url"] == f"{root}/login" and d["check_url"] == f"{root}/feed/"
    assert d["logged_in"] == sess["logged_in"]
    # the session step comes right after the plan's goto(s), as in P2.10
    at = [s["id"] for s in plan["steps"]].index("session")
    assert at >= 1 and all(s.get("do") == "goto" for s in plan["steps"][:at])


def test_new_plan_steps():
    search, activity, company = (load(n) for n in NEW)
    assert [s["id"] for s in search["steps"]] == ["open", "session", "posts"]
    assert [s["id"] for s in activity["steps"]] == ["open_profile", "open_company", "session", "posts"]
    assert [s["id"] for s in company["steps"]] == ["open", "session", "found", "scroll", "rest", "page"]

    goto = step(search, "open")
    assert goto["encode"] is True
    assert goto["url"] == ("{site.base_url}/search/results/content/?keywords={input.keywords}"
                           "&datePosted=%22{input.date_posted}%22&sortBy=%22{input.sort}%22&origin=FACETED_SEARCH")
    assert step(activity, "open_profile")["when"] == {"input": "profile"}
    assert step(activity, "open_profile")["url"] == "{site.base_url}/in/{input.profile}/recent-activity/all/"
    assert step(activity, "open_company")["when"] == {"input": "company"}
    assert step(activity, "open_company")["url"] == "{site.base_url}/company/{input.company}/posts/"
    assert activity["inputs_one_of"] == [["profile", "company"]]
    assert step(company, "open")["url"] == "{site.base_url}/company/{input.company}/"

    found = step(company, "found")
    assert found["message"] == "LinkedIn shows no company at that address"
    texts = json.dumps(found, ensure_ascii=False)
    for marker in ("This page doesn't exist", "This page doesn\u2019t exist", "/404/", "/company/unavailable"):
        assert marker in texts
    scroll = step(company, "scroll")
    assert (scroll["type"], scroll["do"], scroll["px"], scroll["times"]) == ("browser", "scroll", [500, 1000], 1)
    rest = step(company, "rest")
    assert (rest["type"], rest["min_ms"], rest["max_ms"]) == ("pace", 500, 1300)
    page = step(company, "page")
    assert page["target"] == [{"css": "main"}, {"css": "body"}]
    assert page["fields"]["text"] == {"text": True, "whitespace": "lines", "max_chars": 20000, "required": True,
                                      "message": "the company page had no readable text"}
    assert page["fields"]["title"] == {"page": "title", "max_chars": 300}
    assert page["fields"]["url"] == {"page": "url"}


@pytest.mark.parametrize("name,permalinks", [("search_posts", "{input.max_permalinks}"), ("recent_activity", 0)])
def test_collect_steps_carry_sales0s_selectors_and_the_fixed_limits(name, permalinks):
    from scraper0.core import collectors
    posts = step(load(name), "posts")
    assert (posts["type"], posts["collector"], posts["into"]) == ("collect", "feed_posts", "feed")
    assert posts["selectors"] == SALES0_SELECTORS
    assert posts["limits"] == {"max_posts": "{input.max_posts}", "max_scrolls": "{input.max_scrolls}",
                               "max_expands": "{input.max_expands}", "max_permalinks": permalinks,
                               "no_growth_scrolls": 2, "permalink_misses": 3, "growth_wait_ms": 2500,
                               "content_wait_ms": 15000}
    collectors.validate(posts)                                          # the collector accepts its own step


@pytest.mark.parametrize("name", NEW)
def test_new_plans_have_the_contract_of_p3_1(name):
    plan = load(name)
    ins, outs = ap.schemas(plan)
    assert list(outs["properties"]) == NEW_OUTPUTS[name]
    out = plan["output"]
    assert out["page_loads"] == {"from": "usage.page_loads", "type": "int"}
    if name != "company_page_text":
        for k in FEED_FIELDS:
            assert out[k]["from"] == f"vars.feed.{k}"
        assert out["posts"]["type"] == "list" and out["field_misses"]["type"] == "dict"
        assert all(out[k]["type"] == "int" for k in ("cards_found", "scrolls", "expanded", "parse_errors",
                                                      "permalink_attempts", "permalinks_found", "short_links"))
        assert out["no_results"]["type"] == out["drift_warning"]["type"] == "bool"
    if name == "recent_activity":
        assert out["activity_url"] == {"from": "vars.feed.search_url"}
        assert ins["properties"]["input"]["required"] == []
    if name == "search_posts":
        assert ins["properties"]["input"]["required"] == ["keywords"]
        assert ap.example_input(plan)["keywords"] == "hiring ai trainer"
    if name == "company_page_text":
        assert out["company_url"] == {"template": "{site.base_url}/company/{input.company}/"}
        assert out["text"]["required"] is True
        assert out["text"]["message"] == "the company page had no readable text"
        assert ins["properties"]["input"]["required"] == ["company"]


# ------------------------------------------------------------------ Phase 3 inputs and bounds

BOUNDS = {"search_posts": {"max_posts": (1, 80, 20), "max_scrolls": (0, 20, 20), "max_expands": (0, 40, 40),
                           "max_permalinks": (0, 15, 15)},
          "recent_activity": {"max_posts": (1, 15, 15), "max_scrolls": (0, 20, 20), "max_expands": (0, 40, 40)}}


def test_search_posts_inputs_and_defaults():
    plan = load("search_posts")
    inp, _ = ap.check_inputs(plan, {"keywords": "  hiring ai trainer "}, None)
    assert inp == {"keywords": "hiring ai trainer", "date_posted": "past-week", "sort": "date_posted",
                   "max_posts": 20, "max_scrolls": 20, "max_expands": 40, "max_permalinks": 15}
    assert plan["inputs"]["date_posted"]["enum"] == ["past-24h", "past-week", "past-month"]
    assert plan["inputs"]["sort"]["enum"] == ["date_posted", "relevance"]
    for value in ("past-24h", "past-week", "past-month"):
        assert ap.check_inputs(plan, {"keywords": "x", "date_posted": value}, None)[0]["date_posted"] == value
    for field, bad in (("date_posted", "past-year"), ("date_posted", "week"), ("sort", "latest")):
        with pytest.raises(PlanError, match=f"{field}: must be one of"):
            ap.check_inputs(plan, {"keywords": "x", field: bad}, None)
    for blank in ("", "   ", "\n"):
        with pytest.raises(PlanError, match="keywords: required"):
            ap.check_inputs(plan, {"keywords": blank}, None)
    with pytest.raises(PlanError, match="keywords: too long"):
        ap.check_inputs(plan, {"keywords": "x" * 201}, None)
    assert ap.check_inputs(plan, {"keywords": "x" * 200}, None)[0]["keywords"] == "x" * 200


@pytest.mark.parametrize("name", list(BOUNDS))
def test_limit_inputs_are_bounded_to_sales0s_caps(name):
    plan = load(name)
    base = {"keywords": "x"} if name == "search_posts" else {"profile": "williamhgates"}
    ins, _ = ap.schemas(plan)
    for field, (lo, hi, default) in BOUNDS[name].items():
        spec = plan["inputs"][field]
        assert (spec["type"], spec["minimum"], spec["maximum"], spec["default"]) == ("integer", lo, hi, default)
        assert ap.check_inputs(plan, base, None)[0][field] == default
        for ok in (lo, hi):
            assert ap.check_inputs(plan, {**base, field: ok}, None)[0][field] == ok
        for bad in (lo - 1, hi + 1):
            with pytest.raises(PlanError, match=f"{field}: must be from {lo} to {hi}"):
                ap.check_inputs(plan, {**base, field: bad}, None)
        with pytest.raises(PlanError, match=f"{field}: not a valid integer"):
            ap.check_inputs(plan, {**base, field: "5"}, None)
        prop = ins["properties"]["input"]["properties"][field]
        assert prop["default"] == default
    assert "max_permalinks" not in plan["inputs"] or name == "search_posts"


def test_search_posts_url_encodes_keywords_date_and_sort():
    plan = load("search_posts")
    inp, _ = ap.check_inputs(plan, {"keywords": "a&b #c", "date_posted": "past-24h", "sort": "relevance"}, None)
    [url] = ap.static_goto_urls(plan, inp, {"base_url": BASE})
    assert url == (f"{BASE}/search/results/content/?keywords=a%26b%20%23c&datePosted=%22past-24h%22"
                   "&sortBy=%22relevance%22&origin=FACETED_SEARCH")
    inp, _ = ap.check_inputs(plan, {"keywords": "a&b #c"}, None)                  # the defaults
    [url] = ap.static_goto_urls(plan, inp, {"base_url": FIXTURE + "/"})
    assert url == (f"{FIXTURE}/search/results/content/?keywords=a%26b%20%23c&datePosted=%22past-week%22"
                   "&sortBy=%22date_posted%22&origin=FACETED_SEARCH")
    [url] = ap.static_goto_urls(plan, {**inp, "keywords": "x/../../logout?y=1"}, {"base_url": BASE})
    assert "keywords=x%2F..%2F..%2Flogout%3Fy%3D1&" in url


@pytest.mark.parametrize("raw", ["https://www.linkedin.com/in/williamhgates/", "williamhgates",
                                 "http://in.linkedin.com/in/williamhgates/?x=1"])
def test_recent_activity_profile_normalises_like_read_profile(raw):
    plan = load("recent_activity")
    inp, _ = ap.check_inputs(plan, {"profile": raw}, None)
    assert inp["profile"] == "williamhgates" and "company" not in inp
    assert ap.check_inputs(plan, inp, None)[0] == inp
    assert plan["inputs"]["profile"]["normalize"] == load("read_profile")["inputs"]["profile"]["normalize"]
    assert plan["inputs"]["company"]["normalize"] == load("read_company")["inputs"]["company"]["normalize"]
    assert plan["inputs"]["profile"]["required"] is False and plan["inputs"]["company"]["required"] is False


def test_recent_activity_needs_exactly_one_of_profile_and_company():
    plan = load("recent_activity")
    with pytest.raises(PlanError, match="one of profile, company is required"):
        ap.check_inputs(plan, {}, None)
    with pytest.raises(PlanError, match="one of profile, company is required"):
        ap.check_inputs(plan, {"profile": "", "company": None}, None)
    with pytest.raises(PlanError, match="only one of profile, company may be given"):
        ap.check_inputs(plan, {"profile": "williamhgates", "company": "microsoft"}, None)
    with pytest.raises(PlanError, match="company: invalid value"):
        ap.check_inputs(plan, {"company": "https://evil.org/company/x"}, None)
    with pytest.raises(PlanError, match="profile: invalid value"):
        ap.check_inputs(plan, {"profile": "%2e%2e"}, None)


@pytest.mark.parametrize("name,raw,expected", [
    ("search_posts", {"keywords": "hiring ai trainer"},
     "/search/results/content/?keywords=hiring%20ai%20trainer&datePosted=%22past-week%22&sortBy=%22date_posted%22"
     "&origin=FACETED_SEARCH"),
    ("recent_activity", {"profile": "https://www.linkedin.com/in/williamhgates/"}, "/in/williamhgates/recent-activity/all/"),
    ("recent_activity", {"company": "https://www.linkedin.com/company/microsoft/about/"}, "/company/microsoft/posts/"),
    ("company_page_text", {"company": "https://www.linkedin.com/company/microsoft/"}, "/company/microsoft/"),
])
@pytest.mark.parametrize("base", [BASE, FIXTURE])
def test_one_page_load_on_the_site(name, raw, expected, base):
    """static_goto_urls renders exactly the one page each call opens, and nav_upper_bound (the page loads reserved
    at submit) is 1."""
    from scraper0.core.urls import same_site_url
    plan = load(name)
    inp, _ = ap.check_inputs(plan, raw, None)
    urls = ap.static_goto_urls(plan, inp, {"base_url": base})
    assert urls == [base + expected]
    same_site_url(urls[0], base)
    assert ap.nav_upper_bound(plan, inp, {"base_url": base}) == 1


@pytest.mark.parametrize("name", PLANS)
def test_phase_2_plans_still_open_one_page(name):
    plan = load(name)
    inp, _ = ap.check_inputs(plan, {INPUT[name]: ap.example_input(plan)[INPUT[name]]}, None)
    assert ap.nav_upper_bound(plan, inp, {"base_url": BASE}) == 1


def test_company_page_text_input_normalises_like_read_company():
    plan = load("company_page_text")
    assert plan["inputs"]["company"] == load("read_company")["inputs"]["company"]
    assert ap.check_inputs(plan, {"company": "https://www.linkedin.com/company/microsoft/posts/"}, None)[0] == \
        {"company": "microsoft"}
    with pytest.raises(PlanError, match="company: required"):
        ap.check_inputs(plan, {}, None)


# ------------------------------------------------------------------ text shaping (P3.4 fields, P3.13)

def test_search_people_current_collapses_whitespace():
    """P3.13: a wrapped "Current:" line ("Senior PM at\\nFlipkart" in the row's text) is read as one line."""
    field = step(load("search_people"), "people")["fields"]["current"]
    assert field["whitespace"] == "collapse"
    row = "Asha Rao\nSenior Product Manager at Flipkart\nBengaluru, Karnataka, India\nCurrent: Senior PM at\nFlipkart"
    raw = re.search(field["regex"], row).group(1)
    assert raw == "Senior PM at\nFlipkart"
    assert ap.shape_text(raw, field) == "Senior PM at Flipkart"
    assert ap.shape_text("  Senior   PM\t at \n\n Flipkart ", field) == "Senior PM at Flipkart"
    stopped = re.search(field["regex"], "Current: Lead at\n Acme\nConnect").group(1)
    assert ap.shape_text(stopped, field) == "Lead at Acme"                  # the button line is not part of it


def test_company_page_text_keeps_lines_and_caps_the_text():
    field = step(load("company_page_text"), "page")["fields"]["text"]
    raw = "Microsoft\n\n  Software   Development · Redmond \nSoftware Development · Redmond\n\nPage posts\n"
    assert ap.shape_text(raw, field) == "Microsoft\nSoftware Development · Redmond\nPage posts"
    assert len(ap.shape_text("word " * 10_000, field)) == 20_000
    assert ap.shape_text("   \n \n", field) == ""                           # so `required` refuses it


def test_seeding_adds_the_six_plans_as_local_drafts():
    from sqlalchemy import select

    from scraper0.db.models import ActionVersion, SiteAction
    from scraper0.db.session import session_scope
    from scraper0.services import sites
    sites.seed_plan_actions()
    with session_scope() as s:
        rows = {a.name: a for a in s.scalars(select(SiteAction).where(SiteAction.site_id == SITE))}
        assert set(ALL) <= set(rows)
        for name, entity in zip(NEW, ("post", "post", "company_page")):
            a = rows[name]
            assert (a.implementation, a.run_on, a.mode, a.entity) == ("plan", "local", "lookup", entity)
            versions = s.scalars(select(ActionVersion).where(ActionVersion.action_id == a.id)).all()
            assert versions[-1].implementation_snapshot["plan"] == load(name)


@pytest.mark.parametrize("name", ALL)
def test_the_contract_example_is_a_valid_call(name):
    """The contract's curl uses `example_input`: it must pass the plan's own checks (bounds, enums, exactly one of
    profile and company), so the documented call works as written."""
    plan = load(name)
    example = ap.example_input(plan)
    inp, _ = ap.check_inputs(plan, example, None)
    assert ap.nav_upper_bound(plan, inp, {"base_url": BASE}) == 1
    if name == "recent_activity":
        assert example["company"] is None and inp == {"profile": "williamhgates", "max_posts": 15, "max_scrolls": 20,
                                                      "max_expands": 40}
