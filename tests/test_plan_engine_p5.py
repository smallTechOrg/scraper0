"""Phase 5 plan language and engine additions (spec/local-runner.md P5.3, P5.4): validation of each addition and
its malformed forms, `local_write_problem` row by row, `local_problem` / `cloud_problem`, `plan_level` 3,
`nav_upper_bound` for the shapes of P5.1, `check_inputs` with `datetime_window` / `http_url` / `text_rules`,
`write_summary`, output `default` / `count`, the runner's new keyword arguments, `pick` and `datetime` steps
without a page, and the image checks of an upload. Offline: no browser; the download tests use a local
http.server on 127.0.0.1 only."""
import copy
import threading
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from zoneinfo import ZoneInfo

import pytest

from scraper0 import site_plans
from scraper0.core import action_plans as ap
from scraper0.core.plans import PlanError

COMPANY = (r"(?i)^(?:https?://(?:[a-z]{2,3}\.)?(?:www\.)?linkedin\.com/)?(?:company/)?(?P<value>[A-Za-z0-9\-_%]{2,100})"
           r"(?:/admin)?(?:/[a-z\-/]*)?/?(?:[?#].*)?$")
SAFETY = {"session_cookie": "li_at", "same_site": "domain", "rate_limit_statuses": [429, 999],
          "url_rules": [{"kind": "captcha", "segment_contains": "captcha"},
                        {"kind": "checkpoint", "first_segment": ["checkpoint"]}],
          "markers": {"captcha": ["iframe[src*='captcha' i]"]}, "http_error": "continue"}
PACE = {"min_ms": 3000, "max_ms": 9000}
WINDOW = {"min_ahead_s": 3600, "max_ahead_s": 7776000, "step_minutes": 15}
SITE = {"base_url": "https://www.linkedin.com"}
FORMATS = ["ddd, MMM D, YYYY [at] h:mm A", "MMM D, YYYY, h:mm A", "ddd, MMM D [at] h:mm A", "MMM D [at] h:mm A"]


def page_check() -> list[dict]:
    return [
        {"id": "open_admin", "type": "browser", "do": "goto", "url": "{site.base_url}/company/{input.page}/admin/",
         "encode": True, "wait_until": "domcontentloaded"},
        {"id": "session", "type": "session", "key": "site",
         "sign_in": {"url": "{site.base_url}/login", "check_url": "{site.base_url}/feed/"},
         "logged_in": {"visible": {"css": "#global-nav"}, "unless": {"url_contains": "/login"}}},
        {"id": "admin_check", "type": "expect", "code": "not_page_admin", "timeout_ms": 15000,
         "message": "this LinkedIn account does not administer that page",
         "all": [{"url_contains": "/admin/"}, {"visible": [{"role": "button", "name": "Start a post"}]}]},
        {"id": "page_info", "type": "extract", "target": [{"css": "main"}, {"css": "body"}],
         "fields": {"page_id": {"page": "url", "regex": "/company/(\\d+)/admin", "required": True},
                    "name": {"css": ["[data-testid*='org-name']", "main h2"], "whitespace": "collapse",
                             "max_chars": 200, "required": True},
                    "slug": {"css": ["a[href*='viewAsMember']"], "attr": "href", "regex": "/company/([^/?#]+)/"}}},
    ]


def scheduled_steps(max_tpl="{input.max_posts}") -> list[dict]:
    return [
        {"id": "open_scheduled", "type": "browser", "do": "goto", "encode": True, "wait_until": "domcontentloaded",
         "url": "{site.base_url}/company/{vars.page_info.page_id}/admin/page-posts/scheduled/"},
        {"id": "loaded", "type": "browser", "do": "wait_for", "timeout_ms": 15000,
         "target": [{"css": "[aria-label*='Scheduled posts' i] [role='listitem']"}, {"text": "No scheduled posts"}]},
        {"id": "expand", "type": "browser", "do": "click", "all": True, "max": 40,
         "target": [{"role": "button", "name": "see more"}, {"text": "…see more"}]},
        {"id": "posts", "type": "extract", "target": [{"css": "main"}, {"css": "body"}],
         "each": "[role='listitem']", "max": max_tpl,
         "fields": {"post_id": {"css": ["[data-urn]"], "attr": "data-urn", "required": True},
                    "text": {"css": ["[data-testid*='post-text']"], "whitespace": "lines",
                             "drop_re": "(?:…|\\.\\.\\.)\\s*see more\\s*$", "max_chars": 3000},
                    "scheduled_text": {"regex": "(Scheduled for [^\\n]+)"},
                    "scheduled_at": {"datetime": {"formats": FORMATS, "regex": "Scheduled for (.+)"}},
                    "author": {"regex": "Created by ([^\\n]+)"},
                    "media": {"kinds": [{"kind": "image", "css": "img[alt*='image' i]"},
                                        {"kind": "video", "css": "video"}], "default": "none"}}},
    ]


def list_plan() -> dict:
    return {"plan_version": 1, "kind": "action", "mode": "lookup", "pace": dict(PACE), "safety": copy.deepcopy(SAFETY),
            "run_timeout_s": 300,
            "inputs": {"page": {"type": "string", "required": True, "max_length": 300, "normalize": {"pattern": COMPANY}},
                       "max_posts": {"type": "integer", "default": 50, "minimum": 1, "maximum": 100}},
            "steps": page_check() + scheduled_steps(),
            "output": {"page": {"object": {"page_id": {"from": "vars.page_info.page_id"},
                                           "name": {"from": "vars.page_info.name"}}},
                       "posts": {"from": "vars.posts", "type": "list", "default": []},
                       "count": {"from": "vars.posts", "type": "count"}}}


def schedule_plan() -> dict:
    return {"plan_version": 1, "kind": "action", "mode": "write", "pace": dict(PACE), "safety": copy.deepcopy(SAFETY),
            "run_timeout_s": 600, "evidence": {"scope": ["[role='dialog']", "main"], "hide": ["#msg-overlay"]},
            "inputs": {"page": {"type": "string", "required": True, "max_length": 300, "normalize": {"pattern": COMPANY}},
                       "text": {"type": "string", "required": True, "max_length": 3000, "text_rules": True},
                       "scheduled_at": {"type": "string", "required": True, "datetime_window": dict(WINDOW)},
                       "link": {"type": "string", "max_length": 2048, "http_url": True},
                       "image_url": {"type": "string", "max_length": 2048, "http_url": True}},
            "steps": page_check() + [
                {"id": "when", "type": "datetime", "from": "{input.scheduled_at}",
                 "formats": {"date": "MM/DD/YYYY", "time": "h:mm A"}},
                {"id": "open_composer", "type": "browser", "do": "click",
                 "target": [{"role": "button", "name": "Start a post"}]},
                {"id": "identity", "type": "expect", "code": "identity_mismatch",
                 "text_contains": "{vars.page_info.name}", "in": [{"css": "[role='dialog']"}]},
                {"id": "type_text", "type": "browser", "do": "type", "value": "{input.text}",
                 "target": [{"css": "[contenteditable='true'][role='textbox']"}], "dismiss": "[role='listbox']"},
                {"id": "type_link", "type": "browser", "do": "type", "when": {"input": "link"}, "clear": False,
                 "check_text": False, "value": "\n\n{input.link}",
                 "target": [{"css": "[contenteditable='true'][role='textbox']"}]},
                {"id": "attach", "type": "browser", "do": "upload", "when": {"input": "image_url"},
                 "target": {"css": "input[type='file']"}, "file": {"url": "{input.image_url}", "kind": "image"}},
                {"id": "date", "type": "browser", "do": "type", "value": "{vars.when.date}",
                 "target": [{"label": "Date"}]},
                {"id": "time", "type": "browser", "do": "type", "value": "{vars.when.time}",
                 "target": [{"label": "Time"}]},
                {"id": "commit", "type": "browser", "do": "click", "commit": True,
                 "target": {"role": "button", "name": "Schedule", "exact": True}},
                {"id": "rest", "type": "pace"},
                {"id": "verify", "type": "verify", "steps": scheduled_steps(max_tpl=100)[:2] + [
                    scheduled_steps(max_tpl=100)[3],
                    {"id": "mine", "type": "pick", "from": "vars.posts", "required": True,
                     "where": {"text": "{input.text}", "scheduled_at": "{input.scheduled_at}"},
                     "match": {"text": "prefix", "scheduled_at": "same_minute"},
                     "message": "the post was submitted but is not in the scheduled list"}]}],
            "dry_run": {"show": {"target": {"css": "[role='dialog']"},
                                 "fields": {"text": {"css": "[role='textbox']", "max_chars": 500}}},
                        "discard": [{"id": "esc", "type": "browser", "do": "press", "key": "Escape"},
                                    {"id": "discard", "type": "browser", "do": "click", "optional": True,
                                     "timeout_ms": 3000, "target": {"role": "button", "name": "Discard"}}]},
            "output": {"post_id": {"from": "vars.mine.row.post_id", "required": True},
                       "scheduled_at": {"from": "vars.mine.row.scheduled_at"},
                       "verified": {"value": True, "type": "bool"}}}


