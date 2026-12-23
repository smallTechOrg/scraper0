"""Phase 3 plan language and engine additions (spec/local-runner.md P3.4): validation of each addition and its
malformed forms, `check_inputs` with `minimum`/`maximum` and `inputs_one_of`, `plan_level`, `nav_upper_bound`,
`cloud_problem` for a collect plan, the collector registry, schemas, partial output and the runner's new keyword
arguments. Offline: no browser, no site."""
import copy
import json
import subprocess
import sys
import types

import pytest

from scraper0 import site_plans
from scraper0.core import action_plans as ap
from scraper0.core import collectors
from scraper0.core.plans import PlanError

LI_PROFILE = (r"(?i)^(?:https?://(?:[a-z]{2,3}\.)?(?:www\.)?linkedin\.com/in/)?(?P<value>[A-Za-z0-9\-_%]{3,100})/?"
              r"(?:[?#].*)?$")
LI_COMPANY = (r"(?i)^(?:https?://(?:[a-z]{2,3}\.)?(?:www\.)?linkedin\.com/company/)?(?P<value>[A-Za-z0-9\-_%]{2,100})"
              r"/?(?:[?#].*)?$")
SAFETY = {"session_cookie": "li_at", "same_site": "domain", "rate_limit_statuses": [429, 999],
          "throttle_403_paths": ["/voyager/api/"],
          "url_rules": [{"kind": "captcha", "segment_contains": "captcha"},
                        {"kind": "logout", "first_segment": ["login", "authwall"]},
                        {"kind": "checkpoint", "first_segment": ["checkpoint"]}],
          "markers": {"captcha": ["iframe[src*='captcha' i]"], "logout": ["input#username"]},
          "http_error": "stop"}


def base_plan() -> dict:
    """A Phase 2 style plan: no Phase 3 addition."""
    return {
        "plan_version": 1, "kind": "action", "mode": "lookup",
        "inputs": {"profile": {"type": "string", "required": True, "normalize": {"pattern": LI_PROFILE}},
                   "max_posts": {"type": "integer", "default": 20}},
        "steps": [
            {"id": "open", "type": "browser", "do": "goto", "url": "{site.base_url}/in/{input.profile}/"},
            {"id": "session", "type": "session", "key": "site",
             "sign_in": {"url": "{site.base_url}/login", "check_url": "{site.base_url}/feed/"},
             "logged_in": {"visible": {"css": "#global-nav"}, "unless": {"url_contains": "/login"}}},
            {"id": "page", "type": "extract", "target": [{"css": "main"}, {"css": "body"}],
             "fields": {"text": {"text": True}}}],
        "output": {"text": {"from": "vars.page.text"}},
    }


def full_plan() -> dict:
    """Every Phase 3 addition at once."""
    p = base_plan()
    p.update(pace={"min_ms": 3000, "max_ms": 9000}, safety=copy.deepcopy(SAFETY), run_timeout_s=600,
             inputs_one_of=[["profile", "company"]])
    p["inputs"]["profile"]["required"] = False
    p["inputs"]["company"] = {"type": "string", "normalize": {"pattern": LI_COMPANY}}
    p["inputs"]["max_posts"].update(minimum=1, maximum=15)
    p["steps"] = [
        {"id": "open_profile", "type": "browser", "do": "goto", "when": {"input": "profile"},
         "url": "{site.base_url}/in/{input.profile}/recent-activity/all/"},
        {"id": "open_company", "type": "browser", "do": "goto", "when": {"input": "company"},
         "url": "{site.base_url}/company/{input.company}/posts/"},
        p["steps"][1],
        {"id": "scroll", "type": "browser", "do": "scroll", "px": [500, 1000], "times": 1, "hover": "main"},
        {"id": "rest", "type": "pace", "min_ms": 500, "max_ms": 1300},
        {"id": "posts", "type": "collect", "collector": "test_echo", "into": "feed",
         "limits": {"max_posts": "{input.max_posts}", "no_growth_scrolls": 2}, "selectors": {"card": "div.card"}},
        {"id": "page", "type": "extract", "target": [{"css": "main"}, {"css": "body"}],
         "fields": {"text": {"text": True, "whitespace": "lines", "max_chars": 20000, "required": True},
                    "title": {"page": "title", "max_chars": 300}, "url": {"page": "url"},
                    "one": {"css": "h1", "whitespace": "collapse"}}}]
    p["output"] = {"posts": {"from": "vars.feed.posts", "type": "list"},
                   "field_misses": {"from": "vars.feed.field_misses", "type": "dict"},
                   "page_loads": {"from": "usage.page_loads", "type": "int"},
                   "text": {"from": "vars.page.text"}}
    return p


