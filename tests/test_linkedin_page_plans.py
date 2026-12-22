"""The shipped LinkedIn company-page plans of Phase 5 (spec/local-runner.md P5.1, P5.3, P5.4, P5.11; roadmap Phase 5
slice L), offline: `list_admin_pages`, `list_scheduled_posts` (lookups), `schedule_post`, `delete_scheduled_post`
(local writes). Each validates at level 3, runs on a local runner and never on the cloud, carries P2.10's sign-in
descriptor, the plan pace and the P3.5 safety block, and has the inputs, bounds, timeouts and page loads P5.1
writes. No browser and no network: the browser half is tests/test_linkedin_pages_browser.py, against the synthetic
tests/fake_linkedin.py, never LinkedIn."""
import copy
import json
import re
from datetime import datetime, timezone

import pytest

from scraper0 import site_plans
from scraper0.core import action_plans as ap
from scraper0.core.plans import PlanError

SITE = "linkedin-com"
BASE = "https://www.linkedin.com"
FIXTURE = "http://127.0.0.1:8765"
LOOKUPS = ("list_admin_pages", "list_scheduled_posts")
WRITES = ("schedule_post", "delete_scheduled_post")
FOUR = LOOKUPS + WRITES
WITH_PAGE = ("list_scheduled_posts", "schedule_post", "delete_scheduled_post")
RUN_TIMEOUT = {"list_admin_pages": 120, "list_scheduled_posts": 300, "schedule_post": 600,
               "delete_scheduled_post": 300}
NAV = {"list_admin_pages": 1, "list_scheduled_posts": 2, "schedule_post": 2, "delete_scheduled_post": 3}
PAGE_CHECK = ["open_admin", "session", "admin_check", "page_info"]
SIGNED_IN_ANCHORS = ['[data-testid="primary-nav"]', 'header a[href*="/notifications/"]', 'header a[href*="/mynetwork"]',
                     "img.global-nav__me-photo", "button.global-nav__primary-link-me-menu-trigger", "#global-nav",
                     "header.global-nav"]
# a moment the contract examples are valid at: 2027-01-05T04:30:00Z is 10 days ahead
EXAMPLE_NOW = datetime(2026, 12, 26, 4, 30, tzinfo=timezone.utc)
_PLACEHOLDER = re.compile(r"\{([A-Za-z_][\w.\-]*)\}")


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


def steps_of(plan: dict):
    """Every step dict of a plan: top level, any_of alternatives, verify steps, dry_run.discard."""
    return [s for s in walk([plan["steps"], (plan.get("dry_run") or {}).get("discard") or []])
            if isinstance(s, dict) and "type" in s and "id" in s]


def call(name: str, now: datetime = EXAMPLE_NOW, **raw) -> dict:
    return ap.check_inputs(load(name), raw, None, now=now)[0]


# ------------------------------------------------------------------ shape and where they run

@pytest.mark.parametrize("name", FOUR)
def test_plan_validates_at_level_3_runs_locally_and_not_on_the_cloud(name):
    plan = load(name)
    assert ap.validate(plan) is plan
    assert "auth" not in plan and "verify" not in plan
    assert ap.plan_level(plan) == 3
    assert ap.cloud_problem(plan) is not None
    assert not ap.uses_ai(plan)
    assert not any(s.get("type") == "captcha" or s.get("uses_ai") for s in walk(plan))
    if name in LOOKUPS:
        assert plan["mode"] == "lookup"
        assert ap.local_problem(plan) is None
        assert not any(s.get("do") in ("type", "upload") for s in steps_of(plan))
    else:
        assert plan["mode"] == "write"
        assert ap.local_write_problem(plan) is None
        assert "write" in ap.local_problem(plan)          # a write is never a lookup
        [commit] = [s for s in plan["steps"] if s.get("commit")]
        assert commit["id"] == "commit" and commit["do"] == "click" and "target" in commit
        assert not commit.get("optional") and not commit.get("retry") and not commit.get("all")
        after = plan["steps"][plan["steps"].index(commit) + 1:]
        assert [s["type"] for s in after] == ["pace", "verify"]


