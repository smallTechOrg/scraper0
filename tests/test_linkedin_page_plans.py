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
             "date", "time", "time_pick", "schedule_ok", "next", "ready", "commit", "rest", "verify"]
    assert [i for i in ids if i in order] == order
    assert "identity_shown" not in ids and "identity_dialog" not in ids
    # ONE expect polls both cases at once (no instant `when` that a late author line could slip between): the page's
    # exact name (Playwright's :text-is: trimmed, case-sensitive, the whole text of an element) as the author element
    # or inside it, or, only when the composer has no author element, an element of the dialog that is neither the
    # editor (a restored draft that names the page never passes) nor a button / menu / listbox ("Post as …" switcher)
    ident = step(sp, "identity")
    assert ident["type"] == "expect" and ident["code"] == "identity_mismatch" and "when" not in ident
    assert "in" not in ident and set(ident) == {"id", "type", "code", "visible", "timeout_ms", "message", "note"}
    assert ident["timeout_ms"] >= 15000
    assert ident["message"] == "the composer does not show the page as the author"
    dlg = "[role='dialog']:has([contenteditable='true'])"
    author = ":is([data-testid*='identity'], [data-testid*='author'], [aria-label*='posting as' i], " \
             "[aria-label*='author' i])"
    safe = ":not([contenteditable]):not([contenteditable] *):not(:has([contenteditable]))"
    name = ':text-is("{vars.page_info.name}")'
    sw = "button, [role='button'], [role='menu'], [role='menuitem'], [role='menuitemradio'], [role='listbox'], " \
         "[role='option'], [role='combobox'], select"
    assert ident["visible"] == [
        {"css": f"{dlg} {author}{safe}{name}"},
        {"css": f"{dlg} {author}{safe} {name}"},
        {"css": f"{dlg}:not(:has({author})) {name}{safe}:not({sw}):not(:is({sw}) *):not(:has({sw}))"}]
    assert not any("text" in alt for alt in ident["visible"])        # never a substring match
    assert step(sp, "identity") is sp["steps"][[s["id"] for s in sp["steps"]].index("composer") + 1]
    # the scheduler's fields are the dialog's, never a date or time input elsewhere on the admin page
    for sid in ("date", "time", "time_pick"):
        assert step(sp, sid)["in"] == [{"css": "[role='dialog']"}], sid
    assert step(sp, "schedule_ok")["message"] == "LinkedIn's scheduler refused that time"
    commit = step(sp, "commit")
    assert {"role": "button", "name": "Schedule", "exact": True} in commit["target"]
    verify = step(sp, "verify")["steps"]
    assert [s["id"] for s in verify][-3:] == ["unidentified", "mine_no_id", "mine"]
    mine = verify[-1]
    # the new post's row showing no post id is verify_failed "the scheduled post shows no id", never an id guessed
    no_id = verify[-2]
    assert no_id["from"] == "vars.unidentified" and no_id["absent"] is True
    assert no_id["where"] == mine["where"] and no_id["match"] == mine["match"]
    assert no_id["message"] == "the scheduled post shows no id"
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
    assert ids == PAGE_CHECK + ["open_scheduled", "loaded", "posts", "unidentified", "no_id", "target", "one_row",
                                "menu", "delete_item", "confirm", "commit", "rest", "verify"]
    # a row that shows no post id might be the one asked for: plan_failed before any click, never already_absent
    no_id = step(dp, "no_id")
    assert no_id == {"id": "no_id", "type": "pick", "from": "vars.unidentified", "where": {"no_id": "<"},
                     "absent": True, "message": "the scheduled post shows no id: nothing was clicked"}
    assert "when" not in no_id and "code" not in no_id
    target = step(dp, "target")
    assert target["type"] == "pick" and target["where"] == {"post_id": "{input.post_id}"}
    assert target["max_rows"] == 100 and not target.get("required")
    # two rows with the requested id: refused before any click (plan_failed), never a guess between them
    one = step(dp, "one_row")
    assert one["type"] == "expect" and "code" not in one and one["timeout_ms"] <= 1000
    assert one["hidden"]["css"].endswith(" >> nth=1") and "{input.post_id}" in one["hidden"]["css"]
    assert "more than one" in one["message"]
    assert step(dp, "posts")["max"] == 100
    for sid in ids[ids.index("menu"):]:
        assert step(dp, sid)["when"] == {"var": "target.row"}, sid
    after = step(dp, "verify")["steps"]
    assert [x["id"] for x in after][-4:] == ["posts_after", "unidentified_after", "no_id_after", "gone"]
    assert after[-2]["from"] == "vars.unidentified_after" and after[-2]["absent"] is True
    gone = after[-1]
    assert gone["absent"] is True and gone["message"] == "the delete was submitted but the post is still listed"
    assert dp["output"]["deleted"]["from"] == "vars.target.found"
    assert dp["output"]["already_absent"]["from"] == "vars.target.absent"
    assert dp["dry_run"]["discard"][0]["target"] == [{"role": "button", "name": "Cancel", "exact": True}]