class EchoCollector(types.ModuleType):
    def __init__(self):
        super().__init__("test_echo")
        self.validated: list = []

    def validate(self, step):
        self.validated.append(step["id"])
        if "bad" in step["selectors"]:
            raise PlanError("test_echo: bad selector")

    def collect(self, env):
        return {"posts": [], "limits": env.limits}


@pytest.fixture(autouse=True)
def echo():
    mod = EchoCollector()
    collectors.register("test_echo", mod)
    yield mod
    collectors.unregister("test_echo")


def bad(p: dict, mutate) -> None:
    q = copy.deepcopy(p)
    mutate(q)
    with pytest.raises(PlanError):
        ap.validate(q)


def step(p: dict, sid: str) -> dict:
    return next(s for s in p["steps"] if s["id"] == sid)


# ------------------------------------------------------------------ validation

def test_every_addition_validates(echo):
    p = full_plan()
    assert ap.validate(p) is p
    assert echo.validated == ["posts"]
    assert ap.validate(base_plan())


@pytest.mark.parametrize("mutate", [
    # plan pace
    lambda q: q.update(pace={"min_ms": 499, "max_ms": 9000}),
    lambda q: q.update(pace={"min_ms": 3000, "max_ms": 60001}),
    lambda q: q.update(pace={"min_ms": 9000, "max_ms": 3000}),
    lambda q: q.update(pace={"min_ms": 3000}),
    lambda q: q.update(pace={"min_ms": 3000, "max_ms": 9000, "jitter": 1}),
    lambda q: q.update(pace={"min_ms": True, "max_ms": 9000}),
    lambda q: q.update(pace={"min_ms": 3000.5, "max_ms": 9000}),
    lambda q: q.update(pace=[3000, 9000]),
    # pace step
    lambda q: step(q, "rest").update(min_ms=499),
    lambda q: step(q, "rest").update(max_ms=60001),
    lambda q: step(q, "rest").update(min_ms=2000, max_ms=1000),
    # safety
    lambda q: q["safety"].update(unknown_key=1),
    lambda q: q["safety"]["url_rules"].append({"kind": "logout", "first_segment": ["x"], "path_prefix": ["/y"]}),
    lambda q: q.update(safety=[]),
    # run_timeout_s
    lambda q: q.update(run_timeout_s=29), lambda q: q.update(run_timeout_s=901), lambda q: q.update(run_timeout_s="600"),
    # minimum / maximum
    lambda q: q["inputs"]["max_posts"].update(minimum=20, maximum=10),
    lambda q: q["inputs"]["max_posts"].update(minimum="1"),
    lambda q: q["inputs"]["profile"].update(minimum=1),
    # inputs_one_of
    lambda q: q.update(inputs_one_of=[["profile", "nobody"]]),
    lambda q: q.update(inputs_one_of=[["profile"]]),
    lambda q: q.update(inputs_one_of=["profile", "company"]),
    lambda q: q.update(inputs_one_of=[]),
    lambda q: q.update(inputs_one_of=[["profile", "profile"]]),
    # extract field options
    lambda q: step(q, "page")["fields"]["text"].update(whitespace="x"),
    lambda q: step(q, "page")["fields"]["text"].update(max_chars=0),
    lambda q: step(q, "page")["fields"]["text"].update(max_chars=100_001),
    lambda q: step(q, "page")["fields"]["text"].update(max_chars=True),
    lambda q: step(q, "page")["fields"]["title"].update(page="body"),
    lambda q: step(q, "page")["fields"].update(only={"page": "title"}) or step(q, "page").update(each="li"),
    # scroll
    lambda q: step(q, "scroll").update(px=[1000, 500]),
    lambda q: step(q, "scroll").update(px=[0, 500]),
    lambda q: step(q, "scroll").update(px=500),
    lambda q: step(q, "scroll").update(times=0),
    lambda q: step(q, "scroll").update(times=6),
    lambda q: step(q, "scroll").update(hover=""),
    # collect
    lambda q: step(q, "posts").update(collector="no_such_collector"),
    lambda q: step(q, "posts").pop("collector"),
    lambda q: step(q, "posts").update(limits=[1]),
    lambda q: step(q, "posts").update(limits={"max_posts": True}),
    lambda q: step(q, "posts").update(limits={"max_posts": 1.5}),
    lambda q: step(q, "posts").pop("selectors"),
    lambda q: step(q, "posts").update(into=""),
    lambda q: step(q, "posts").update(selectors={"bad": "x"}),                   # the collector's own validate
    lambda q: q["steps"].extend([dict(step(q, "posts"), id="posts2"), dict(step(q, "posts"), id="posts3")]),
    # output type
    lambda q: q["output"]["posts"].update(type="mapping"),
])
def test_each_malformed_addition_is_a_plan_error(mutate):
    bad(full_plan(), mutate)