@pytest.mark.parametrize("name", FOUR)
def test_pace_safety_evidence_and_run_timeout(name):
    plan = load(name)
    assert plan["pace"] == {"min_ms": 3000, "max_ms": 9000}
    assert plan["run_timeout_s"] == RUN_TIMEOUT[name]
    safety = plan["safety"]
    assert safety["http_error"] == "continue"
    # the P3.5 block the Phase 3 plans carry, the same rules for the same site
    other = load("read_company")["safety"]
    assert {k: v for k, v in safety.items() if k != "http_error"} == {k: v for k, v in other.items() if k != "http_error"}
    assert safety["session_cookie"] == "li_at" and 429 in safety["rate_limit_statuses"]
    ev = plan["evidence"]
    assert ev["scope"][-1] == "body" and "[role='dialog']" in ev["scope"]
    assert all(isinstance(h, str) and h for h in ev["hide"])


@pytest.mark.parametrize("name", FOUR)
def test_session_step_and_sign_in_descriptor_of_p2_10(name):
    plan = load(name)
    first = plan["steps"][0]
    assert first["do"] == "goto" and plan["steps"][1]["id"] == "session"
    sess = step(plan, "session")
    assert sess["key"] == "linkedin" and not sess.get("login")
    assert sess["sign_in"] == {"url": "{site.base_url}/login", "check_url": "{site.base_url}/feed/"}
    assert [a["css"] for a in sess["logged_in"]["visible"]] == SIGNED_IN_ANCHORS
    assert sess == step(load("read_company"), "session")
    for base in (BASE, FIXTURE, FIXTURE + "/"):
        d = ap.sign_in_descriptor(plan, base)
        root = base.rstrip("/")
        assert d["sign_in_url"] == f"{root}/login" and d["check_url"] == f"{root}/feed/"


@pytest.mark.parametrize("name", FOUR)
def test_urls_come_from_the_site_and_no_fixed_wait_is_long(name):
    plan = load(name)
    gotos = [s for s in steps_of(plan) if s.get("do") == "goto"]
    assert gotos and all(s["url"].startswith("{site.base_url}/") for s in gotos)
    assert all(s.get("wait_until") == "domcontentloaded" for s in gotos)
    assert all(s.get("encode") for s in gotos if "{input." in s["url"] or "{vars." in s["url"])
    assert "linkedin.com" not in json.dumps([s["url"] for s in gotos])
    waits = [s for s in steps_of(plan) if s.get("do") == "wait"]
    assert all(s["ms"] <= 2000 for s in waits)
    assert all(s.get("settle_ms", 0) <= 2000 for s in walk(plan))


@pytest.mark.parametrize("name", FOUR)
def test_page_loads_bound(name):
    plan = load(name)
    example = {k: v for k, v in ap.example_input(plan).items() if v is not None}
    data = ap.check_inputs(plan, example, None, now=EXAMPLE_NOW)[0]
    for base in (BASE, FIXTURE):
        assert ap.nav_upper_bound(plan, data, {"base_url": base}) == NAV[name]


def test_the_page_check_is_the_same_four_steps_in_three_plans():
    checks = [load(n)["steps"][:4] for n in WITH_PAGE]
    assert [s["id"] for s in checks[0]] == PAGE_CHECK
    assert checks[0] == checks[1] == checks[2]
    goto, _, admin, info = checks[0]
    assert goto["url"] == "{site.base_url}/company/{input.page}/admin/" and goto["encode"] is True
    assert admin["type"] == "expect" and admin["code"] == "not_page_admin"
    assert "administer" in admin["message"]
    url_cond, visible = admin["all"]
    assert url_cond["url_contains"] == "/admin/"
    assert visible["timeout_ms"] == 15000
    anchors = visible["visible"]
    assert anchors[:2] == [{"css": "[data-testid*='admin'][data-testid*='create']"},     # data-testid first
                           {"css": "[data-testid*='admin'] [data-testid*='create']"}]
    assert {"role": "button", "name": "Start a post"} in anchors and {"text": "Start a post"} in anchors
    assert info["type"] == "extract" and info["target"] == [{"css": "main"}, {"css": "body"}]
    f = info["fields"]
    assert f["page_id"]["page"] == "url" and f["page_id"]["required"]
    assert re.search(f["page_id"]["regex"], "https://www.linkedin.com/company/90001/admin/dashboard/").group(1) == "90001"
    assert f["name"]["required"] and f["name"]["css"][0] == "[data-testid*='org-name']"
    assert f["slug"]["attr"] == "href" and not f["slug"].get("required")
    assert re.search(f["slug"]["regex"], "/company/smalltech-test/?viewAsMember=true").group(1) == "smalltech-test"
    assert "list_admin_pages" not in WITH_PAGE and load("list_admin_pages")["steps"][0]["url"] == "{site.base_url}/feed/"