def test_delete_menu_is_the_rows_own():
    """The menu click is anchored to the list row (a top-level row, never a nested list's) that carries the id the way
    the id is read: the row's own data-urn / componentkey, else a nested one; never a /feed/update/ link (a link in
    a scheduled row is always another post's). LinkedIn's "Open control menu for post by …" first, then "More
    actions"."""
    menu = step(load("delete_scheduled_post"), "menu")
    css = [t["css"] for t in menu["target"]]
    assert [c.endswith("button[aria-label*='control menu' i]") for c in css] == [True, True, False, False]
    assert all(c.startswith(ROW_IS) and "{input.post_id}" in c for c in css)
    assert css[0] == ROW_IS + ":is([data-urn='{input.post_id}'], [componentkey='{input.post_id}'])" \
        " button[aria-label*='control menu' i]"
    assert css[1] == ROW_IS + ":is([data-urn='{input.post_id}'], [componentkey='{input.post_id}'], " \
        ":has([data-urn='{input.post_id}'], [componentkey='{input.post_id}'])) button[aria-label*='control menu' i]"
    assert not any("href" in c for c in css)
    one = step(load("delete_scheduled_post"), "one_row")["hidden"]["css"]
    assert one == css[1].removesuffix(" button[aria-label*='control menu' i]") + " >> nth=1"


ROWS = ["[aria-label*='Scheduled posts' i] [role='listitem']:not([role='listitem'] [role='listitem'])",
        "[data-testid*='scheduled'] li:not([data-testid*='scheduled'] li li)"]
ROW_IS = f":is({ROWS[0]}, {ROWS[1]})"


def test_rows_are_the_lists_own_everywhere():
    """Every read of the scheduled list (extracts, waits) takes its top-level rows only: a list nested in a row
    (a poll, a carousel) is never a row of its own (a false duplicate, an extra id-less row)."""
    for name in WITH_PAGE:
        for s in steps_of(load(name)):
            if s["type"] == "extract" and "each" in s:
                assert s["each"] == ROWS, (name, s["id"])
            if s.get("do") == "wait_for" and isinstance(s.get("target"), list):
                css = [t.get("css") for t in s["target"]]
                assert not any(c and "scheduled" in c.lower() and c not in ROWS for c in css), (name, s["id"])
    import soupsieve as sv
    from bs4 import BeautifulSoup
    html = ('<div data-testid="scheduled-posts-list"><ul><li id="a">A<ul><li id="a1">poll 1</li><li>poll 2</li>'
            '</ul></li><li id="b">B</li></ul></div><section aria-label="Scheduled posts"><ul role="list">'
            '<li role="listitem" id="c">C<div role="listitem" id="c1">x</div></li></ul></section>')
    soup = BeautifulSoup(html, "html.parser")
    assert [e["id"] for e in sv.select(ROWS[1], soup)] == ["a", "b"]
    assert [e["id"] for e in sv.select(ROWS[0], soup)] == ["c"]