def test_a_pace_step_without_bounds_needs_a_plan_pace():
    p = full_plan()
    step(p, "rest").pop("min_ms")
    step(p, "rest").pop("max_ms")
    assert ap.validate(p)                                     # the plan's pace
    p.pop("pace")
    with pytest.raises(PlanError, match="pace step"):
        ap.validate(p)
    step(p, "rest")["min_ms"] = 600                           # one bound is not enough either
    with pytest.raises(PlanError):
        ap.validate(p)
    step(p, "rest")["max_ms"] = 700
    assert ap.validate(p)


def test_two_collect_steps_are_allowed():
    p = full_plan()
    p["steps"].insert(5, dict(step(p, "posts"), id="posts2", into="feed2"))
    assert ap.validate(p)


def test_a_dict_output_must_be_an_object_when_built():
    spec = {"m": {"from": "vars.x", "type": "dict"}}
    assert ap.build_output(spec, {"vars": {"x": {"a": 1}}}) == {"m": {"a": 1}}
    assert ap.build_output(spec, {"vars": {"x": {}}}) == {"m": {}}
    with pytest.raises(PlanError):
        ap.build_output(spec, {"vars": {"x": "text"}})
    with pytest.raises(PlanError):
        ap.build_output(spec, {"vars": {"x": [1]}})


def test_outputs_read_usage_counters():
    spec = {"n": {"from": "usage.page_loads", "type": "int"}, "s": {"from": "usage.scrolls", "type": "int"}}
    assert ap.build_output(spec, {"usage": {"page_loads": 0, "scrolls": 3}}) == {"n": 0, "s": 3}


# ------------------------------------------------------------------ check_inputs

def test_minimum_and_maximum():
    p = full_plan()
    assert ap.check_inputs(p, {"profile": "ana", "max_posts": 1}, None)[0]["max_posts"] == 1
    assert ap.check_inputs(p, {"profile": "ana", "max_posts": 15}, None)[0]["max_posts"] == 15
    assert ap.check_inputs(p, {"profile": "ana"}, None)[0]["max_posts"] == 20      # the default is not checked
    for v in (0, 16, -3):
        with pytest.raises(PlanError, match="max_posts: must be from 1 to 15"):
            ap.check_inputs(p, {"profile": "ana", "max_posts": v}, None)
    p["inputs"]["max_posts"].pop("maximum")
    with pytest.raises(PlanError, match="must be at least 1"):
        ap.check_inputs(p, {"profile": "ana", "max_posts": 0}, None)
    p["inputs"]["max_posts"] = {"type": "number", "maximum": 2.5}
    with pytest.raises(PlanError, match="must be at most 2.5"):
        ap.check_inputs(p, {"profile": "ana", "max_posts": 3}, None)