# ------------------------------------------------------------------ inputs

@pytest.mark.parametrize("name", WITH_PAGE)
@pytest.mark.parametrize("raw, want", [
    ("smalltech", "smalltech"), ("smalltech-test", "smalltech-test"), ("12345678", "12345678"),
    ("company/smalltech", "smalltech"), ("https://www.linkedin.com/company/smalltech/", "smalltech"),
    ("https://www.linkedin.com/company/12345678/admin/dashboard/", "12345678"),
    ("https://www.linkedin.com/company/12345678/admin/page-posts/scheduled/", "12345678"),
    ("  smalltech  ", "smalltech"),
])
def test_page_input_accepts_a_slug_an_id_and_an_admin_url(name, raw, want):
    extra = {"schedule_post": {"text": "hi", "scheduled_at": "2027-01-05T04:30:00Z"},
             "delete_scheduled_post": {"post_id": "urn:li:share:7001"}}.get(name, {})
    assert call(name, page=raw, **extra)["page"] == want


@pytest.mark.parametrize("name", WITH_PAGE)
@pytest.mark.parametrize("raw", ["company/../feed", "../feed", "company/..", "a/b", "https://evil.org/company/x",
                                 "x" * 301, "%2e%2e", "company/%2e%2e/feed", "smalltech/../../feed"])
def test_page_input_refuses_what_is_not_a_page(name, raw):
    with pytest.raises(PlanError, match="page: (invalid value|too long)"):
        ap.check_inputs(load(name), {"page": raw}, None, now=EXAMPLE_NOW)


def test_inputs_and_bounds_of_p5_1():
    assert load("list_admin_pages")["inputs"] == {}
    assert call("list_admin_pages") == {}

    ls = load("list_scheduled_posts")["inputs"]
    assert list(ls) == ["page", "max_posts"] and ls["page"]["required"] and ls["page"]["max_length"] == 300
    assert ls["page"]["normalize"] == load("read_company")["inputs"]["company"]["normalize"]
    assert (ls["max_posts"]["minimum"], ls["max_posts"]["maximum"], ls["max_posts"]["default"]) == (1, 100, 50)
    assert call("list_scheduled_posts", page="smalltech") == {"page": "smalltech", "max_posts": 50}
    for bad in (0, 101, "x"):
        with pytest.raises(PlanError, match="max_posts"):
            call("list_scheduled_posts", page="smalltech", max_posts=bad)

    sp = load("schedule_post")["inputs"]
    assert list(sp) == ["page", "text", "scheduled_at", "link", "image_url"]
    assert [k for k, v in sp.items() if v.get("required")] == ["page", "text", "scheduled_at"]
    assert sp["text"]["max_length"] == 3000 and sp["text"]["text_rules"] is True
    assert sp["scheduled_at"]["datetime_window"] == {"min_ahead_s": 3600, "max_ahead_s": 7776000, "step_minutes": 15}
    for k in ("link", "image_url"):
        assert sp[k]["http_url"] is True and sp[k]["max_length"] == 2048

    dp = load("delete_scheduled_post")["inputs"]
    assert list(dp) == ["page", "post_id"] and dp["post_id"]["required"] and dp["post_id"]["max_length"] == 200
    assert dp["post_id"]["pattern"] == "^[A-Za-z0-9:_\\-.]{1,200}$"
    for ok in ("urn:li:share:7001", "urn:li:ugcPost:12", "abc_DEF-1.2"):
        assert call("delete_scheduled_post", page="smalltech", post_id=ok)["post_id"] == ok
    for bad in ("x' or '1", "urn li", "a" * 201, "a]b", "a\"b"):
        with pytest.raises(PlanError, match="post_id"):
            call("delete_scheduled_post", page="smalltech", post_id=bad)