POST_ID_SAMPLES = [
    # (row HTML, the id read): only a post URN (share / ugcPost / activity) in a data-urn / componentkey attribute is
    # an id. A scheduled post is unpublished, so its row never links to itself: a /feed/update/ link in it (a link
    # card, a reshare, a link in the text) is always ANOTHER post's and never supplies the id
    # 1. the row's own opening tag wins over anything inside it
    ('<li role="listitem" data-urn="urn:li:share:7001"><a href="/feed/update/urn:li:share:9/">x</a></li>',
     "urn:li:share:7001"),
    ('<li componentkey="urn:li:share:8"><div data-urn="urn:li:share:1">reshared</div></li>', "urn:li:share:8"),
    ('<li class="r" data-x="1" data-urn="urn:li:ugcPost:8"><a href="/feed/update/urn:li:share:1/">r</a></li>',
     "urn:li:ugcPost:8"),
    ('<li data-urn="urn:li:organization:1" componentkey="urn:li:ugcPost:3"><div data-urn="urn:li:share:2"></div>'
     '</li>', "urn:li:ugcPost:3"),
    ('<li aria-label="a &gt; b" data-urn="urn:li:share:11"><article><a href="https://www.linkedin.com/feed/update/'
     'urn:li:activity:7777777/">card</a></article></li>', "urn:li:share:11"),
    ('<li data-urn="urn:li:share:14"><ul><li data-urn="urn:li:share:15">a poll</li></ul></li>', "urn:li:share:14"),
    # 2. no own: a nested one, only when it is the ONE post URN the row shows (the author block's page URN is none)
    ('<li><div data-urn="urn:li:organization:90001">A</div><div data-urn="urn:li:share:72">x</div></li>',
     "urn:li:share:72"),
    ('<li><div componentkey="urn:li:organization:90001">A</div><div componentkey="urn:li:ugcPost:5">x</div></li>',
     "urn:li:ugcPost:5"),
    ('<li><div data-urn="urn:li:share:1"></div><a href="/feed/update/urn:li:share:1/">same</a></li>',
     "urn:li:share:1"),
    ('<li><div data-urn="urn:li:share:2"></div><a href="https://example.com/a">x</a><p>no other post</p></li>',
     "urn:li:share:2"),
    # 2'. ...a second post URN anywhere in the row (a link card, a reshare, a link in the text, an id that only
    # starts with it): no id, never the link's
    ('<li><div data-urn="urn:li:share:17"><p>see</p><article><a href="https://www.linkedin.com/feed/update/'
     'urn:li:activity:7777777/">card</a></article></div></li>', None),
    ('<li><div componentkey="urn:li:ugcPost:4"><div class="reshare"><div data-urn="urn:li:activity:888"></div>'
     '<a href="/feed/update/urn:li:activity:888/">orig</a></div></div></li>', None),
    ('<li><div data-urn="urn:li:share:3"><a href="/feed/update/urn:li:share:1/">r</a>'
     '<a href="/feed/update/urn:li:share:4?t=1">o</a></div></li>', None),
    ('<li><p>see /feed/update/urn:li:share:5/</p><div componentkey="urn:li:share:6"></div></li>', None),
    ('<li><div data-urn="urn:li:share:1"></div><div data-urn="urn:li:share:12"></div></li>', None),
    ('<li><div data-urn="urn:li:share:12"></div><a href="/feed/update/urn:li:share:1/">x</a></li>', None),
    ('<li><div data-urn="urn:li:share:2"></div><a href="/feed/update/urn%3Ali%3Aactivity%3A9/">x</a></li>', None),
    ('<li><div data-urn="urn:li:share:2"></div><div componentkey="urn:li:share:' + "1" * 41 + '"></div></li>', None),
    # 3. a link alone never supplies the id
    ('<li><a href="/feed/update/urn:li:share:9?x=1">x</a></li>', None),
    ('<li><a href="https://www.linkedin.com/feed/update/urn:li:share:9#c">x</a></li>', None),
    ('<li><a href="/feed/update/urn:li:share:9">x</a></li>', None),
    ('<li><div data-urn="urn:li:member:4">A</div><a href="/feed/update/urn:li:activity:6/">x</a></li>', None),
    ('<li><a href="/feed/update/urn:li:share:1/">reshared</a><p>t</p><a href="/feed/update/urn:li:share:2/">b</a>'
     '</li>', None),
    # an attribute named only in text or inside another attribute's value is no attribute
    ('<li><p> data-urn="urn:li:share:1"</p></li>', None),
    ('<li><div title=\'x data-urn="urn:li:share:5"\'>t</div></li>', None),
    # no post URN: no id (a layout key such as SDUI's is the same in every row, or changes every load)
    ('<div componentkey="abc-123"><p>x</p></div>', None),
    ('<li><div data-urn="urn:li:fsd_company:1"></div><div componentkey="zz-1">x</div></li>', None),
    ('<li><div componentkey="com.linkedin.sdui.Card"><a href="/feed/update/k_9/">x</a></div></li>', None),
    ('<li><div componentkey="expandable-text-box">x</div><div componentkey="auto-component-abc123"></div></li>', None),
    ('<li><div data-urn="urn:li:organization:90001">A</div><p>no post id</p></li>', None),
    ('<li><div data-urn="urn:li:fs_miniProfile:AbC">A</div></li>', None),
    ('<li><a href="/feed/update/urn%3Ali%3Ashare%3A1/">x</a></li>', None),
    ('<li><div componentkey="urn:li:share:12x"></div><a href="/feed/update/urn:li:share:1&x">x</a></li>', None),
    ('<li><div componentkey="urn:li:share:' + "1" * 41 + '"></div></li>', None),
    ('<li><div data-urn="urn:li:sharex:1"></div></li>', None),
    ('<li><div data-urn="urn:li:comment:(urn:li:activity:6,7)"></div></li>', None),
]