def delete_plan() -> dict:
    gated = {"var": "target.row"}
    steps = page_check() + scheduled_steps(max_tpl=100)[:2] + [scheduled_steps(max_tpl=100)[3]] + [
        {"id": "target", "type": "pick", "from": "vars.posts", "where": {"post_id": "{input.post_id}"},
         "max_rows": 100},
        {"id": "menu", "type": "browser", "do": "click", "when": gated,
         "target": [{"css": "[data-urn='{input.post_id}'] button[aria-label*='more' i]"}]},
        {"id": "commit", "type": "browser", "do": "click", "commit": True, "when": gated,
         "target": {"role": "button", "name": "Delete", "exact": True}},
        {"id": "rest", "type": "pace", "when": gated},
        {"id": "verify", "type": "verify", "when": gated, "steps": scheduled_steps(max_tpl=100)[:2] + [
            scheduled_steps(max_tpl=100)[3],
            {"id": "gone", "type": "pick", "from": "vars.posts", "where": {"post_id": "{input.post_id}"},
             "absent": True, "message": "the delete was submitted but the post is still listed"}]}]
    return {"plan_version": 1, "kind": "action", "mode": "write", "pace": dict(PACE), "safety": copy.deepcopy(SAFETY),
            "inputs": {"page": {"type": "string", "required": True, "normalize": {"pattern": COMPANY}},
                       "post_id": {"type": "string", "required": True, "max_length": 200,
                                   "pattern": "^[A-Za-z0-9:_\\-.]{1,200}$"}},
            "steps": steps,
            "dry_run": {"discard": [{"id": "cancel", "type": "browser", "do": "click", "optional": True,
                                     "target": {"role": "button", "name": "Cancel"}}]},
            "output": {"deleted": {"from": "vars.target.found", "type": "bool"},
                       "already_absent": {"from": "vars.target.absent", "type": "bool"}}}


def step(p: dict, sid: str) -> dict:
    for st in ap._walk(p["steps"]):
        if st.get("id") == sid:
            return st
    raise KeyError(sid)


def lookup_base() -> dict:
    """A level-1 lookup to add one addition to."""
    return {"plan_version": 1, "kind": "action", "mode": "lookup",
            "inputs": {"page": {"type": "string", "required": True}, "n": {"type": "integer", "default": 5}},
            "steps": [{"id": "open", "type": "browser", "do": "goto", "url": "{site.base_url}/x/{input.page}/"},
                      {"id": "rows", "type": "extract", "each": "li", "fields": {"t": {"text": True}}}],
            "output": {"rows": {"from": "vars.rows", "type": "list"}}}


def write_base() -> dict:
    """A level-1 write to add one addition to."""
    return {"plan_version": 1, "kind": "action", "mode": "write",
            "inputs": {"text": {"type": "string", "required": True}},
            "steps": [{"id": "open", "type": "browser", "do": "goto", "url": "{site.base_url}/new"},
                      {"id": "fill", "type": "browser", "do": "fill", "target": {"css": "textarea"},
                       "value": "{input.text}"},
                      {"id": "commit", "type": "browser", "do": "click", "commit": True, "target": {"css": "#go"}}],
            "output": {"ok": {"value": True, "type": "bool"}}}


# ------------------------------------------------------------------ the three shapes validate

def test_the_three_shapes_validate_at_level_3():
    for p in (list_plan(), schedule_plan(), delete_plan()):
        assert ap.validate(p)
        assert ap.plan_level(p) == 3
    assert ap.local_problem(list_plan()) is None
    assert ap.local_write_problem(schedule_plan()) is None
    assert ap.local_write_problem(delete_plan()) is None
    for p in (list_plan(), schedule_plan(), delete_plan()):
        assert ap.cloud_problem(p) is not None


def test_nav_upper_bound_for_the_shapes_of_p5_1():
    assert ap.nav_upper_bound(list_plan(), {"page": "smalltech"}, SITE) == 2
    assert ap.nav_upper_bound(schedule_plan(), {"page": "smalltech"}, SITE) == 2     # admin + verify's re-read
    assert ap.nav_upper_bound(delete_plan(), {"page": "smalltech"}, SITE) == 3       # admin + list + verify


def test_nav_upper_bound_leaves_out_a_verify_skipped_by_a_missing_input():
    p = schedule_plan()
    step(p, "verify")["when"] = {"input": "link"}
    assert ap.nav_upper_bound(p, {"page": "xy"}, SITE) == 1
    assert ap.nav_upper_bound(p, {"page": "xy", "link": "https://a.example/"}, SITE) == 2


def test_walk_descends_into_verify_steps():
    ids = [st.get("id") for st in ap._walk(schedule_plan()["steps"])]
    assert "mine" in ids and ids.index("mine") > ids.index("verify")


# ------------------------------------------------------------------ malformed forms are a PlanError

def _set(sid, **kv):
    def f(p):
        step(p, sid).update(kv)
    return f