def test_schedule_post_time_window_on_the_server():
    now = datetime(2026, 12, 23, 10, 7, tzinfo=timezone.utc)
    ok = call("schedule_post", now=now, page="smalltech", text="hi", scheduled_at="2026-12-23T17:00:00+05:30")
    assert ok["scheduled_at"] == "2026-12-23T11:30:00Z"                    # canonical UTC
    for bad in ("2026-12-23T11:00:00",                                       # naive
                "2026-12-23T10:45:00Z",                                      # 38 minutes ahead
                "2026-12-23T11:07:00Z",                                      # not a quarter hour
                "2027-03-24T10:15:00Z",                                      # over 90 days
                "tomorrow"):
        with pytest.raises(PlanError, match="scheduled_at"):
            call("schedule_post", now=now, page="smalltech", text="hi", scheduled_at=bad)


@pytest.mark.parametrize("text, problem", [("", "required"), ("   \n ", "required"), ("a" * 3001, "too long"),
                                           ("bad \u202e order", "invalid"), ("bell \x07", "invalid")])
def test_schedule_post_text_rules(text, problem):
    with pytest.raises(PlanError, match=f"text: {problem}"):
        call("schedule_post", page="smalltech", text=text, scheduled_at="2027-01-05T04:30:00Z")


def test_schedule_post_text_link_and_image_are_kept():
    got = call("schedule_post", page="smalltech", text="Hello @Asha\r\n#hiring", scheduled_at="2027-01-05T04:30:00Z",
               link="https://smalltech.in/blog", image_url="https://cdn.example.org/a.png")
    assert got["text"] == "Hello @Asha\n#hiring"
    assert got["link"] == "https://smalltech.in/blog" and got["image_url"] == "https://cdn.example.org/a.png"
    for bad in ("javascript:alert(1)", "https://u:p@x.org/", "ftp://x.org/a.png", "https://x.org/a b"):
        with pytest.raises(PlanError, match="link"):
            call("schedule_post", page="smalltech", text="hi", scheduled_at="2027-01-05T04:30:00Z", link=bad)


@pytest.mark.parametrize("name", FOUR)
def test_the_contract_example_is_a_valid_call(name):
    plan = load(name)
    ins, outs = ap.schemas(plan)
    example = {k: v for k, v in ap.example_input(plan).items() if v is not None}
    data = ap.check_inputs(plan, example, None, now=EXAMPLE_NOW)[0]
    assert set(ins["properties"]["input"]["required"]) <= set(data)
    assert "page_loads" in outs["properties"]
    if name in WITH_PAGE:
        assert example["page"] == "smalltech"
        assert outs["properties"]["page"]["type"] == "object"


def test_outputs_of_p5_1():
    _, la = ap.schemas(load("list_admin_pages"))
    assert list(la["properties"]) == ["pages", "count", "page_loads"]
    assert la["properties"]["count"]["type"] in ("integer", ["integer", "null"])
    _, ls = ap.schemas(load("list_scheduled_posts"))
    assert list(ls["properties"]) == ["page", "posts", "count", "runner_utc_offset", "page_loads"]
    assert list(ls["properties"]["page"]["properties"]) == ["page_id", "slug", "name"]
    _, sp = ap.schemas(load("schedule_post"))
    assert list(sp["properties"]) == ["page", "post_id", "scheduled_at", "edit_url", "text_excerpt", "verified",
                                      "page_loads"]
    assert load("schedule_post")["output"]["verified"] == {"value": True, "type": "bool"}
    _, dp = ap.schemas(load("delete_scheduled_post"))
    assert list(dp["properties"]) == ["page", "post_id", "deleted", "already_absent", "page_loads"]


# ------------------------------------------------------------------ steps and anchors (P5.11)