@pytest.mark.parametrize("given,error", [
    ({"profile": "ana", "company": "microsoft"}, "only one of profile, company may be given"),
    ({}, "one of profile, company is required"),
    ({"profile": "", "company": "  "}, "one of profile, company is required"),
    ({"profile": "ana"}, None),
    ({"company": "https://www.linkedin.com/company/microsoft/"}, None),
])
def test_inputs_one_of(given, error):
    p = full_plan()
    if error:
        with pytest.raises(PlanError, match=error):
            ap.check_inputs(p, given, None)
    else:
        out, _ = ap.check_inputs(p, given, None)
        assert out.get("profile") == given.get("profile")
        assert out.get("company") in (None, "microsoft")


def test_schemas_expose_bounds_and_object_outputs():
    ins, outs = ap.schemas(full_plan())
    mp = ins["properties"]["input"]["properties"]["max_posts"]
    assert mp["minimum"] == 1 and mp["maximum"] == 15
    assert outs["properties"]["field_misses"] == {"type": ["object", "null"]}
    assert outs["properties"]["page_loads"] == {"type": ["integer", "null"]}


# ------------------------------------------------------------------ plan_level

@pytest.mark.parametrize("action", ["track_issue", "report_issue"])
def test_plan_level_1_for_the_smartone_plans(action):
    assert ap.plan_level(site_plans.load("smartoneblr-com", action)) == 1


def _without_phase3(p: dict) -> dict:
    """A shipped LinkedIn plan with any Phase 3 addition taken out (its Phase 2 form)."""
    q = copy.deepcopy(p)
    for k in ("pace", "safety", "run_timeout_s", "inputs_one_of"):
        q.pop(k, None)
    for spec in q.get("inputs", {}).values():
        spec.pop("minimum", None)
        spec.pop("maximum", None)
    q["steps"] = [s for s in q["steps"] if s.get("type") not in ("pace", "collect")
                  and not (s.get("type") == "browser" and s.get("do") == "scroll")]
    for s in q["steps"]:
        for f in (s.get("fields") or {}).values():
            for k in ("whitespace", "max_chars", "page"):
                f.pop(k, None)
    return q


@pytest.mark.parametrize("action", ["read_profile", "read_company", "search_people"])
def test_plan_level_1_for_the_phase2_plans_without_the_additions(action):
    q = _without_phase3(site_plans.load("linkedin-com", action))
    assert ap.validate(q)
    assert ap.plan_level(q) == 1


def test_plan_level_1_for_a_plan_without_additions_and_not_a_dict():
    assert ap.plan_level(base_plan()) == 1
    assert ap.plan_level(None) == 1


@pytest.mark.parametrize("add", [
    lambda q: q.update(pace={"min_ms": 3000, "max_ms": 9000}),
    lambda q: q.update(safety={"session_cookie": "li_at"}),
    lambda q: q.update(run_timeout_s=120),
    lambda q: q["inputs"].update(company={"type": "string"}) or q.update(inputs_one_of=[["profile", "company"]]),
    lambda q: q["inputs"]["max_posts"].update(minimum=1),
    lambda q: q["inputs"]["max_posts"].update(maximum=80),
    lambda q: q["steps"].append({"id": "rest", "type": "pace", "min_ms": 500, "max_ms": 900}),
    lambda q: q["steps"].append({"id": "sc", "type": "browser", "do": "scroll", "px": [500, 1000]}),
    lambda q: q["steps"].append({"id": "c", "type": "collect", "collector": "test_echo", "limits": {},
                                 "selectors": {}}),
    lambda q: step(q, "page")["fields"]["text"].update(whitespace="collapse"),
    lambda q: step(q, "page")["fields"]["text"].update(max_chars=100),
    lambda q: step(q, "page")["fields"].update(title={"page": "title"}),
    lambda q: q["output"].update(m={"from": "vars.page", "type": "dict"}),
    lambda q: q["output"].update(n={"from": "usage.page_loads", "type": "int"}),
    lambda q: q["output"].update(o={"object": {"n": {"first_of": ["usage.scrolls"]}}}),
])
def test_plan_level_2_for_each_addition_alone(add):
    q = base_plan()
    add(q)
    assert ap.validate(q)
    assert ap.plan_level(q) == 2


def test_plan_level_2_for_the_full_plan():
    assert ap.plan_level(full_plan()) == 2


# ------------------------------------------------------------------ nav_upper_bound