def post_id_rx(name="list_scheduled_posts", sid="posts"):
    return step(load(name), sid)["fields"]["post_id"]["regex"]


def no_id_rx(name="list_scheduled_posts", sid="unidentified"):
    return step(load(name), sid)["fields"]["no_id"]["regex"]


@pytest.mark.parametrize("html, want", POST_ID_SAMPLES)
def test_post_id_reads_the_posts_own_id(html, want):
    m = re.search(post_id_rx(), html)
    assert (m.group(1) if m else None) == want
    # the id-less check is the exact complement: a row is either read with an id or seen as showing none
    n = re.search(no_id_rx(), html)
    assert (n is not None) == (want is None)
    if n:
        assert n.group(1) == "<"


def test_every_listed_id_is_one_delete_accepts():
    """A92: list ids are post URNs, strings delete_scheduled_post's `post_id` accepts; random row HTML never yields
    anything else, and the id-less check sees exactly the rows that yield nothing."""
    import random
    rx, no_rx = post_id_rx(), no_id_rx()
    accept = re.compile(load("delete_scheduled_post")["inputs"]["post_id"]["pattern"])
    urn = re.compile(r"urn:li:(share|ugcPost|activity):[0-9]{1,40}")
    ids = [w for _, w in POST_ID_SAMPLES if w]
    rnd = random.Random(5)
    alphabet = 'ab:_-.%+=&?#/" <>' + "urn:li:share:1" + "0123456789" * 3 + '""/?#'
    kinds = ["share", "ugcPost", "activity", "organization", "sharex", "comment"]

    def junk(n=12):
        return "".join(rnd.choice(alphabet) for _ in range(rnd.randint(0, n)))

    def rand_urn():
        return rnd.choice([f"urn:li:{rnd.choice(kinds)}:{rnd.choice(['1', '12', '7', '1' * 41])}", junk()])

    def piece():
        return rnd.choice([f'<div data-urn="{rand_urn()}">{junk()}</div>', f'<div componentkey="{rand_urn()}"></div>',
                           f'<a href="/feed/update/{rand_urn()}/">{junk()}</a>', f"<p>{junk()}</p>", junk(30)])
    hits = 0
    for _ in range(3000):
        own = rnd.choice(["", f' data-urn="{rand_urn()}"', f' componentkey="{rand_urn()}"', f" class=x{junk()}"])
        row = f"<li{own}>" + "".join(piece() for _ in range(rnd.randint(0, 4))) + "</li>"
        m = re.search(rx, row)
        assert (m is None) == (re.search(no_rx, row) is not None), row
        if m:
            hits += 1
            ids.append(m.group(1))
            # the id is the own tag's, else the one post URN the row shows
            if not re.match(r'<li[^>]*\s(?:data-urn|componentkey)="' + re.escape(m.group(1)) + '"', row):
                shown = set(re.findall(r'(?:data-urn="|componentkey="|/feed/update/)(urn:li:(?:share|ugcPost|activity)'
                                       r':[0-9]+)', row))
                assert shown == {m.group(1)}, row
    assert hits > 300
    for got in ids:
        assert accept.fullmatch(got) and urn.fullmatch(got), got