def test_every_typed_value_comes_from_the_input():
    for name in WRITES:
        plan = load(name)
        dt_ids = {s["id"] for s in steps_of(plan) if s["type"] == "datetime"}
        for s in steps_of(plan):
            if s.get("do") != "type":
                continue
            names = _PLACEHOLDER.findall(s["value"])
            assert names, s["id"]
            for p in names:
                head, _, rest = p.partition(".")
                assert head == "input" or (head == "vars" and rest.split(".")[0] in dt_ids), (s["id"], p)
            assert len(_PLACEHOLDER.sub("", s["value"])) <= 20
        assert not any(s.get("do") in ("fill", "select", "check") for s in steps_of(plan))
    sp = load("schedule_post")
    assert step(sp, "type_text")["value"] == "{input.text}" and step(sp, "type_text")["check_text"] is True
    assert step(sp, "type_text")["dismiss"] == "[role='listbox']"
    assert step(sp, "type_link")["value"] == "\n\n{input.link}" and step(sp, "type_link")["clear"] is False
    assert step(sp, "type_link")["when"] == {"input": "link"}
    assert step(sp, "date")["value"] == "{vars.when.date}" and step(sp, "time")["value"] == "{vars.when.time}"
    assert step(sp, "when")["formats"] == {"date": "MM/DD/YYYY", "time": "h:mm A"}
    assert step(sp, "when")["from"] == "{input.scheduled_at}"
    [upload] = [s for s in steps_of(sp) if s.get("do") == "upload"]
    assert upload["file"]["kind"] == "image" and upload["file"]["url"] == "{input.image_url}"
    assert upload["when"] == {"input": "image_url"}


def test_schedule_post_steps():
    sp = load("schedule_post")
    ids = [s["id"] for s in sp["steps"]]
    assert ids[:4] == PAGE_CHECK
    order = ["when", "open_composer", "composer", "identity", "type_text", "type_link", "attach", "open_schedule",
             "date", "time", "schedule_ok", "next", "ready", "commit", "rest", "verify"]
    assert [i for i in ids if i in order] == order
    assert step(sp, "identity")["code"] == "identity_mismatch"
    assert step(sp, "identity")["text_contains"] == "{vars.page_info.name}"
    assert step(sp, "schedule_ok")["message"] == "LinkedIn's scheduler refused that time"
    commit = step(sp, "commit")
    assert {"role": "button", "name": "Schedule", "exact": True} in commit["target"]
    verify = step(sp, "verify")["steps"]
    assert [s["id"] for s in verify][-1] == "mine"
    mine = verify[-1]
    assert mine["match"] == {"text": "prefix", "scheduled_at": "same_minute"} and mine["required"] is True
    assert mine["message"] == "the post was submitted but is not in the scheduled list"
    show = sp["dry_run"]["show"]
    assert set(show["fields"]) == {"identity", "text", "scheduled"}
    assert show["fields"]["text"]["max_chars"] == 500
    discard = sp["dry_run"]["discard"]
    assert discard[0] == {"id": "escape", "type": "browser", "do": "press", "key": "Escape"}
    assert all(s["do"] in ("click", "press", "wait_for", "wait") for s in discard)
    assert sp["output"]["post_id"]["from"] == "vars.mine.row.post_id"


def test_delete_scheduled_post_steps():
    dp = load("delete_scheduled_post")
    ids = [s["id"] for s in dp["steps"]]
    assert ids == PAGE_CHECK + ["open_scheduled", "loaded", "posts", "target", "menu", "delete_item", "confirm",
                                "commit", "rest", "verify"]
    target = step(dp, "target")
    assert target["type"] == "pick" and target["where"] == {"post_id": "{input.post_id}"}
    assert target["max_rows"] == 100 and not target.get("required")
    assert step(dp, "posts")["max"] == 100
    for sid in ids[ids.index("menu"):]:
        assert step(dp, sid)["when"] == {"var": "target.row"}, sid
    gone = step(dp, "verify")["steps"][-1]
    assert gone["absent"] is True and gone["message"] == "the delete was submitted but the post is still listed"
    assert dp["output"]["deleted"]["from"] == "vars.target.found"
    assert dp["output"]["already_absent"]["from"] == "vars.target.absent"
    assert dp["dry_run"]["discard"][0]["target"] == [{"role": "button", "name": "Cancel", "exact": True}]