MALFORMED = [
    # type value: a {vars.x} of a non-datetime step, a 21-character literal, a page value, an unknown input
    ("schedule", _set("type_text", value="{vars.page_info.name}"), "type value uses"),
    ("schedule", _set("type_text", value="{input.text}" + "x" * 21), "21 characters of literal text"),
    ("schedule", _set("type_text", value="{output.x}"), "type value uses"),
    ("schedule", _set("type_text", value="{input.nope}"), "not an input"),
    ("schedule", _set("type_text", value=None), "type"),
    ("schedule", _set("type_text", delay_ms=[5, 50]), "delay_ms"),
    ("schedule", _set("type_text", delay_ms=[50, 400]), "delay_ms"),
    ("schedule", _set("type_text", delay_ms=[90, 50]), "delay_ms"),
    ("schedule", _set("type_text", newline="tab"), "newline"),
    ("schedule", _set("type_text", clear="yes"), "clear"),
    ("schedule", _set("type_text", dismiss=""), "dismiss"),
    # pick and expect codes: a plan cannot fake a safety code
    ("schedule", _set("mine", code="site_captcha"), "code must be one of"),
    ("schedule", _set("admin_check", code="runner_needs_login"), "code must be one of"),
    ("schedule", _set("mine", match={"text": "fuzzy"}), "match"),
    ("schedule", _set("mine", match={"other": "prefix"}), "match"),
    ("schedule", _set("mine", absent=True), "required or absent"),
    ("schedule", _set("mine", **{"from": "posts"}), "vars."),
    ("schedule", _set("mine", where={}), "where"),
    ("delete", _set("target", max_rows=0), "max_rows"),
    # verify: before the commit step, a non-pace step in between, a fill inside, not last, in a lookup
    ("schedule", lambda p: p["steps"].insert(5, p["steps"].pop(-1)), "verify"),
    ("schedule", lambda p: p["steps"].insert(-1, {"id": "x", "type": "extract", "fields": {"t": {"text": True}}}),
     "only pace steps"),
    ("schedule", lambda p: step(p, "verify")["steps"].append(
        {"id": "f", "type": "browser", "do": "fill", "target": {"css": "x"}, "value": "{input.text}"}), "re-reads"),
    ("schedule", lambda p: step(p, "verify")["steps"].append(
        {"id": "c", "type": "browser", "do": "click", "all": True, "target": {"css": "x"}}), "re-reads"),
    ("schedule", lambda p: p["steps"].append({"id": "after", "type": "pace"}), "last step"),
    ("schedule", lambda p: step(p, "verify").update(steps=[]), "verify"),
    ("list", lambda p: p["steps"].append({"id": "v", "type": "verify", "steps": [{"id": "r", "type": "pace"}]}),
     "commit step"),
    ("schedule", lambda p: p["steps"].insert(5, {"id": "alt", "type": "any_of", "alternatives": [
        [{"id": "v", "type": "verify", "steps": [{"id": "r", "type": "pace"}]}], [{"id": "z", "type": "pace"}]]}),
     "verify"),
    # upload, click all
    ("schedule", _set("attach", file={"url": "{input.image_url}", "kind": "video"}), "kind"),
    ("schedule", _set("attach", file={"url": "{input.image_url}", "kind": "image", "max_mb": 11}), "max_mb"),
    ("schedule", _set("attach", file={"url": "{input.image_url}", "max_mb": 2}), "max_mb"),
    ("list", _set("expand", max=61), "max"),
    ("list", _set("expand", all="yes"), "all"),
    ("schedule", _set("commit", all=True), "commit"),
    # datetime step and field
    ("schedule", _set("when", formats={"date": "MM/DD/YYYY at"}), "unknown token"),
    ("schedule", _set("when", formats={"iso": "YYYY"}), "format name"),
    ("schedule", _set("when", formats={}), "formats"),
    ("schedule", _set("when", **{"from": "2027-01-01"}), "from"),
    ("list", lambda p: step(p, "posts")["fields"]["scheduled_at"].update(datetime={"formats": []}), "datetime"),
    ("list", lambda p: step(p, "posts")["fields"]["scheduled_at"].update(
        datetime={"formats": FORMATS, "regex": "no group"}), "group"),
    ("list", lambda p: step(p, "posts")["fields"]["media"].update(kinds=[{"kind": "image"}]), "kinds"),
    ("list", lambda p: step(p, "posts")["fields"]["text"].update(drop_re="("), "drop_re"),
    # each max template, dry_run, evidence, inputs, outputs
    ("list", _set("posts", max="{input.page}"), "integer input"),
    ("list", _set("posts", max="{vars.n}"), "max"),
    ("schedule", lambda p: p.update(dry_run={"show": {"fields": {"t": {"text": True}}, "each": "li"}}), "dry_run"),
    ("schedule", lambda p: p.update(dry_run={"discard": [{"id": "f", "type": "browser", "do": "fill",
                                                          "target": {"css": "x"}, "value": "a"}]}), "discard"),
    ("schedule", lambda p: p.update(dry_run={"what": 1}), "dry_run"),
    ("schedule", lambda p: p.update(evidence={"scope": []}), "evidence"),
    ("schedule", lambda p: p.update(evidence={"scope": ["main"], "other": 1}), "evidence"),
    ("schedule", lambda p: p["inputs"]["scheduled_at"].update(datetime_window={"min_ahead_s": 10}), "datetime_window"),
    ("schedule", lambda p: p["inputs"].update(n={"type": "integer", "http_url": True}), "string inputs"),
    ("schedule", lambda p: p["inputs"]["text"].update(text_rules="yes"), "true or false"),
    ("list", lambda p: p["output"].update(c={"from": "vars.posts", "type": "counter"}), "count"),
]


@pytest.mark.parametrize("which,mutate,match", MALFORMED)
def test_malformed_forms_are_a_plan_error(which, mutate, match):
    p = {"list": list_plan, "schedule": schedule_plan, "delete": delete_plan}[which]()
    mutate(p)
    if match is None:
        # either refused by validate, or (when validation cannot tell) by local_write_problem
        try:
            ap.validate(p)
        except PlanError:
            return
        assert ap.local_write_problem(p) is not None or ap.local_problem(p) is not None
        return
    with pytest.raises(PlanError, match=match):
        ap.validate(p)


def test_a_type_value_may_use_a_datetime_step_and_20_literal_characters():
    p = schedule_plan()
    step(p, "date")["value"] = "{vars.when.date} " + "x" * 17      # MM/DD/YYYY adds 2 literal characters: 20
    assert ap.validate(p)
    assert ap.local_write_problem(p) is None
    step(p, "date")["value"] = "{vars.when.date} " + "x" * 18
    with pytest.raises(PlanError, match="21 characters of literal text"):
        ap.validate(p)


def test_literal_text_of_a_typed_datetime_format_counts_toward_the_cap():
    p = schedule_plan()
    step(p, "when")["formats"]["date"] = "MM/DD/YYYY [" + "x" * 60 + "]"
    with pytest.raises(PlanError, match=r"step date: type value has 63 characters of literal text \(at most 20\)"):
        ap.validate(p)
    p = schedule_plan()
    step(p, "when")["formats"]["long"] = "[" + "y" * 90 + "]"          # not typed: only a typed format counts
    assert ap.validate(p) and ap.local_write_problem(p) is None
    p = schedule_plan()
    step(p, "when")["formats"]["date"] = "[on] MM/DD/YYYY"            # "on", " ", "/", "/": 5
    step(p, "date")["value"] = "{vars.when.date}" + "z" * 15            # 20 in all
    assert ap.validate(p)
    step(p, "date")["value"] = "{vars.when.date}" + "z" * 16
    assert "21 characters of literal text" in ap.local_write_problem(p)
    assert ap._when.literal_chars("ddd, MMM D [at] h:mm A") == 9 and ap._when.literal_chars("YYYYMMDD") == 0


@pytest.mark.parametrize("src", ["{vars.page_info.name}", "{input.scheduled_at} UTC", "{today}T12:00:00Z",
                                 "{input.scheduled_at}{input.text}", "{input.nope}"])
def test_a_typed_datetime_reads_exactly_one_input_placeholder(src):
    p = schedule_plan()
    step(p, "when")["from"] = src
    with pytest.raises(PlanError, match="a typed time comes from exactly one {input.<name>}"):
        ap.validate(p)
    assert "exactly one {input.<name>}" in ap.local_write_problem(p)


def test_an_untyped_datetime_step_may_read_any_template():
    p = list_plan()
    p["steps"].insert(4, {"id": "today", "type": "datetime", "from": "{today}T12:00:00+05:30",
                          "formats": {"date": "YYYY-MM-DD"}})
    assert ap.validate(p) and ap.local_problem(p) is None


def _after(p, sid, new_step):
    i = next(k for k, st in enumerate(p["steps"]) if st.get("id") == sid)
    p["steps"].insert(i + 1, new_step)