def test_rows_without_a_post_urn_never_share_an_id():
    """B1: two different single-row pages whose rows show no post URN (only layout keys) give no id at all, never the
    same one, so a delete can never pick the other page's (or another load's) row."""
    a = '<li class="y6ob2"><div componentkey="expandable-text-box"><p>Post A</p></div></li>'
    b = '<li class="y6ob2"><div componentkey="expandable-text-box"><p>Post B</p></div>' \
        '<div data-urn="auto-component-abc123"></div></li>'
    rx, no_rx = post_id_rx(), no_id_rx()
    assert re.search(rx, a) is None and re.search(rx, b) is None
    assert re.search(no_rx, a) and re.search(no_rx, b)


def test_every_read_of_the_list_checks_for_id_less_rows():
    """Each read of the scheduled list is followed by the same id-less check: its own `unidentified` extract (the
    same rows, the complement of the id regex, the text and time to tell the new post) and an `absent` pick."""
    ls, sp, dp = load("list_scheduled_posts"), load("schedule_post"), load("delete_scheduled_post")
    want_posts = step(ls, "posts")
    sp_v, dp_v = step(sp, "verify")["steps"], step(dp, "verify")["steps"]
    pairs = [(want_posts, step(ls, "unidentified"), step(ls, "no_id")),
             (next(x for x in sp_v if x["id"] == "posts"), next(x for x in sp_v if x["id"] == "unidentified"),
              next(x for x in sp_v if x["id"] == "mine_no_id")),
             (step(dp, "posts"), step(dp, "unidentified"), step(dp, "no_id")),
             (next(x for x in dp_v if x["id"] == "posts_after"),
              next(x for x in dp_v if x["id"] == "unidentified_after"),
              next(x for x in dp_v if x["id"] == "no_id_after"))]
    for posts, unid, check in pairs:
        assert unid["each"] == posts["each"] and unid["max"] == posts["max"]
        assert unid["fields"]["no_id"] == {"regex": no_id_rx(), "from": "html", "required": True}
        assert unid["fields"]["text"] == posts["fields"]["text"]
        assert unid["fields"]["scheduled_at"] == posts["fields"]["scheduled_at"]
        assert check["type"] == "pick" and check["from"] == f"vars.{unid['id']}" and check["absent"] is True
        assert check["message"].startswith("the scheduled post shows no id")
    assert step(ls, "no_id")["where"] == {"no_id": "<"} and ls["steps"][-1]["id"] == "no_id"
    # the new post's own row by text and time: another id-less row does not fail a schedule that committed
    assert set(pairs[1][2]["where"]) == {"text", "scheduled_at"}