SITE = {"base_url": "https://www.linkedin.com"}


def test_nav_upper_bound_one_goto():
    assert ap.nav_upper_bound(base_plan(), {"profile": "ana"}, SITE) == 1


def test_nav_upper_bound_two_when_gotos_with_one_input_given():
    p = full_plan()
    assert ap.nav_upper_bound(p, {"profile": "ana"}, SITE) == 1
    assert ap.nav_upper_bound(p, {"company": "microsoft"}, SITE) == 1


def test_nav_upper_bound_counts_a_vars_goto():
    p = base_plan()
    p["steps"].append({"id": "next", "type": "browser", "do": "goto", "url": "{vars.page.text}"})
    assert ap.nav_upper_bound(p, {"profile": "ana"}, SITE) == 2
    p["steps"].append({"id": "out", "type": "browser", "do": "goto", "url": "{site.base_url}/{output.x}"})
    assert ap.nav_upper_bound(p, {"profile": "ana"}, SITE) == 3


def test_nav_upper_bound_counts_every_goto_and_its_retries_and_is_at_least_one():
    p = base_plan()
    p["steps"].append({"id": "again", "type": "browser", "do": "goto", "url": "{site.base_url}/in/{input.profile}/"})
    assert ap.nav_upper_bound(p, {"profile": "ana"}, SITE) == 2          # the same URL twice is two loads
    step(p, "again")["retry"] = {"attempts": 3}
    assert ap.nav_upper_bound(p, {"profile": "ana"}, SITE) == 4
    q = base_plan()
    q["steps"][0]["url"] = "{site.base_url}/in/{input.missing}/"
    assert ap.nav_upper_bound(q, {"profile": "ana"}, SITE) == 1


def test_nav_upper_bound_of_the_shipped_plans_is_one():
    for action, given in (("read_profile", {"profile": "williamhgates"}), ("read_company", {"company": "microsoft"}),
                          ("search_people", {"keywords": "ai trainer"})):
        p = site_plans.load("linkedin-com", action)
        inp, _ = ap.check_inputs(p, given, None)
        assert ap.nav_upper_bound(p, inp, SITE) == 1, action


# ------------------------------------------------------------------ where it runs, describe

def test_cloud_problem_for_a_collect_plan():
    p = full_plan()
    assert ap.cloud_problem(p) == "it has a collect step (local runners only)"
    assert ap.local_problem(p) is None
    q = base_plan()
    q["pace"] = {"min_ms": 500, "max_ms": 900}
    assert ap.cloud_problem(q) == "it can sign in only on a person's machine"     # unchanged otherwise


def test_describe_lists_collect_pace_and_scroll_steps():
    lines = ap.describe(full_plan())
    assert "scroll: scroll 500-1000 px × 1" in lines
    assert "rest: pace 500-1300 ms" in lines
    assert "posts: collect test_echo into feed" in lines


# ------------------------------------------------------------------ the collector registry

def test_an_unknown_collector_is_a_plan_error():
    with pytest.raises(PlanError, match="unknown collector"):
        collectors.validate({"id": "c", "collector": "nope", "limits": {}, "selectors": {}})
    with pytest.raises(PlanError):
        collectors.run({"collector": "nope"}, None)


def test_register_validate_and_run(echo):
    st = {"id": "c", "collector": "test_echo", "limits": {"max_posts": 3}, "selectors": {}}
    collectors.validate(st)
    assert echo.validated == ["c"]
    env = types.SimpleNamespace(limits={"max_posts": 3})
    assert collectors.run(st, env) == {"posts": [], "limits": {"max_posts": 3}}
    with pytest.raises(ValueError):
        collectors.register("x", object())


def test_importing_the_engine_does_not_load_the_feed_posts_collector():
    code = ("import sys\nimport scraper0.core.action_plans, scraper0.core.safety, scraper0.core.pace, "
            "scraper0.core.collectors\nprint('scraper0.core.collectors.feed_posts' in sys.modules)")
    out = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, timeout=120, check=True)
    assert out.stdout.strip() == "False"