STEAL = {"type": "extract", "fields": {"date": {"css": "h1"}, "time": {"css": "h2"}}}


def _steal_extract_into(p):
    _after(p, "when", {"id": "steal", "into": "when", **STEAL})


def _steal_extract_each_into(p):
    _after(p, "when", {"id": "steal", "into": "when", "each": "li", **STEAL})


def _steal_pick_into(p):
    _after(p, "page_info", {"id": "rows", "each": "li", **STEAL})
    _after(p, "when", {"id": "steal", "type": "pick", "into": "when", "from": "vars.rows", "where": {"date": "x"}})


def _steal_nested_same_id(p):
    _after(p, "when", {"id": "maybe", "type": "any_of", "alternatives": [[{"id": "when", **STEAL}],
                                                                         [{"type": "pace"}]]})


def _steal_nested_datetime_same_id(p):
    _after(p, "when", {"id": "maybe", "type": "any_of", "alternatives": [
        [{"id": "when", "type": "datetime", "from": "{vars.page_info.name}", "formats": {"date": "MM/DD/YYYY"}}],
        [{"type": "pace"}]]})


def _steal_unnamed_nested(p):
    # an unnamed nested extract runs as vars["maybe.0.0"]; a dotted datetime id is never typable (vars.<id> is one
    # name), so this is refused by the type rule itself
    step(p, "when")["id"] = "maybe.0.0"
    for sid in ("date", "time"):
        step(p, sid)["value"] = step(p, sid)["value"].replace("vars.when.", "vars.maybe.0.0.")
    _after(p, "maybe.0.0", {"id": "maybe", "type": "any_of", "alternatives": [[dict(STEAL)], [{"type": "pace"}]]})


def _steal_in_verify(p):
    step(p, "verify")["steps"].insert(0, {"id": "steal", "into": "when", **STEAL})


def _steal_verify_same_id(p):
    step(p, "verify")["steps"].insert(0, {"id": "when", **STEAL})


@pytest.mark.parametrize("mutate", [_steal_extract_into, _steal_extract_each_into, _steal_pick_into,
                                    _steal_nested_same_id, _steal_nested_datetime_same_id, _steal_unnamed_nested,
                                    _steal_in_verify, _steal_verify_same_id])
def test_no_other_step_writes_the_var_of_a_typed_datetime(mutate):
    """P5.3: `{vars.when.date}` types the input's time only if no other step can write vars.when (A re-audit)."""
    p = schedule_plan()
    assert ap.validate(p) and ap.local_write_problem(p) is None
    mutate(p)
    with pytest.raises(PlanError, match="never from the page"):
        ap.validate(p)
    assert "never from the page" in ap.local_write_problem(p)


@pytest.mark.parametrize("mutate", [_steal_extract_into, _steal_pick_into, _steal_nested_same_id, _steal_in_verify])
def test_the_shipped_schedule_post_refuses_a_step_writing_its_typed_datetime(mutate):
    p = copy.deepcopy(site_plans.load("linkedin-com", "schedule_post"))
    assert ap.local_write_problem(p) is None
    mutate(p)
    with pytest.raises(PlanError, match="never from the page"):
        ap.validate(p)
    assert "never from the page" in ap.local_write_problem(p)


def test_a_step_may_write_the_var_of_an_untyped_datetime_or_another_name():
    p = schedule_plan()
    _after(p, "when", {"id": "other", "into": "elsewhere", **STEAL})
    assert ap.validate(p) and ap.local_write_problem(p) is None
    q = list_plan()
    q["steps"].insert(4, {"id": "today", "type": "datetime", "from": "{input.max_posts}", "formats": {"d": "YYYY"}})
    q["steps"].insert(5, {"id": "again", "into": "today", **STEAL})   # nothing types vars.today
    assert ap.validate(q)


@pytest.mark.parametrize("action,write", [("list_admin_pages", False), ("list_scheduled_posts", False),
                                          ("schedule_post", True), ("delete_scheduled_post", True)])
def test_the_shipped_page_plans_still_run_locally_at_level_3(action, write):
    p = site_plans.load("linkedin-com", action)
    assert ap.validate(copy.deepcopy(p)) and ap.plan_level(p) == 3
    assert (ap.local_write_problem(p) if write else ap.local_problem(p)) is None


# ------------------------------------------------------------------ local_write_problem, row by row (P5.4)

def _drop_session(p):
    p["steps"] = [s for s in p["steps"] if s["type"] != "session"]


def _second_upload(p):
    p["steps"].insert(9, {"id": "attach2", "type": "browser", "do": "upload", "target": {"css": "input[type=file]"},
                          "file": {"url": "{input.image_url}", "kind": "image"}})


def _upload_without_kind(p):
    step(p, "attach")["file"] = {"url": "{input.image_url}"}


def _commit_on_press(p):
    c = step(p, "commit")
    c.update(do="press", key="Enter")


def _extract_after_commit(p):
    p["steps"].pop()                                    # no verify
    p["steps"].append({"id": "ack", "type": "extract", "fields": {"t": {"text": True}}})


def _press_in_discard_is_fine_fill_is_not(p):
    p["dry_run"]["discard"].append({"id": "x", "type": "browser", "do": "press", "key": "Tab"})


@pytest.mark.parametrize("mutate,match", [
    (lambda p: p.update(mode="lookup"), "not a write plan"),
    (lambda p: p.update(kind="list"), "not an action plan"),
    (lambda p: step(p, "commit").pop("commit"), "does not validate"),
    (lambda p: p["steps"].insert(3, {"id": "cap", "type": "captcha", "uses_ai": True, "image": {"css": "img"},
                                     "into": {"css": "input"}, "submit": [{"type": "browser", "do": "press",
                                                                           "key": "Enter"}],
                                     "success": {"visible": {"css": "main"}}}), "captcha"),
    (lambda p: p.update(auth={"required": True, "fields": ["password"]}), "credentials"),
    (lambda p: p.pop("safety"), "safety"),
    (lambda p: p.pop("pace"), "pace"),
    (lambda p: p.update(verify={"action": "list_scheduled_posts", "input": {}}), "verifies inside its own run"),
    (_commit_on_press, "commit step must be a click"),
    (lambda p: step(p, "commit").pop("target"), None),
    (_extract_after_commit, "only pace steps and then its verify step"),
    (_second_upload, "more than one upload"),
    (_upload_without_kind, "kind"),
    (_drop_session, "session"),
    (lambda p: step(p, "session").pop("logged_in"), None),
])
def test_local_write_problem_row_by_row(mutate, match):
    p = schedule_plan()
    mutate(p)
    problem = ap.local_write_problem(p)
    assert problem is not None
    if match:
        assert match in problem


def test_local_write_problem_accepts_a_commit_with_when_and_no_verify_and_a_press_in_discard():
    p = delete_plan()
    assert ap.local_write_problem(p) is None
    q = schedule_plan()
    _press_in_discard_is_fine_fill_is_not(q)
    assert ap.local_write_problem(q) is None
    r = schedule_plan()
    r["steps"].pop()                                    # pace after the commit, no verify: allowed
    assert ap.local_write_problem(r) is None


def test_local_write_problem_refuses_a_type_in_discard_and_an_ai_step():
    p = schedule_plan()
    p["dry_run"]["discard"].append({"id": "t", "type": "browser", "do": "type", "target": {"css": "x"},
                                    "value": "{input.text}"})
    assert ap.local_write_problem(p) is not None


def test_smartone_report_issue_is_still_a_cloud_write():
    report = site_plans.load("smartoneblr-com", "report_issue")
    assert ap.validate(report)
    assert ap.local_write_problem(report) is not None       # a captcha, auth, a plan-level verify
    assert ap.cloud_problem(report) is None