def test_the_row_selectors_find_the_row_the_id_was_read_from():
    """S4: the delete's row selector (one_row, menu) finds each sample's row by the id read from it; a longer id that
    starts with it never matches; a row that links to the id is never a match (the link is another post's); a row
    that shows the id in a nested attribute is a second match (one_row stops the delete), never the only one."""
    import soupsieve as sv
    from bs4 import BeautifulSoup
    one = step(load("delete_scheduled_post"), "one_row")["hidden"]["css"].removesuffix(" >> nth=1")
    rx = post_id_rx()
    for html, want in POST_ID_SAMPLES:
        if not want or not html.startswith("<li"):
            continue
        soup = BeautifulSoup(f'<div data-testid="scheduled-posts-list"><ul>{html}</ul></div>', "html.parser")
        got = sv.select(one.replace("{input.post_id}", want), soup)
        assert got == soup.select("div > ul > li"), html
        assert sv.select(one.replace("{input.post_id}", want + "1"), soup) == [], html
        assert re.search(rx, str(got[0])).group(1) == want
    rows = ('<li data-urn="urn:li:share:2"><p>own</p></li>'
            '<li data-urn="urn:li:share:3"><a href="/feed/update/urn:li:share:2/">link card</a></li>'
            '<li data-urn="urn:li:share:4"><div data-urn="urn:li:share:2">embedded</div></li>')
    soup = BeautifulSoup(f'<section aria-label="Scheduled posts"><ul>{rows.replace("<li", "<li role=listitem")}'
                         '</ul></section>', "html.parser")
    assert [e["data-urn"] for e in sv.select(one.replace("{input.post_id}", "urn:li:share:2"), soup)] == \
        ["urn:li:share:2", "urn:li:share:4"]
    assert len(sv.select(one.replace("{input.post_id}", "urn:li:share:3"), soup)) == 1


def test_post_id_after_the_html_round_trip_and_on_a_large_row():
    """The id is read from the row's outerHTML after bs4's round trip (attributes re-quoted, < and > escaped in
    values and text): the same answers there, and a 1 MB row (many tags, attributes, links) is read in well under a
    second by both the id regex and its complement (no catastrophic backtracking)."""
    import time
    from bs4 import BeautifulSoup
    rx, no_rx = post_id_rx(), no_id_rx()
    for html, want in POST_ID_SAMPLES:
        row = BeautifulSoup(html, "html.parser").find()
        m = re.search(rx, str(row))
        assert (m.group(1) if m else None) == want, html
        assert (re.search(no_rx, str(row)) is None) == (want is not None), html
    big = {
        "no id": '<li class="y6ob2">' + '<div class="a b" data-urn="urn:li:organization:1"> href= data-urn= '
                 '/feed/update/ x</div>' * 9000 + "</li>",
        "own id, many links": '<li data-urn="urn:li:share:9">' + '<a href="/feed/update/urn:li:share:1/">x</a>' * 22000
                              + "</li>",
        "nested id at the end": "<li>" + '<i a b c d e f g h="1" j=\'2\'>t</i>' * 22000 + '<div data-urn="urn:li:share:7">'
                                "</div></li>",
        "one huge tag": "<li " + " ".join(f'a{i}="v v"' for i in range(80000)) + "><p>t</p></li>",
    }
    want = {"no id": None, "own id, many links": "urn:li:share:9", "nested id at the end": "urn:li:share:7",
            "one huge tag": None}
    for what, row in big.items():
        assert len(row) > 600_000, what
        t = time.perf_counter()
        m, n = re.search(rx, row), re.search(no_rx, row)
        assert time.perf_counter() - t < 1.5, what
        assert (m.group(1) if m else None) == want[what] and (n is None) == (want[what] is not None), what