def test_safety_pace_and_collectors_are_standard_library_only():
    code = ("import sys\nbefore = set(sys.modules)\nimport scraper0.core.safety, scraper0.core.pace, "
            "scraper0.core.collectors\nnew = sorted(m for m in set(sys.modules) - before if not m.startswith('_') "
            "and m.split('.')[0] not in sys.stdlib_module_names and m not in ('scraper0', 'scraper0.core', "
            "'scraper0.core.safety', 'scraper0.core.pace', 'scraper0.core.collectors'))\nprint(new)")
    out = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, timeout=120, check=True)
    assert out.stdout.strip() == "[]"


@pytest.mark.parametrize("base_url,site_id", [
    ("http://127.0.0.1:8765", "127-0-0-1-8765"),            # the port is part of the site id (parse_base_url)
    ("https://www.linkedin.com", "linkedin-com"),
    ("https://linkedin.com/", "linkedin-com"),
])
def test_needs_login_message_names_the_server_site_id(base_url, site_id):
    from scraper0.core import safety
    from scraper0.services.sites import parse_base_url
    p = {"plan_version": 1, "kind": "action", "mode": "lookup", "inputs": {},
         "steps": [{"id": "w", "type": "browser", "do": "wait", "ms": 10}], "output": {"n": {"from": "vars.none"}}}
    msg = ap.ActionRunner(p, {}, site={"base_url": base_url}, login="report")._needs_login_message()
    assert msg.startswith(f"{site_id}: ") and msg.endswith(f"uv run scraper0 agent login {site_id}")
    assert ap._site_id_of(base_url) == safety._site_id_of(base_url) == parse_base_url(base_url)[0] == site_id


def test_needs_login_message_prefers_the_site_id_it_was_given():
    p = {"plan_version": 1, "kind": "action", "mode": "lookup", "inputs": {},
         "steps": [{"id": "w", "type": "browser", "do": "wait", "ms": 10}], "output": {"n": {"from": "vars.none"}}}
    r = ap.ActionRunner(p, {}, site={"base_url": "http://127.0.0.1:8765", "site_id": "my-site"}, login="report")
    assert r._needs_login_message().endswith("agent login my-site")


# ------------------------------------------------------------------ runner options, LocalStop, partial output

def test_local_stop_gains_partial():
    e = ap.LocalStop("site_captcha", "m", step="s", evidence={"url": "u"}, partial={"posts": []})
    assert e.partial == {"posts": []} and isinstance(e, PlanError)
    assert ap.LocalStop("x", "m").partial is None


def test_runner_keyword_arguments_and_usage():
    p = full_plan()
    r = ap.ActionRunner(p, {"profile": "ana"}, site=SITE, budget_page_loads=1, pace_scale=0.001)
    assert r.pace_scale == 0.01 and r.budget_page_loads == 1
    assert r.usage == {"page_loads": 0, "scrolls": 0, "expands": 0, "menus": 0}
    assert ap.ActionRunner(p, {"profile": "ana"}, site=SITE, pace_scale=5).pace_scale == 1.0
    for b in (-1, True, 1.5, "2"):
        with pytest.raises(PlanError):
            ap.ActionRunner(p, {"profile": "ana"}, site=SITE, budget_page_loads=b)


@pytest.mark.parametrize("extra", [{"retry": {"attempts": 3, "backoff_s": 0}}, {"optional": True}])
def test_a_step_that_fails_after_a_safety_latch_is_the_safety_stop_never_retried_or_skipped(extra):
    """B1: the page latched (a checkpoint) during the step, then the step raised: the stop is the safety one."""
    from scraper0.core import safety
    p = {"plan_version": 1, "kind": "action", "mode": "lookup", "inputs": {},
         "steps": [{"id": "w", "type": "browser", "do": "wait", "ms": 10, **extra}], "output": {"n": {"from": "vars.none"}}}
    r = ap.ActionRunner(p, {}, site={"base_url": "https://www.linkedin.com"}, login="report")
    r._local = True
    r._guard = safety.Guard(SAFETY, "https://www.linkedin.com")
    calls = []

    def wait_for_timeout(ms):
        calls.append(ms)
        r._guard.on_navigated(types.SimpleNamespace(parent_frame=None,
                                                    url="https://www.linkedin.com/checkpoint/challenge/x"))
        raise RuntimeError("Page.wait_for_timeout: Timeout 1500ms exceeded.")
    r.page = types.SimpleNamespace(url="https://www.linkedin.com/checkpoint/challenge/x", title=lambda: "Check",
                                   wait_for_timeout=wait_for_timeout)
    with pytest.raises(ap.LocalStop) as e:
        r._one(p["steps"][0], "w")
    assert e.value.code == "site_checkpoint" and e.value.step == "w"
    assert e.value.evidence == {"url": "https://www.linkedin.com/checkpoint/challenge/x", "title": "Check"}
    assert calls == [10]                          # one attempt: no retry on a safety page
    assert r.stats.outcomes["w"] == "failed"