# ------------------------------------------------------------------ local_problem / cloud_problem

def test_local_problem_refuses_type_verify_and_dry_run_and_keeps_its_write_message():
    p = lookup_base()
    p["steps"].append({"id": "t", "type": "browser", "do": "type", "target": {"css": "input"},
                       "value": "{input.page}"})
    assert ap.local_problem(p) == "it has a type step (a read never types)"
    q = lookup_base()
    q["dry_run"] = {"discard": []}
    assert "dry_run" in ap.local_problem(q)
    r = lookup_base()
    r["steps"].append({"id": "v", "type": "verify", "steps": [{"id": "p", "type": "pace", "min_ms": 500,
                                                               "max_ms": 600}]})
    assert "verify" in ap.local_problem(r)
    assert ap.local_problem(site_plans.load("smartoneblr-com", "track_issue")) is None      # fill is still fine
    assert "write" in ap.local_problem(site_plans.load("smartoneblr-com", "report_issue"))
    assert "write" in ap.local_problem(schedule_plan())


@pytest.mark.parametrize("add", [
    lambda p: p["steps"].insert(1, {"id": "t", "type": "browser", "do": "type", "target": {"css": "textarea"},
                                    "value": "{input.text}"}),
    lambda p: p["steps"].insert(1, {"id": "u", "type": "browser", "do": "upload", "target": {"css": "input"},
                                    "file": {"url": "https://img.example/a.png", "kind": "image"}}),
    lambda p: p["steps"].append({"id": "v", "type": "verify", "steps": [{"id": "r", "type": "pace", "min_ms": 500,
                                                                         "max_ms": 600}]}),
    lambda p: p.update(dry_run={"discard": [{"id": "e", "type": "browser", "do": "press", "key": "Escape"}]}),
])
def test_cloud_problem_refuses_the_local_only_steps(add):
    p = write_base()
    assert ap.cloud_problem(p) is None
    add(p)
    assert ap.validate(p)
    assert ap.cloud_problem(p) == "it uses steps that run only on a local runner"


def test_cloud_problem_keeps_its_collect_message():
    p = lookup_base()
    p["steps"].append({"id": "c", "type": "collect", "collector": "x"})
    assert ap.cloud_problem(p) == "it has a collect step (local runners only)"


# ------------------------------------------------------------------ plan_level 3

LEVEL3_LOOKUP = [
    lambda p: p["steps"].append({"id": "t", "type": "datetime", "from": "{input.page}", "formats": {"d": "YYYY"}}),
    lambda p: p["steps"].append({"id": "k", "type": "pick", "from": "vars.rows", "where": {"t": "{input.page}"}}),
    lambda p: p["steps"].append({"id": "a", "type": "browser", "do": "click", "all": True, "target": {"css": "b"}}),
    lambda p: p["steps"].append({"id": "e", "type": "expect", "code": "not_page_admin", "visible": {"css": "m"}}),
    lambda p: step(p, "rows").update(max="{input.n}"),
    lambda p: step(p, "rows")["fields"].update(d={"datetime": {"formats": ["MMM D"]}}),
    lambda p: step(p, "rows")["fields"].update(k={"kinds": [{"kind": "img", "css": "img"}], "default": "none"}),
    lambda p: step(p, "rows")["fields"]["t"].update(drop_re="x$"),
    lambda p: p.update(evidence={"scope": ["main"]}),
    lambda p: p["output"]["rows"].update(default=[]),
    lambda p: p["output"].update(n={"from": "vars.rows", "type": "count"}),
    lambda p: p["output"].update(o={"object": {"n": {"from": "vars.rows", "type": "count"}}}),
    lambda p: p["inputs"].update(at={"type": "string", "datetime_window": dict(WINDOW)}),
    lambda p: p["inputs"].update(u={"type": "string", "http_url": True}),
    lambda p: p["inputs"]["page"].update(text_rules=True),
]
LEVEL3_WRITE = [
    lambda p: p["steps"].insert(1, {"id": "t", "type": "browser", "do": "type", "target": {"css": "textarea"},
                                    "value": "{input.text}"}),
    lambda p: p["steps"].insert(1, {"id": "u", "type": "browser", "do": "upload", "target": {"css": "input"},
                                    "file": {"url": "https://img.example/a.png", "kind": "image"}}),
    lambda p: p["steps"].append({"id": "v", "type": "verify", "steps": [{"id": "r", "type": "pace", "min_ms": 500,
                                                                         "max_ms": 600}]}),
    lambda p: p.update(dry_run={"show": {"fields": {"t": {"css": "textarea"}}}}),
]


@pytest.mark.parametrize("add", LEVEL3_LOOKUP)
def test_plan_level_3_for_each_lookup_addition_alone(add):
    p = lookup_base()
    assert ap.plan_level(p) == 1
    add(p)
    assert ap.validate(p)
    assert ap.plan_level(p) == 3


@pytest.mark.parametrize("add", LEVEL3_WRITE)
def test_plan_level_3_for_each_write_addition_alone(add):
    p = write_base()
    assert ap.plan_level(p) == 1
    add(p)
    assert ap.validate(p)
    assert ap.plan_level(p) == 3


@pytest.mark.parametrize("add", [
    lambda p: step(p, "rows")["fields"].update(h={"css": "a", "attr": "href", "regex": "/c/(\\d+)"}),
    lambda p: p["steps"].append({"id": "pg", "type": "extract", "fields": {"u": {"page": "url", "regex": "(\\d+)"}}}),
])
def test_regex_beside_css_or_page_does_not_by_itself_make_level_3(add):
    p = lookup_base()
    add(p)
    assert ap.validate(p) and ap.plan_level(p) < 3


@pytest.mark.parametrize("action", ["read_profile", "read_company", "search_people", "search_posts",
                                    "recent_activity", "company_page_text"])
def test_plan_level_2_for_every_phase3_plan(action):
    assert ap.plan_level(site_plans.load("linkedin-com", action)) == 2


@pytest.mark.parametrize("action", ["track_issue", "report_issue"])
def test_plan_level_1_for_the_smartone_plans(action):
    assert ap.plan_level(site_plans.load("smartoneblr-com", action)) == 1


# ------------------------------------------------------------------ check_inputs (P5.2, P5.3)

NOW = datetime(2027, 1, 5, 10, 1, tzinfo=timezone.utc)


def future(days: int = 10) -> str:
    """A time `days` ahead of the real clock, on a quarter hour, canonical UTC."""
    from datetime import timedelta
    t = (datetime.now(timezone.utc) + timedelta(days=days)).replace(second=0, microsecond=0)
    return t.replace(minute=t.minute - t.minute % 15).strftime("%Y-%m-%dT%H:%M:00Z")


def _inputs(**over):
    base = {"page": "smalltech", "text": "Hello", "scheduled_at": "2027-01-06T10:00:00+05:30"}
    base.update(over)
    return base


def test_check_inputs_datetime_window_canonical_and_refusals():
    p = schedule_plan()
    out, _ = ap.check_inputs(p, _inputs(), None, now=NOW)
    assert out["scheduled_at"] == "2027-01-06T04:30:00Z"
    for value, msg in [("2027-01-05T11:00:00Z", "scheduled_at must be at least 60 minutes ahead"),
                       ("2027-04-06T10:00:00Z", "scheduled_at must be at most 90 days ahead"),
                       ("2027-01-06T10:07:00Z", "scheduled_at must be on a quarter hour (:00, :15, :30, :45)"),
                       ("2027-01-06T10:00:00", "scheduled_at: invalid value: give an offset"),
                       ("next week", "scheduled_at: invalid value")]:
        with pytest.raises(PlanError) as ei:
            ap.check_inputs(p, _inputs(scheduled_at=value), None, now=NOW)
        assert msg in str(ei.value)
        assert str(ei.value).startswith("invalid input: ")