def test_list_steps_and_post_fields():
    ls = load("list_scheduled_posts")
    assert [s["id"] for s in ls["steps"]][4:] == ["zone", "open_scheduled", "loaded", "scroll", "expand", "posts",
                                                  "unidentified", "no_id"]
    assert step(ls, "zone")["type"] == "datetime" and ls["output"]["runner_utc_offset"] == {"from": "vars.zone.offset"}
    assert step(ls, "open_scheduled")["url"] == \
        "{site.base_url}/company/{vars.page_info.page_id}/admin/page-posts/scheduled/"
    assert step(ls, "expand")["all"] is True and step(ls, "expand")["max"] == 40
    posts = step(ls, "posts")
    assert posts["max"] == "{input.max_posts}"
    f = posts["fields"]
    assert list(f) == ["post_id", "text", "scheduled_text", "scheduled_at", "author", "media", "edit_url"]
    assert f["post_id"]["required"]
    assert f["post_id"]["from"] == "html"                    # the regex cases: test_post_id_reads_the_posts_own_id
    assert "(urn:li:(?:share|ugcPost|activity):[0-9]{1,40})" in f["post_id"]["regex"]
    text = "Hello\nScheduled for Mon, Dec 28, 2026 at 10:00 AM\nCreated by Asha Rao\n"
    assert re.search(f["scheduled_text"]["regex"], text).group(1) == "Scheduled for Mon, Dec 28, 2026 at 10:00 AM"
    assert re.search(f["scheduled_at"]["regex"], text).group(1) == "Mon, Dec 28, 2026 at 10:00 AM"
    assert re.search(f["author"]["regex"], text).group(1) == "Asha Rao"
    assert re.sub(f["text"]["drop_re"], "", "Long text …see more") == "Long text "
    assert [k["kind"] for k in f["media"]["kinds"]] == ["image", "video", "document", "link", "other"]
    assert f["media"]["default"] == "none"
    # the edit link keeps its query (`?postUrn=…`): `url: true` would drop it and make every row's edit_url the same
    assert f["edit_url"] == {"css": "a[href*='edit']", "attr": "href"}


def test_every_post_list_reads_the_same_fields():
    """The scheduled list is read the same way wherever it is read: the lookup, schedule_post's verify and both of
    delete_scheduled_post's reads; no copy drops the edit link's query."""
    want = step(load("list_scheduled_posts"), "posts")["fields"]
    sp_verify = step(load("schedule_post"), "verify")["steps"]
    dp = load("delete_scheduled_post")
    copies = [next(s for s in sp_verify if s["id"] == "posts"), step(dp, "posts"),
              next(s for s in step(dp, "verify")["steps"] if s["id"] == "posts_after")]
    for c in copies:
        assert c["fields"] == want, c["id"]
        assert c["max"] == 100


def test_list_admin_pages_steps():
    la = load("list_admin_pages")
    assert [s["id"] for s in la["steps"]] == ["open", "session", "find"]
    alts = step(la, "find")["alternatives"]
    assert [[s["id"] for s in alt] for alt in alts] == [["rail", "rail_pages"], ["me", "menu", "menu_pages"],
                                                        ["none"]]
    rail, menu = alts[0][1], alts[1][2]
    assert rail["each"] == ["aside a[href*='/company/'][href*='/admin']"] and rail["max"] == 50
    assert menu["each"] == ["[role='menu'] a[href*='/company/'][href*='/admin']"] and menu["max"] == 50
    assert rail["fields"] == menu["fields"]
    f = rail["fields"]
    # every field but name reads the row's own href (P5.11: admin_url `url: true`, page_id and slug by regex)
    for k in ("admin_url", "page_id", "slug"):
        assert f[k]["attr"] == "href", k
    assert f["admin_url"]["url"] is True and f["page_id"]["required"] and f["name"]["required"]
    href = "/company/90001/admin/dashboard/?trk=r&x=1"
    assert re.search(f["page_id"]["regex"], href).group(1) == "90001"
    assert re.search(f["slug"]["regex"], href) is None                           # numeric admin links: no slug
    assert re.search(f["slug"]["regex"], "/company/smalltech/admin/").group(1) == "smalltech"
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