def test_without_a_latch_a_failing_step_is_still_retried():
    from scraper0.core import safety
    p = {"plan_version": 1, "kind": "action", "mode": "lookup", "inputs": {},
         "steps": [{"id": "w", "type": "browser", "do": "wait", "ms": 10, "retry": {"attempts": 2, "backoff_s": 0}}],
         "output": {"n": {"from": "vars.none"}}}
    r = ap.ActionRunner(p, {}, site={"base_url": "https://www.linkedin.com"}, login="report")
    r._local = True
    r._guard = safety.Guard(SAFETY, "https://www.linkedin.com")
    calls = []

    def wait_for_timeout(ms):
        calls.append(ms)
        if ms == 10:
            raise RuntimeError("boom")
    r.page = types.SimpleNamespace(url="https://www.linkedin.com/feed/", wait_for_timeout=wait_for_timeout)
    with pytest.raises(PlanError) as e:
        r._one(p["steps"][0], "w")
    assert not isinstance(e.value, ap.LocalStop) and "boom" in str(e.value)
    assert calls.count(10) == 2


def test_an_injected_rng_makes_the_runner_waits_repeatable():
    import random
    a = ap.ActionRunner(full_plan(), {"profile": "ana"}, site=SITE, rng=random.Random(9))
    b = ap.ActionRunner(full_plan(), {"profile": "ana"}, site=SITE, rng=random.Random(9))
    assert [a._pacer.delay_ms() for _ in range(5)] == [b._pacer.delay_ms() for _ in range(5)]


def test_lenient_output_does_not_enforce_required_and_leaves_bad_values_null():
    spec = {"posts": {"from": "vars.feed.posts", "type": "list", "required": True},
            "n": {"from": "vars.feed.n", "type": "int"},
            "kind": {"from": "vars.feed.kind", "map": {"a": "A"}},
            "missing": {"from": "vars.nothing", "required": True, "message": "x"},
            "gone": {"from": "vars.nothing", "omit_if_missing": True},
            "obj": {"object": {"loads": {"from": "usage.page_loads", "type": "int"}}}}
    ctx = {"vars": {"feed": {"posts": [{"text": "a"}], "n": "not a number", "kind": "zzz"}},
           "usage": {"page_loads": 1}}
    assert ap.lenient_output(spec, ctx) == {"posts": [{"text": "a"}], "n": None, "kind": None, "missing": None,
                                            "obj": {"loads": 1}}


def test_shape_text():
    assert ap.shape_text("Senior PM at\n  Flipkart  ", {"whitespace": "collapse"}) == "Senior PM at Flipkart"
    text = "  About   us \n\n\nAbout us\nSoftware   Development\n \nAbout us\n"
    assert ap.shape_text(text, {"whitespace": "lines"}) == "About us\nSoftware Development\nAbout us"
    assert ap.shape_text("abcdef", {"max_chars": 3}) == "abc"
    assert ap.shape_text("a  b  c", {"whitespace": "collapse", "max_chars": 3}) == "a b"
    assert ap.shape_text(None, {"whitespace": "lines"}) is None
    assert ap.shape_text(5, {"max_chars": 1}) == 5


def test_a_collect_step_refuses_the_cloud_runner():
    r = ap.ActionRunner(full_plan(), {"profile": "ana"}, site=SITE)
    with pytest.raises(PlanError, match="local runners only"):
        r._collect(step(full_plan(), "posts"), "posts")


def test_full_plan_is_json():
    assert json.loads(json.dumps(full_plan())) == full_plan()