def test_check_inputs_grace_lowers_the_bound_and_now_defaults_to_the_clock():
    p = schedule_plan()
    now = datetime(2027, 1, 5, 10, 14, tzinfo=timezone.utc)
    with pytest.raises(PlanError, match="at least 60 minutes"):
        ap.check_inputs(p, _inputs(scheduled_at="2027-01-05T11:00:00Z"), None, now=now)
    out, _ = ap.check_inputs(p, _inputs(scheduled_at="2027-01-05T11:00:00Z"), None, now=now, grace_s=900)
    assert out["scheduled_at"] == "2027-01-05T11:00:00Z"
    with pytest.raises(PlanError, match="at least 60 minutes"):        # now = the real clock: 2027 is ... the past?
        ap.check_inputs(p, _inputs(scheduled_at=datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:00:00Z")), None)


def test_check_inputs_canonical_output_passes_again():
    p = schedule_plan()
    out, _ = ap.check_inputs(p, _inputs(link="HTTPS://Example.COM:8443/a?b=1#frag"), None, now=NOW)
    again, _ = ap.check_inputs(p, out, None, now=NOW)
    assert again == out


def test_check_inputs_http_url():
    p = schedule_plan()
    out, _ = ap.check_inputs(p, _inputs(link="HTTPS://Example.COM:8443/a?b=1#frag"), None, now=NOW)
    assert out["link"] == "https://example.com:8443/a?b=1"
    out, _ = ap.check_inputs(p, _inputs(link="https://example.com"), None, now=NOW)
    assert out["link"] == "https://example.com/"
    for bad in ("ftp://example.com/x", "https://user:pw@example.com/", "https://exa mple.com/",
                "https://example.com\\@evil/", "https://example.com:99999/", "javascript:alert(1)",
                "https://example.com/" + "a" * 2100):
        with pytest.raises(PlanError, match="link: "):
            ap.check_inputs(p, _inputs(link=bad), None, now=NOW)
    out, _ = ap.check_inputs(p, _inputs(), None, now=NOW)
    assert "link" not in out                                           # optional and left out


def test_check_inputs_text_rules():
    p = schedule_plan()
    out, _ = ap.check_inputs(p, _inputs(text="line one\r\nline two\rthree\ttabbed"), None, now=NOW)
    assert out["text"] == "line one\nline two\nthree\ttabbed"
    for bad in ("evil \u202e txt", "bell \x07 here", "iso \u2066x\u2069", "c1 \x85 char", "nul \x00"):
        with pytest.raises(PlanError, match="text: invalid value"):
            ap.check_inputs(p, _inputs(text=bad), None, now=NOW)
    with pytest.raises(PlanError, match="text: too long"):
        ap.check_inputs(p, _inputs(text="x" * 3001), None, now=NOW)
    assert ap.check_inputs(p, _inputs(text="x" * 3000), None, now=NOW)[0]["text"] == "x" * 3000
    with pytest.raises(PlanError, match="text: required"):
        ap.check_inputs(p, _inputs(text=" \r\n\t "), None, now=NOW)
    out, _ = ap.check_inputs(p, _inputs(text="@Mention Person and #tag 🚀"), None, now=NOW)
    assert out["text"] == "@Mention Person and #tag 🚀"


def test_check_inputs_page_slug_id_and_admin_url():
    p = schedule_plan()
    for given, want in [("smalltech", "smalltech"), ("12345678", "12345678"),
                        ("https://www.linkedin.com/company/12345678/admin/dashboard/", "12345678")]:
        assert ap.check_inputs(p, _inputs(page=given), None, now=NOW)[0]["page"] == want


# ------------------------------------------------------------------ outputs and schemas

def test_output_default_and_count():
    spec = list_plan()["output"]
    ctx = {"vars": {"page_info": {"page_id": "90001", "name": "SmallTech"}}}
    out = ap.build_output(spec, ctx)
    assert out["posts"] == [] and out["count"] == 0
    ctx["vars"]["posts"] = [{"post_id": "a"}, {"post_id": "b"}]
    out = ap.build_output(spec, ctx)
    assert out["count"] == 2 and len(out["posts"]) == 2
    assert ap.lenient_output({"n": {"from": "vars.none", "type": "count"}}, ctx) == {"n": 0}
    assert ap.build_output({"x": {"from": "vars.none", "default": "none"}}, ctx) == {"x": "none"}


def test_schemas_of_the_new_inputs_and_outputs():
    ins, outs = ap.schemas(list_plan())
    assert outs["properties"]["count"] == {"type": "integer"}
    assert outs["properties"]["posts"]["type"] == "array"
    ins, _ = ap.schemas(schedule_plan())
    props = ins["properties"]["input"]["properties"]
    assert props["scheduled_at"]["format"] == "date-time"
    assert props["link"]["format"] == "uri"


# ------------------------------------------------------------------ write_summary (P5.13)

def test_write_summary_of_a_small_write_plan():
    s = ap.write_summary(schedule_plan())
    assert set(s) == {"commit", "types", "attach", "verify", "dry_run"}
    assert s["commit"]["step"] == "commit"
    assert s["commit"]["describe"] == 'clicks button "Schedule"' and 'button "Schedule"' == s["commit"]["target"]
    assert [t["step"] for t in s["types"]] == ["type_text", "type_link", "date", "time"]
    assert [t["target"] for t in s["types"]] == ["css [contenteditable='true'][role='textbox']"] * 2 + [
        'field labelled "Date"', 'field labelled "Time"']
    assert s["types"][0]["inputs"] == ["text"] and s["types"][1]["inputs"] == ["link"]
    assert s["types"][2]["inputs"] == []                    # from the datetime step
    assert s["attach"] == [{"step": "attach", "kind": "image", "inputs": ["image_url"], "max_mb": 5}]
    assert s["verify"]["step"] == "verify" and any("mine: pick" in x for x in s["verify"]["steps"])
    assert s["dry_run"] == {"show": ["text"], "discard": [s["dry_run"]["discard"][0], s["dry_run"]["discard"][1]]}
    assert s["dry_run"]["discard"][0].startswith("esc: press")
    w = ap.write_summary(write_base())
    assert w["types"] == [] and w["attach"] == [] and w["verify"] is None and w["dry_run"] is None
    assert w["commit"]["target"] == "css #go"


def test_target_phrase_prefers_role_then_text_then_label_and_css_last():
    assert ap.target_phrase([{"css": "button.x"}, {"label": "Go"}, {"text": "Go now"},
                             {"role": "button", "name": "Schedule"}]) == 'button "Schedule"'
    assert ap.target_phrase([{"css": "a"}, {"label": "Date"}, {"text": "Pick a date"}]) == 'text "Pick a date"'
    assert ap.target_phrase([{"css": "input"}, {"label": "Date"}]) == 'field labelled "Date"'
    assert ap.target_phrase({"css": "#go"}) == "css #go"
    assert ap.target_phrase({"any": [{"css": "b"}, {"role": "link", "name": "Home"}]}) == 'link "Home"'
    assert ap.target_phrase(None) == "(no target)"


def test_long_names_and_selectors_are_ellipsized_at_a_word_boundary():
    long_css = "div[data-testid*='schedule'] " * 5
    got = ap.target_phrase({"css": long_css})
    assert got.endswith("…") and len(got) <= len("css ") + ap.PHRASE_MAX
    assert got[:-1].rstrip() + " " in "css " + " ".join(long_css.split()) + " "      # whole tokens only
    name = "Schedule this post for the company page on the chosen day and time please"
    got = ap.target_phrase({"role": "button", "name": name})
    assert got.startswith('button "Schedule this post') and got.endswith('…"') and "  " not in got
    assert ap._clip("x" * 100).endswith("…") and len(ap._clip("x" * 100)) == ap.PHRASE_MAX     # one long token
    assert ap._clip("a b c") == "a b c"


def test_commit_words_read_like_a_person_and_carry_the_note():
    st = {"id": "commit", "type": "browser", "do": "click", "commit": True, "note": "Scheduling the post",
          "target": [{"css": "button[data-testid*='schedule'][data-testid*='submit']"},
                     {"role": "button", "name": "Schedule", "exact": True}]}
    assert ap.commit_words(st) == 'clicks button "Schedule" (Scheduling the post)'
    assert ap.describe_step(st) == 'commit: click button "Schedule" · COMMIT'
    assert ap.commit_words({"type": "browser", "do": "press", "key": "Enter"}) == "presses"


def test_write_summary_lines_of_the_shipped_linkedin_writes():
    s = ap.write_summary(site_plans.load("linkedin-com", "schedule_post"))
    assert s["commit"]["describe"].startswith('clicks button "Schedule"')
    assert "{" not in s["commit"]["describe"] and "css" not in s["commit"]["describe"]
    assert 'field labelled "Date"' in [t["target"] for t in s["types"]]
    d = ap.write_summary(site_plans.load("linkedin-com", "delete_scheduled_post"))
    assert d["commit"]["describe"].startswith('clicks button "Delete"')
    for line in [s["commit"]["describe"], d["commit"]["describe"]] + [t["target"] for t in s["types"]]:
        assert len(line) <= 2 * ap.PHRASE_MAX + 20 and '[{"' not in line


def test_describe_lines_for_the_new_steps():
    lines = ap.describe(schedule_plan())
    assert any(x.startswith("when: datetime from {input.scheduled_at}") for x in lines)
    assert any(x.startswith("type_text: type '{input.text}'") for x in lines)
    assert any(x.startswith("verify: verify (4 step(s)") for x in lines)
    assert any(x.startswith("expand: click all") for x in ap.describe(list_plan()))


# ------------------------------------------------------------------ the runner's new keyword arguments

def test_runner_kwargs_and_defaults():
    r = ap.ActionRunner(schedule_plan(), _inputs(scheduled_at=future()), site=SITE)
    assert r.dry_run is False and r.committed_click is False and r.capture is None and r.on_failure is None
    assert r.local_tz is not None
    r2 = ap.ActionRunner(delete_plan(), {"page": "xy", "post_id": "urn:li:share:7"}, site=SITE, dry_run=True,
                         local_tz="Asia/Kolkata", on_failure=lambda page, sid, code: {"code": code})
    assert r2.dry_run is True and r2.local_tz == ZoneInfo("Asia/Kolkata")
    with pytest.raises(PlanError, match="time zone"):
        ap.ActionRunner(delete_plan(), {"page": "xy", "post_id": "p"}, site=SITE, local_tz="Nowhere/City")


def test_runner_checks_the_window_with_the_runner_grace():
    now = datetime.now(timezone.utc)
    from datetime import timedelta
    ahead = (now + timedelta(minutes=50)).replace(second=0, microsecond=0)
    ahead = ahead.replace(minute=ahead.minute - ahead.minute % 15)
    while (ahead - now).total_seconds() < 46 * 60:
        ahead += timedelta(minutes=15)
    if (ahead - now).total_seconds() < 3600:                 # under the server's bound, inside the runner's grace
        assert ap.ActionRunner(schedule_plan(), _inputs(scheduled_at=ahead.strftime("%Y-%m-%dT%H:%M:00Z")), site=SITE)
    past = (now - timedelta(hours=2)).strftime("%Y-%m-%dT%H:00:00Z")
    with pytest.raises(PlanError, match="at least 45 minutes"):
        ap.ActionRunner(schedule_plan(), _inputs(scheduled_at=past), site=SITE)
    assert ap.WINDOW_GRACE_S == 900
    assert ap.PLAN_STOP_CODES == ("not_page_admin", "identity_mismatch")


# ------------------------------------------------------------------ pick and datetime without a page

def _runner_with(vars_: dict, input_: dict | None = None) -> ap.ActionRunner:
    r = ap.ActionRunner(delete_plan(), input_ or {"page": "xy", "post_id": "urn:li:share:7"}, site=SITE,
                        local_tz="Asia/Kolkata")
    r.ctx["vars"].update(copy.deepcopy(vars_))
    r.page = None
    return r


ROWS = [{"post_id": "urn:li:share:1", "text": "Our   NEW product\nlaunches today with a long description",
         "scheduled_at": "2027-01-06T10:00:00+05:30"},
        {"post_id": "urn:li:share:2", "text": "short", "scheduled_at": None}]


def test_pick_equals_prefix_same_minute():
    r = _runner_with({"posts": ROWS})
    r._pick({"id": "p", "type": "pick", "from": "vars.posts", "where": {"post_id": "URN:LI:SHARE:2"}}, "p")
    assert r.ctx["vars"]["p"] == {"found": True, "absent": False, "row": ROWS[1]}
    r._pick({"id": "q", "type": "pick", "from": "vars.posts", "match": {"text": "prefix", "scheduled_at": "same_minute"},
             "where": {"text": "our new product launches today with a long description and more words",
                       "scheduled_at": "2027-01-06T04:30:00Z"}}, "q")
    assert r.ctx["vars"]["q"]["found"] and r.ctx["vars"]["q"]["row"]["post_id"] == "urn:li:share:1"
    # same text, another minute: not found
    r._pick({"id": "x", "type": "pick", "from": "vars.posts", "match": {"text": "prefix", "scheduled_at": "same_minute"},
             "where": {"text": "Our NEW product", "scheduled_at": "2027-01-06T04:31:00Z"}}, "x")
    assert r.ctx["vars"]["x"] == {"found": False, "absent": True, "row": None}


def test_pick_prefix_needs_twenty_characters_or_the_whole_value():
    m = ap.ActionRunner._pick_match
    assert m("prefix", "short", "short and then some more")              # the whole template value agrees
    assert not m("prefix", "short text that differs here", "short text that differs THERE")
    assert m("prefix", "abcdefghijklmnopqrstuvwxyz", "abcdefghijklmnopqrstu")   # 21 chars agree, >= 20
    assert not m("prefix", "abcdefghijklmnopqrstuvwxyz", "abcdefghijklmnop")    # only 16: below 20
    assert not m("same_minute", "2027-01-06T04:30:00Z", "not a time")
    assert not m("equals", "x", None)


def test_pick_required_absent_max_rows_and_code():
    r = _runner_with({"posts": ROWS})
    with pytest.raises(PlanError, match="is not in the scheduled list"):
        r._pick({"id": "m", "type": "pick", "from": "vars.posts", "required": True, "where": {"post_id": "nope"},
                 "message": "the post was submitted but is not in the scheduled list"}, "m")
    with pytest.raises(PlanError, match="still listed"):
        r._pick({"id": "g", "type": "pick", "from": "vars.posts", "absent": True, "where": {"post_id": "urn:li:share:1"},
                 "message": "the delete was submitted but the post is still listed"}, "g")
    with pytest.raises(PlanError, match="the list was cut at 2 rows: cannot tell whether it is there"):
        r._pick({"id": "t", "type": "pick", "from": "vars.posts", "max_rows": 2, "where": {"post_id": "nope"}}, "t")
    r._pick({"id": "t", "type": "pick", "from": "vars.posts", "max_rows": 3, "where": {"post_id": "nope"}}, "t")
    assert r.ctx["vars"]["t"]["absent"] is True
    with pytest.raises(ap.LocalStop) as ei:
        r._pick({"id": "c", "type": "pick", "from": "vars.posts", "required": True, "code": "identity_mismatch",
                 "where": {"post_id": "nope"}, "message": "not the page"}, "c")
    assert ei.value.code == "identity_mismatch" and ei.value.step == "c"
    r._pick({"id": "e", "type": "pick", "from": "vars.missing", "where": {"post_id": "x"}}, "e")
    assert r.ctx["vars"]["e"]["absent"] is True                         # a list that was never read is empty
    r.ctx["vars"]["bad"] = "text"
    with pytest.raises(PlanError, match="not a list"):
        r._pick({"id": "b", "type": "pick", "from": "vars.bad", "where": {"post_id": "x"}}, "b")


@pytest.mark.parametrize("tz,date,time_,offset", [("Asia/Kolkata", "01/06/2027", "10:00 AM", "+05:30"),
                                                  ("America/New_York", "01/05/2027", "11:30 PM", "-05:00")])
def test_datetime_step_in_the_runner_zone(tz, date, time_, offset):
    r = ap.ActionRunner(schedule_plan(), _inputs(scheduled_at=future()), site=SITE, local_tz=tz)
    r.ctx["input"]["scheduled_at"] = "2027-01-06T04:30:00Z"
    r._datetime_step({"id": "when", "type": "datetime", "from": "{input.scheduled_at}",
                      "formats": {"date": "MM/DD/YYYY", "time": "h:mm A"}}, "when")
    v = r.ctx["vars"]["when"]
    assert v["date"] == date and v["time"] == time_ and v["offset"] == offset
    assert v["utc"] == "2027-01-06T04:30:00Z" and v["iso"].endswith(offset)
    r.ctx["input"]["scheduled_at"] = "2027-01-06T04:30:00"
    with pytest.raises(PlanError, match="offset"):
        r._datetime_step({"id": "w", "type": "datetime", "from": "{input.scheduled_at}", "formats": {"d": "D"}}, "w")


# ------------------------------------------------------------------ images (P5.3, A88)

PNG = (b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR\x00\x00\x00\x01\x00\x00\x00\x01\x08\x06\x00\x00\x00\x1f\x15\xc4\x89"
       b"\x00\x00\x00\rIDATx\x9cc\xf8\x0f\x00\x00\x01\x01\x00\x05\x18\xd8N\x00\x00\x00\x00IEND\xaeB`\x82")


def test_sniff_and_check_image_file(tmp_path):
    assert ap.sniff_image(PNG) == "image/png"
    assert ap.sniff_image(b"\xff\xd8\xff\xe0rest") == "image/jpeg"
    assert ap.sniff_image(b"GIF89a....") == "image/gif"
    assert ap.sniff_image(b"RIFF\x00\x00\x00\x00WEBPVP8 ") == "image/webp"
    assert ap.sniff_image(b"<html>") is None
    good = tmp_path / "a.png"
    good.write_bytes(PNG)
    assert ap.check_image_file(str(good), "image/png", 1024 * 1024) == "image/png"
    assert ap.check_image_file(str(good), None, 1024 * 1024) == "image/png"
    with pytest.raises(PlanError, match="the image could not be used: it is served as text/plain"):
        ap.check_image_file(str(good), "text/plain", 1024 * 1024)
    with pytest.raises(PlanError, match="served as image/jpeg but its bytes are image/png"):
        ap.check_image_file(str(good), "image/jpeg", 1024 * 1024)
    fake = tmp_path / "fake.png"
    fake.write_bytes(b"<html><body>not an image</body></html>")
    with pytest.raises(PlanError, match="its bytes are not a JPEG"):
        ap.check_image_file(str(fake), "image/png", 1024 * 1024)
    with pytest.raises(PlanError, match="larger than 1 MB"):
        big = tmp_path / "big.png"
        big.write_bytes(PNG + b"\x00" * (1024 * 1024))
        ap.check_image_file(str(big), "image/png", 1024 * 1024)


class Assets:
    """A local image server: /test.png, /not-image.txt, /fake.png, /big.png, /hop (a redirect that sets a
    cookie), /cookie (answers 400 when a cookie came)."""

    def __init__(self):
        self.seen: list[dict] = []
        srv = self

        class H(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def do_GET(self):  # noqa: N802
                srv.seen.append({"path": self.path, "cookie": self.headers.get("Cookie"),
                                 "auth": self.headers.get("Authorization")})
                if self.path == "/hop":
                    self.send_response(302)
                    self.send_header("Location", "/cookie")
                    self.send_header("Set-Cookie", "sid=planted; Path=/")
                    self.end_headers()
                    return
                if self.path == "/away":
                    self.send_response(302)
                    self.send_header("Location", "http://10.0.0.1/x.png")
                    self.end_headers()
                    return
                ctype, body = {"/test.png": ("image/png", PNG), "/cookie": ("image/png", PNG),
                               "/not-image.txt": ("text/plain", b"hello"),
                               "/fake.png": ("image/png", b"<html>nope</html>"),
                               "/big.png": ("image/png", PNG + b"\x00" * (6 * 1024 * 1024))}.get(
                    self.path, ("text/html", b"missing"))
                status = 200 if self.path != "/missing" else 404
                if self.path == "/cookie" and self.headers.get("Cookie"):
                    status = 400
                self.send_response(status)
                self.send_header("Content-Type", ctype)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), H)
        self.base = f"http://127.0.0.1:{self.httpd.server_address[1]}"
        threading.Thread(target=self.httpd.serve_forever, daemon=True).start()

    def close(self):
        self.httpd.shutdown()
        self.httpd.server_close()


@pytest.fixture
def assets():
    a = Assets()
    yield a
    a.close()


def _only_local(url: str) -> bool:
    return url.startswith("http://127.0.0.1:")


def test_download_image_accepts_a_png_and_sends_no_cookie(assets, tmp_path):
    tmp_path = tmp_path / "dl"
    tmp_path.mkdir()
    path, ctype = ap.download_image(assets.base + "/test.png", allow=_only_local, dir=str(tmp_path))
    assert ctype == "image/png" and path.startswith(str(tmp_path)) and path.endswith(".png")
    with open(path, "rb") as f:
        assert f.read() == PNG
    path2, _ = ap.download_image(assets.base + "/hop", allow=_only_local, dir=str(tmp_path))
    assert [s["cookie"] for s in assets.seen if s["path"] == "/cookie"] == [None]     # the hop's cookie was dropped
    assert all(s["auth"] is None for s in assets.seen)


@pytest.mark.parametrize("path,match", [("/not-image.txt", "served as text/plain"),
                                        ("/fake.png", "its bytes are not a JPEG"),
                                        ("/big.png", "larger than 5 MB"),
                                        ("/missing", "HTTP 404"),
                                        ("/away", "not a public address")])
def test_download_image_refusals(assets, tmp_path, path, match):
    tmp_path = tmp_path / "dl"
    tmp_path.mkdir()
    with pytest.raises(PlanError, match=match):
        ap.download_image(assets.base + path, allow=_only_local, dir=str(tmp_path))
    assert list(tmp_path.iterdir()) == []                                              # nothing left behind


def test_download_image_refuses_a_bad_url_and_a_denied_host(tmp_path):
    with pytest.raises(PlanError, match="not valid"):
        ap.download_image("https://user:pw@example.com/a.png", allow=lambda _u: True, dir=str(tmp_path))
    with pytest.raises(PlanError, match="not a public address"):
        ap.download_image("https://example.com/a.png", allow=lambda _u: False, dir=str(tmp_path))