def test_list_steps_and_post_fields():
    ls = load("list_scheduled_posts")
    assert [s["id"] for s in ls["steps"]][4:] == ["zone", "open_scheduled", "loaded", "scroll", "expand", "posts"]
    assert step(ls, "zone")["type"] == "datetime" and ls["output"]["runner_utc_offset"] == {"from": "vars.zone.offset"}
    assert step(ls, "open_scheduled")["url"] == \
        "{site.base_url}/company/{vars.page_info.page_id}/admin/page-posts/scheduled/"
    assert step(ls, "expand")["all"] is True and step(ls, "expand")["max"] == 40
    posts = step(ls, "posts")
    assert posts["max"] == "{input.max_posts}"
    f = posts["fields"]
    assert list(f) == ["post_id", "text", "scheduled_text", "scheduled_at", "author", "media", "edit_url"]
    assert f["post_id"]["required"]
    row = ('<li role="listitem" data-urn="urn:li:share:7001"><a href="/feed/update/urn:li:share:9/">x</a></li>')
    assert re.search(f["post_id"]["regex"], row).group(1) == "urn:li:share:7001"
    assert re.search(f["post_id"]["regex"], '<li><a href="/feed/update/urn:li:share:9?x=1">x</a></li>').group(1) \
        == "urn:li:share:9"
    assert re.search(f["post_id"]["regex"], '<div componentkey="abc-123"><p>x</p></div>').group(1) == "abc-123"
    text = "Hello\nScheduled for Mon, Dec 28, 2026 at 10:00 AM\nCreated by Asha Rao\n"
    assert re.search(f["scheduled_text"]["regex"], text).group(1) == "Scheduled for Mon, Dec 28, 2026 at 10:00 AM"
    assert re.search(f["scheduled_at"]["regex"], text).group(1) == "Mon, Dec 28, 2026 at 10:00 AM"
    assert re.search(f["author"]["regex"], text).group(1) == "Asha Rao"
    assert re.sub(f["text"]["drop_re"], "", "Long text …see more") == "Long text "
    assert [k["kind"] for k in f["media"]["kinds"]] == ["image", "video", "document", "link", "other"]
    assert f["media"]["default"] == "none"


def test_list_admin_pages_steps():
    la = load("list_admin_pages")
    assert [s["id"] for s in la["steps"]] == ["open", "session", "find"]
    alts = step(la, "find")["alternatives"]
    assert [[s["id"] for s in alt] for alt in alts] == [["rail", "rail_pages"], ["me", "menu", "menu_pages"],
                                                        ["none"]]
    rail = alts[0][1]["fields"]
    a = '<a class="x9" href="/company/90001/admin/dashboard/?trk=r"><span>SmallTech Test</span></a>'
    assert re.search(rail["page_id"]["regex"], a).group(1) == "90001"
    assert re.search(rail["admin_url"]["regex"], a).group(1) == "/company/90001/admin/dashboard/?trk=r"
    assert re.search(rail["slug"]["regex"], a) is None                           # numeric admin links: no slug
    assert re.search(rail["slug"]["regex"], '<a href="/company/smalltech/admin/">').group(1) == "smalltech"
    assert la["output"]["pages"]["first_of"] == ["vars.rail_pages", "vars.menu_pages"]
    assert la["output"]["pages"]["default"] == [] and la["output"]["count"]["type"] == "count"


def test_a_malformed_copy_is_refused():
    """The validator still guards the shipped shapes: a commit moved onto the verify step's side or a typed value
    taken from the page is a PlanError (the shipped files are the only ones that pass)."""
    sp = copy.deepcopy(load("schedule_post"))
    step(sp, "type_text")["value"] = "{vars.page_info.name}"
    with pytest.raises(PlanError):
        ap.validate(sp)
    dp = copy.deepcopy(load("delete_scheduled_post"))
    dp["steps"].remove(step(dp, "verify"))
    dp["steps"].insert(4, {"id": "verify", "type": "verify", "steps": [{"id": "p", "type": "pace"}]})
    try:
        ap.validate(dp)
        problem = ap.local_write_problem(dp)
    except PlanError as e:
        problem = str(e)
    assert problem
