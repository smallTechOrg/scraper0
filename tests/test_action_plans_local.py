"""Local action plans (spec/local-runner.md "P2.2 Local action plans"): the plan language additions, where a plan can
run (`local_problem`, `cloud_problem`), the server's helpers (`static_goto_urls`, `sign_in_descriptor`) and the
local runner mode (`ActionRunner.run_in_context`, `LocalStop`, `capture`, `check_condition`).

The unmarked tests need no browser. The `browser` ones drive a real headless Chromium in a persistent context on a
temporary profile, against small pages served by http.server on 127.0.0.1 (run with `-m browser`). Nothing here
contacts a real site."""
import copy
import json
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlsplit

import pytest

from scraper0 import site_plans
from scraper0.core import action_plans as ap
from scraper0.core.plans import PlanError

LI_PROFILE = (r"(?i)^(?:https?://(?:[a-z]{2,3}\.)?(?:www\.)?linkedin\.com/in/)?(?P<value>[A-Za-z0-9\-_%]{3,100})/?"
              r"(?:[?#].*)?$")
BASE = "https://www.example.org"


def plan(**over) -> dict:
    """A small local lookup plan using the additions; `over` replaces top-level keys."""
    p = {
        "plan_version": 1, "kind": "action", "mode": "lookup",
        "inputs": {"profile": {"type": "string", "required": True, "normalize": {"pattern": LI_PROFILE},
                               "example": "williamhgates"},
                   "keywords": {"type": "string", "max_length": 200}},
        "capture": [{"url": "**/api/**", "method": "GET", "max": 2}],
        "steps": [
            {"id": "open", "type": "browser", "do": "goto", "url": "{site.base_url}/in/{input.profile}/"},
            {"id": "session", "type": "session", "key": "site",
             "sign_in": {"url": "{site.base_url}/login", "check_url": "{site.base_url}/feed/"},
             "logged_in": {"visible": {"css": "#global-nav"}, "unless": {"url_contains": "/login"},
                           "timeout_ms": 1500}},
            {"id": "find", "type": "browser", "do": "goto", "encode": True,
             "url": "{site.base_url}/search/?keywords={input.keywords}&origin=GLOBAL"},
            {"id": "people", "type": "extract", "into": "people", "max": 3,
             "each": ["li.missing-class", "ul.results > li"],
             "fields": {"name": {"css": ["span.nope", "a span.name"], "required": True},
                        "profile_url": {"css": "a", "attr": "href", "url": True},
                        "headline": {"css": ["div.headline"]}}},
        ],
        "output": {"profile_url": {"template": "{site.base_url}/in/{input.profile}/"},
                   "results": {"from": "vars.people", "type": "list", "required": True}},
    }
    p.update(over)
    return p


def bad(p: dict, mutate) -> None:
    q = copy.deepcopy(p)
    mutate(q)
    with pytest.raises(PlanError):
        ap.validate(q)


def step(p: dict, sid: str) -> dict:
    return next(s for s in p["steps"] if s["id"] == sid)


# ------------------------------------------------------------------ validation: each addition, and its malformed forms

def test_every_addition_validates():
    p = plan()
    assert ap.validate(p) is p


@pytest.mark.parametrize("mutate", [
    # normalize
    lambda q: q["inputs"]["profile"].update(normalize={"pattern": "(?P<handle>.+)"}),          # no value group
    lambda q: q["inputs"]["profile"].update(pattern="[a-z]+"),                                    # beside pattern
    lambda q: q["inputs"]["profile"].update(normalize={"pattern": "(?P<value>[a-z"}),            # bad regex
    lambda q: q["inputs"]["profile"].update(normalize="(?P<value>.+)"),                          # not an object
    lambda q: q["inputs"]["profile"].update(type="integer"),                                      # not a string
    lambda q: q["inputs"]["profile"].update(normalize={"pattern": r"x(?P<value>\w+)"},          # not idempotent
                                            example="xxab"),                                  # xxab → xab → ab
    # encode
    lambda q: step(q, "find").update(encode="yes"),
    lambda q: q["steps"].append({"id": "w", "type": "browser", "do": "wait", "ms": 10, "encode": True}),
    # sign_in
    lambda q: step(q, "session").update(sign_in={"url": "{site.base_url}/login"}),
    lambda q: step(q, "session").update(sign_in={"url": "{input.profile}/login", "check_url": "{site.base_url}"}),
    lambda q: step(q, "session").update(sign_in={"url": "x", "check_url": "y", "extra": 1}),
    lambda q: step(q, "session").pop("sign_in"),                                     # then login is required again
    # each / max
    lambda q: step(q, "people").update(each=""),
    lambda q: step(q, "people").update(each=[]),
    lambda q: step(q, "people").update(each=["ok", 3]),
    lambda q: step(q, "people").update(max=0),
    lambda q: step(q, "people").update(max=101),
    lambda q: step(q, "people").update(max=True),
    lambda q: step(q, "people").update(labels={"container": "div"}),
    lambda q: q["steps"].append({"id": "x", "type": "extract", "max": 3, "fields": {"a": {"text": True}}}),
    # css alternatives, url
    lambda q: step(q, "people")["fields"]["name"].update(css=[]),
    lambda q: step(q, "people")["fields"]["name"].update(css=["a", None]),
    lambda q: step(q, "people")["fields"]["profile_url"].update(url="yes"),
    # output list
    lambda q: q["output"]["results"].update(type="array"),
    # capture
    lambda q: q.update(capture={"url": "**"}),
    lambda q: q.update(capture=[{"url": f"**/{i}"} for i in range(11)]),
    lambda q: q.update(capture=[{"method": "GET"}]),
    lambda q: q.update(capture=[{"url": "**", "max": 21}]),
    lambda q: q.update(capture=[{"url": "**", "max": 0}]),
    lambda q: q.update(capture=[{"url": "**", "method": "G E T"}]),
    lambda q: q.update(capture=[{"url": "**", "headers": True}]),
])
def test_each_malformed_addition_is_a_plan_error(mutate):
    bad(plan(), mutate)


def test_session_with_sign_in_may_leave_out_login_or_keep_login_steps():
    p = plan()
    step(p, "session")["login"] = []
    ap.validate(p)
    step(p, "session")["login"] = [{"type": "browser", "do": "goto", "url": "{site.base_url}/login"}]
    ap.validate(p)


@pytest.mark.parametrize("action", ["track_issue", "report_issue"])
def test_shipped_smartone_plans_still_validate_unchanged(action):
    p = site_plans.load("smartoneblr-com", action)
    before = json.dumps(p, sort_keys=True)
    assert ap.validate(p) is p
    assert json.dumps(p, sort_keys=True) == before
    assert ap.cloud_problem(p) is None
    assert ap.has_session(p) is (action == "report_issue")
    assert ap.sign_in_descriptor(p, "https://www.smartoneblr.com") is None
    assert ap.describe(p)


# ------------------------------------------------------------------ where a plan can run

def test_local_problem_every_case():
    assert ap.local_problem(plan()) is None
    assert ap.local_problem(site_plans.load("smartoneblr-com", "track_issue")) is None
    assert "write" in ap.local_problem(site_plans.load("smartoneblr-com", "report_issue"))
    assert "write" in ap.local_problem(plan(mode="write"))
    captcha = plan()
    captcha["steps"].append({"id": "cap", "type": "captcha", "uses_ai": True})
    assert ap.local_problem(captcha) == "it has a captcha step"
    nested = plan()
    step(nested, "session")["login"] = [{"type": "captcha", "uses_ai": True}]
    assert ap.local_problem(nested) == "it has a captcha step"
    assert "credentials" in ap.local_problem(plan(auth={"required": True, "fields": ["username", "password"]}))
    assert "credentials" in ap.local_problem(plan(auth={"fields": ["password"]}))
    assert ap.local_problem(plan(auth={"fields": []})) is None
    upload = plan()
    upload["steps"].append({"id": "up", "type": "browser", "do": "upload", "target": {"css": "input"},
                            "file": {"url": "{input.profile}"}})
    assert ap.local_problem(upload) == "it has an upload step"
    no_check = plan()
    step(no_check, "session").pop("logged_in")
    assert "logged_in" in ap.local_problem(no_check)
    assert ap.local_problem({"kind": "list"}) == "it is not an action plan"


def test_cloud_problem_every_case():
    assert ap.cloud_problem(plan()) == "it can sign in only on a person's machine"
    with_login = plan()
    step(with_login, "session")["login"] = [{"type": "browser", "do": "goto", "url": "{site.base_url}/login"}]
    assert ap.cloud_problem(with_login) is None
    no_sign_in = plan()
    step(no_sign_in, "session").pop("sign_in")
    step(no_sign_in, "session")["login"] = [{"type": "browser", "do": "goto", "url": "{site.base_url}/login"}]
    assert ap.cloud_problem(no_sign_in) is None
    no_session = plan()
    no_session["steps"] = [s for s in no_session["steps"] if s["type"] != "session"]
    assert ap.cloud_problem(no_session) is None
    assert ap.has_session(plan()) and not ap.has_session(no_session)


# ------------------------------------------------------------------ inputs: normalize

def test_normalize_turns_a_profile_url_into_the_handle_and_is_idempotent():
    p = plan()
    for raw in ("https://www.linkedin.com/in/williamhgates/", "  williamhgates ",
                "https://in.linkedin.com/in/williamhgates?trk=x#top", "HTTP://LinkedIn.com/in/williamhgates"):
        once, _ = ap.check_inputs(p, {"profile": raw}, None)
        assert once["profile"] == "williamhgates"
        twice, _ = ap.check_inputs(p, once, None)
        assert twice == once
    for wrong in ("https://evil.example/in/xyz", "linkedin.com/in/williamhgates/", "ab"):
        with pytest.raises(PlanError, match="profile: invalid value"):
            ap.check_inputs(p, {"profile": wrong}, None)
    with pytest.raises(PlanError, match="profile: required"):
        ap.check_inputs(p, {"profile": "  "}, None)
    with pytest.raises(PlanError, match="keywords: too long"):
        ap.check_inputs(p, {"profile": "abc", "keywords": "k" * 201}, None)


def test_normalize_with_an_optional_value_group_that_did_not_match_is_invalid():
    p = plan()
    p["inputs"]["profile"]["normalize"] = {"pattern": r"x?(?P<value>\d+)?"}
    p["inputs"]["profile"].pop("example")
    ap.validate(p)
    with pytest.raises(PlanError, match="invalid value"):
        ap.check_inputs(p, {"profile": "x"}, None)
    assert ap.check_inputs(p, {"profile": "x12"}, None)[0]["profile"] == "12"


def test_normalize_refuses_a_value_whose_normal_form_would_normalise_again_differently():
    p = plan()
    p["inputs"]["profile"]["normalize"] = {"pattern": r"x(?P<value>\w+)"}
    p["inputs"]["profile"].pop("example")
    ap.validate(p)                                                       # no example: the plan itself passes
    with pytest.raises(PlanError, match="profile: invalid value"):
        ap.check_inputs(p, {"profile": "xxab"}, None)                    # "xxab" → "xab" → "ab": refused
    with pytest.raises(PlanError, match="profile: invalid value"):
        ap.check_inputs(p, {"profile": "xab"}, None)                     # "xab" → "ab", which does not match again
    p["inputs"]["profile"]["normalize"] = {"pattern": r"x?(?P<value>[a-w]\w*)"}
    once, _ = ap.check_inputs(p, {"profile": "xab"}, None)              # "xab" → "ab" → "ab": a fixed point, kept
    assert once["profile"] == "ab" and ap.check_inputs(p, once, None)[0] == once
    with pytest.raises(PlanError, match="profile: invalid value"):
        ap.check_inputs(p, {"profile": "xxab"}, None)                    # "xxab" → "xab" → "ab": refused


def test_a_whitespace_only_normalize_value_counts_as_missing():
    p = plan()
    p["inputs"]["opt"] = {"type": "string", "normalize": {"pattern": LI_PROFILE}, "default": "dflt"}
    p["inputs"]["raw"] = {"type": "string", "strip": False, "normalize": {"pattern": LI_PROFILE}, "default": "d2"}
    ap.validate(p)
    with pytest.raises(PlanError, match="profile: required") as ei:
        ap.check_inputs(p, {"profile": " \t\n "}, None)
    assert "invalid value" not in str(ei.value)
    out, _ = ap.check_inputs(p, {"profile": "abc", "opt": "   ", "raw": "  "}, None)
    assert out["opt"] == "dflt" and out["raw"] == "d2"


# ------------------------------------------------------------------ encode, static_goto_urls, sign_in_descriptor

def test_encode_quotes_only_input_vars_and_output_values():
    ctx = {"input": {"k": "a&b c/d?"}, "vars": {"v": "x y"}, "output": {"o": "1#2"},
           "site": {"base_url": "https://s.example/a b"}, "today": "2026-12-22"}
    tpl = "{site.base_url}/q?k={input.k}&v={vars.v}&o={output.o}&d={today}&lit=a b"
    assert ap.render_url(tpl, ctx, encode=True) == \
        "https://s.example/a b/q?k=a%26b%20c%2Fd%3F&v=x%20y&o=1%232&d=2026-12-22&lit=a b"
    assert ap.render_url(tpl, ctx, encode=False) == "https://s.example/a b/q?k=a&b c/d?&v=x y&o=1#2&d=2026-12-22&lit=a b"


def test_static_goto_urls_renders_site_and_input_with_encode():
    p = plan()
    p["steps"].insert(2, {"id": "dyn", "type": "browser", "do": "goto", "url": "{vars.people.0.profile_url}"})
    p["steps"].append({"id": "alt", "type": "any_of", "alternatives": [
        {"type": "browser", "do": "goto", "url": "{site.base_url}/day/{today}"},
        {"type": "browser", "do": "goto", "url": "https://other.example/x"}]})
    step(p, "session")["login"] = [{"type": "browser", "do": "goto", "url": "https://sso.example/login"}]
    inp, _ = ap.check_inputs(p, {"profile": "https://www.linkedin.com/in/ana-b/", "keywords": "pm & ux"}, None)
    urls = ap.static_goto_urls(p, inp, {"base_url": BASE + "/"})
    assert urls == [f"{BASE}/in/ana-b/",
                    f"{BASE}/search/?keywords=pm%20%26%20ux&origin=GLOBAL",
                    f"{BASE}/day/{ap.today_ist()}",
                    "https://other.example/x"]          # literal: the server's same-site check refuses it
    # an optional input left out: that goto is left out, the others stay
    assert ap.static_goto_urls(p, {"profile": "ana-b"}, {"base_url": BASE})[0] == f"{BASE}/in/ana-b/"
    assert all("keywords" not in u for u in ap.static_goto_urls(p, {"profile": "ana-b"}, {"base_url": BASE}))


@pytest.mark.parametrize("k", ["url", "check_url"])
@pytest.mark.parametrize("value", ["https://evil.org/login", "/login", "//evil.org/{site.base_url}",
                                   "https://evil.org/?next={site.base_url}"])
def test_sign_in_urls_must_start_with_the_site_base_url(k, value):
    bad(plan(), lambda q: step(q, "session")["sign_in"].update({k: value}))


def test_shipped_linkedin_plans_keep_their_sign_in_on_the_site():
    import pathlib
    files = sorted((pathlib.Path(site_plans.__file__).parent / "linkedin-com").glob("*.json"))
    assert files
    for f in files:
        p = json.loads(f.read_text())
        ap.validate(p)
        d = ap.sign_in_descriptor(p, "https://www.linkedin.com")
        assert d["sign_in_url"].startswith("https://www.linkedin.com/")
        assert d["check_url"].startswith("https://www.linkedin.com/")


def test_sign_in_descriptor():
    d = ap.sign_in_descriptor(plan(), BASE + "/")
    assert d == {"sign_in_url": f"{BASE}/login", "check_url": f"{BASE}/feed/",
                 "logged_in": step(plan(), "session")["logged_in"]}
    no_sign_in = plan()
    step(no_sign_in, "session").pop("sign_in")
    assert ap.sign_in_descriptor(no_sign_in, BASE) is None
    no_session = plan()
    no_session["steps"] = [s for s in no_session["steps"] if s["type"] != "session"]
    assert ap.sign_in_descriptor(no_session, BASE) is None


def test_output_list_and_schema():
    p = plan()
    _, out_schema = ap.schemas(p)
    assert out_schema["properties"]["results"] == {"type": "array", "items": {"type": "object"}}
    assert ap.build_output(p["output"], {"site": {"base_url": BASE}, "input": {"profile": "ab"},
                                         "vars": {"people": []}}) == {"profile_url": f"{BASE}/in/ab/", "results": []}
    with pytest.raises(PlanError, match="expected a list"):
        ap.build_output({"r": {"from": "vars.x", "type": "list"}}, {"vars": {"x": "text"}})


def test_runner_options_are_checked():
    with pytest.raises(PlanError, match="login must be"):
        ap.ActionRunner(plan(), {"profile": "abc"}, login="maybe")
    with pytest.raises(PlanError, match="site must be"):
        ap.ActionRunner(plan(), {"profile": "abc"}, site={"url": BASE})
    r = ap.ActionRunner(plan(), {"profile": "abc"}, site={"base_url": BASE + "/"})
    assert r.ctx["site"]["base_url"] == BASE and r.final_url is None and r.calls == []


def test_local_stop_is_a_plan_error_with_its_fields():
    e = ap.LocalStop("url_blocked", "nope", step="open", evidence={"url": "u"})
    assert isinstance(e, PlanError) and str(e) == "nope"
    assert (e.code, e.message, e.step, e.evidence) == ("url_blocked", "nope", "open", {"url": "u"})
    assert ap.LocalStop("x", "y").step is None and ap.LocalStop("x", "y").evidence is None


# ------------------------------------------------------------------ browser: a persistent context on a temp profile

class Site:
    """Small pages on 127.0.0.1. `signed_in` decides what /in/… and /feed/ show; every path is recorded."""

    def __init__(self):
        self.signed_in = True
        self.hits: list[str] = []
        site = self

        class H(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def do_GET(self):  # noqa: N802
                site.hits.append(self.path)
                path = urlsplit(self.path).path
                if path.startswith("/api/big"):
                    body, ctype = json.dumps({"pad": "x" * (ap.MAX_CAPTURE_BODY + 1024)}).encode(), "application/json"
                elif path.startswith("/api/") or path.startswith("/other/"):
                    body, ctype = json.dumps({"path": path}).encode(), "application/json"
                else:
                    body, ctype = site.page(path).encode(), "text/html; charset=utf-8"
                self.send_response(200)
                self.send_header("Content-Type", ctype)
                self.send_header("Access-Control-Allow-Origin", "*")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), H)
        self.port = self.httpd.server_address[1]
        self.base = f"http://127.0.0.1:{self.port}"
        threading.Thread(target=self.httpd.serve_forever, daemon=True).start()

    def page(self, path: str) -> str:
        nav = '<header id="global-nav">me</header>' if self.signed_in else '<a href="/login">Sign in</a>'
        if path.startswith("/search/"):
            other = f"http://localhost:{self.port}/other/x.json"
            return f"""<html><head><title>Search</title></head><body>{nav}<main><ul class="results">
              <li><a href="/in/ana/?miniProfileUrn=urn%3Ali%3A1#x"><span class="name">Ana</span></a>
                  <div class="headline">PM</div></li>
              <li><a href="/in/no-name/"></a><div class="headline">dropped: no name</div></li>
              <li><a href="{self.base}/in/bo/"><span class="name">Bo</span></a></li>
              <li><a href="/in/cy/"><span class="name">Cy</span></a></li>
              <li><a href="/in/di/"><span class="name">Di</span></a></li></ul></main>
              <script>
                for (const u of ["/api/a.json", "/api/b.json", "/api/c.json", "/other/n.json", "{other}"])
                  fetch(u).catch(() => null);
                fetch("/api/post.json", {{method: "POST"}}).catch(() => null);
              </script></body></html>"""
        if path.startswith("/many/"):                    # 30 same-site API calls, then a marker when all settled
            return f"""<html><head><title>Many</title></head><body>{nav}<script>
                Promise.allSettled(Array.from({{length: 30}}, (_, i) => fetch("/api/m" + i + ".json")))
                  .then(() => {{ document.body.insertAdjacentHTML("beforeend", '<p id="done">done</p>'); }});
              </script></body></html>"""
        if path.startswith("/bigcall/"):                 # one oversized API body and one small one
            return f"""<html><head><title>Big</title></head><body>{nav}<script>
                fetch("/api/big.json").then(r => r.text()).then(() => fetch("/api/small.json")).then(r => r.text())
                  .then(() => {{ document.body.insertAdjacentHTML("beforeend", '<p id="done">done</p>'); }});
              </script></body></html>"""
        if path.startswith("/both/"):                    # signed-in marker and a sign-in link on one page
            return ('<html><head><title>Both</title></head><body><header id="global-nav">me</header>'
                    '<a href="/login">Sign in</a></body></html>')
        return f"<html><head><title>Page {path}</title></head><body>{nav}<main><h1>Hello</h1></main></body></html>"

    def close(self):
        self.httpd.shutdown()
        self.httpd.server_close()


@pytest.fixture
def site():
    s = Site()
    yield s
    s.close()


@pytest.fixture
def context(tmp_path):
    from playwright.sync_api import sync_playwright
    with sync_playwright() as pw:
        ctx = pw.chromium.launch_persistent_context(str(tmp_path / "profile"), headless=True)
        try:
            yield ctx
        finally:
            ctx.close()


def allow_all(url: str) -> bool:
    return True


@pytest.mark.browser
def test_run_in_context_opens_one_tab_closes_it_and_leaves_the_context_open(site, context):
    opened = []
    context.on("page", lambda pg: opened.append(pg))
    before = len(context.pages)
    gotos, afters = [], []
    r = ap.ActionRunner(plan(), {"profile": "https://www.linkedin.com/in/ana/", "keywords": "pm & ux/x"},
                        site={"base_url": site.base}, login="report",
                        on_goto=lambda sid, url: gotos.append((sid, url)),
                        after_goto=lambda sid, url, now: afters.append((sid, url, now)))
    out = r.run_in_context(context, allow_all)
    assert len(opened) == 1 and opened[0].is_closed()
    assert len(context.pages) == before
    context.new_page().close()                                          # the context is still usable
    assert out["profile_url"] == f"{site.base}/in/ana/"
    # each: the second alternative matched; the row without a name dropped; max 3; links absolute, query dropped
    assert out["results"] == [
        {"name": "Ana", "profile_url": f"{site.base}/in/ana/", "headline": "PM"},
        {"name": "Bo", "profile_url": f"{site.base}/in/bo/", "headline": None},
        {"name": "Cy", "profile_url": f"{site.base}/in/cy/", "headline": None}]
    # encode: the keywords reached the server percent-encoded
    assert "/search/?keywords=pm%20%26%20ux%2Fx&origin=GLOBAL" in site.hits
    assert [g[0] for g in gotos] == ["open", "find"]
    assert [a[0] for a in afters] == ["open", "find", None]             # once more when the plan ends
    assert r.final_url.startswith(f"{site.base}/search/")
    assert r.stats.outcomes["session"] == "ok"


@pytest.mark.browser
def test_capture_keeps_only_matching_same_site_calls(site, context):
    r = ap.ActionRunner(plan(), {"profile": "ana", "keywords": "x"}, site={"base_url": site.base}, login="report")
    p = r.plan
    p["steps"].append({"id": "settle", "type": "browser", "do": "wait", "ms": 800})
    r.run_in_context(context, allow_all)
    urls = sorted(c["url"] for c in r.calls)
    # GET only, the glob only (not /other/), same site only (not localhost), at most `max` (2) for the entry
    assert len(urls) == 2 and all(u.startswith(f"{site.base}/api/") and u.endswith(".json") for u in urls)
    assert "post" not in " ".join(urls)
    for c in r.calls:
        assert set(c) == {"method", "url", "status", "content_type", "response"}
        assert c["method"] == "GET" and c["status"] == 200 and c["content_type"] == "application/json"
        assert json.loads(c["response"])["path"] == urlsplit(c["url"]).path


@pytest.mark.browser
def test_no_capture_declared_keeps_no_calls(site, context):
    r = ap.ActionRunner(plan(capture=[]), {"profile": "ana", "keywords": "x"}, site={"base_url": site.base},
                        login="report")
    r.run_in_context(context, allow_all)
    assert r.calls == []


@pytest.mark.browser
def test_report_mode_raises_needs_login_without_running_login_steps(site, context):
    site.signed_in = False
    p = plan()
    step(p, "session")["login"] = [{"type": "browser", "do": "goto", "url": "{site.base_url}/login-step-ran"}]
    r = ap.ActionRunner(p, {"profile": "ana"}, site={"base_url": site.base}, login="report")
    with pytest.raises(ap.LocalStop) as ei:
        r.run_in_context(context, allow_all)
    e = ei.value
    assert e.code == "runner_needs_login" and e.step == "session"
    assert f"127-0-0-1-{urlsplit(site.base).port}: this runner's Chrome profile is not signed in" in e.message
    assert f"uv run scraper0 agent login 127-0-0-1-{urlsplit(site.base).port}" in e.message
    assert e.evidence == {"url": f"{site.base}/in/ana/", "title": "Page /in/ana/"}
    assert not any("login-step-ran" in h for h in site.hits)
    assert r.stats.failed_step == "session" and r.final_url == f"{site.base}/in/ana/"
    assert len(context.pages) <= 1                                       # our tab is closed


@pytest.mark.browser
def test_run_mode_without_login_steps_says_it_signs_in_only_locally(site, context):
    site.signed_in = False
    r = ap.ActionRunner(plan(), {"profile": "ana"}, site={"base_url": site.base}, login="run")
    with pytest.raises(PlanError) as ei:
        r.run_in_context(context, allow_all)
    assert not isinstance(ei.value, ap.LocalStop)
    assert "this plan signs in only on a person's local runner" in str(ei.value)


@pytest.mark.browser
def test_a_local_stop_from_on_goto_reaches_the_caller_unchanged(site, context):
    stop = ap.LocalStop("url_blocked", "the plan tried to open a page that is not on the site", step="find",
                        evidence={"url": "u"})

    def on_goto(sid, url):
        if sid == "find":
            raise stop
    p = plan()
    step(p, "find")["retry"] = {"attempts": 3}                           # never retried
    step(p, "find")["message"] = "the plan's own words"                  # never re-worded
    r = ap.ActionRunner(p, {"profile": "ana", "keywords": "x"}, site={"base_url": site.base}, login="report",
                        on_goto=on_goto)
    with pytest.raises(ap.LocalStop) as ei:
        r.run_in_context(context, allow_all)
    assert ei.value is stop
    assert not any(h.startswith("/search/") for h in site.hits)
    assert r.stats.retries == {} and r.stats.failed_step == "find"


@pytest.mark.browser
def test_a_local_stop_inside_any_of_or_an_optional_step_is_not_swallowed(site, context):
    p = plan()
    p["steps"] = [{"id": "either", "type": "any_of", "optional": True, "alternatives": [
        {"type": "browser", "do": "goto", "url": "{site.base_url}/a/"},
        {"type": "browser", "do": "goto", "url": "{site.base_url}/b/"}]}]
    p["output"] = {"x": {"value": 1}}

    def on_goto(sid, url):
        raise ap.LocalStop("url_blocked", "blocked", step=sid)
    r = ap.ActionRunner(p, {"profile": "ana"}, site={"base_url": site.base}, login="report", on_goto=on_goto)
    with pytest.raises(ap.LocalStop, match="blocked"):
        r.run_in_context(context, allow_all)


@pytest.mark.browser
def test_after_goto_at_the_end_stops_before_the_output_is_built(site, context):
    def after(sid, url, now):
        if sid is None:
            raise ap.LocalStop("off_site_redirect", "ended off the site", evidence={"url": url, "final_url": now})
    r = ap.ActionRunner(plan(), {"profile": "ana", "keywords": "x"}, site={"base_url": site.base}, login="report",
                        after_goto=after)
    with pytest.raises(ap.LocalStop) as ei:
        r.run_in_context(context, allow_all)
    assert ei.value.code == "off_site_redirect" and ei.value.step is None
    assert r.ctx["output"] == {}


@pytest.mark.browser
def test_the_allowed_predicate_and_block_globs_route_the_tab(site, context):
    p = plan(block=["**/api/a.json"])
    r = ap.ActionRunner(p, {"profile": "ana", "keywords": "x"}, site={"base_url": site.base}, login="report")
    p["steps"].append({"id": "settle", "type": "browser", "do": "wait", "ms": 800})
    r.run_in_context(context, lambda url: "/other/" not in url)
    assert "/api/a.json" not in site.hits and "/other/n.json" not in site.hits
    assert "/api/b.json" in site.hits


@pytest.mark.browser
def test_check_condition_on_a_page(site, context):
    page = context.new_page()
    try:
        page.goto(f"{site.base}/feed/")
        cond = step(plan(), "session")["logged_in"]
        assert ap.check_condition(page, cond) is True
        assert ap.check_condition(page, {"url_contains": "{site.base_url}/feed"}, site={"base_url": site.base})
        with pytest.raises(PlanError):
            ap.check_condition(page, {"url_contains": "{site.base_url}/feed"})          # no site to fill it
        with pytest.raises(PlanError):
            ap.check_condition(page, {"nonsense": 1})
        site.signed_in = False
        page.goto(f"{site.base}/feed/")
        assert ap.check_condition(page, cond) is False
        assert ap.check_condition(page, cond, timeout_ms=400) is False
        page.goto(f"{site.base}/login")                                 # `unless` answers "no" early
        t0 = time.monotonic()
        assert ap.check_condition(page, cond, timeout_ms=5000) is False
        assert time.monotonic() - t0 < 2
        site.signed_in = True
        page.goto(f"{site.base}/feed/")
        assert ap.check_condition(page, {"url_contains": "/feed/"}, timeout_ms=5000) is True
        page.close()
        assert ap.check_condition(page, cond) is False                  # a page that went away is false
    finally:
        if not page.is_closed():
            page.close()


def _calls_plan(path: str, capture: list) -> dict:
    p = plan(capture=capture)
    p["steps"] = [{"id": "open", "type": "browser", "do": "goto", "url": "{site.base_url}" + path},
                  {"id": "settle", "type": "browser", "do": "wait_for", "target": {"css": "#done"},
                   "timeout_ms": 10000},
                  {"id": "drain", "type": "browser", "do": "wait", "ms": 300}]
    p["output"] = {"x": {"value": 1}}
    return p


@pytest.mark.browser
def test_capture_keeps_at_most_20_calls_across_entries(site, context):
    # three entries whose own maxima add up to 45, against 30 matching calls: 20 kept in all
    cap = [{"url": "**/api/m1*.json", "max": 20}, {"url": "**/api/m2*.json", "max": 20},
           {"url": "**/api/m*.json", "max": 5}]
    r = ap.ActionRunner(_calls_plan("/many/", cap), {"profile": "ana"}, site={"base_url": site.base},
                        login="report")
    r.run_in_context(context, allow_all)
    assert sum(1 for h in site.hits if h.startswith("/api/m")) == 30     # the page did make every call
    assert len(r.calls) == ap.MAX_CAPTURE_CALLS == 20
    assert len({c["url"] for c in r.calls}) == 20


@pytest.mark.browser
def test_a_captured_body_over_500_kb_is_kept_as_null(site, context):
    r = ap.ActionRunner(_calls_plan("/bigcall/", [{"url": "**/api/**"}]), {"profile": "ana"},
                        site={"base_url": site.base}, login="report")
    r.run_in_context(context, allow_all)
    by = {urlsplit(c["url"]).path: c for c in r.calls}
    assert set(by) == {"/api/big.json", "/api/small.json"}
    assert by["/api/big.json"]["response"] is None
    assert by["/api/big.json"]["status"] == 200 and by["/api/big.json"]["content_type"] == "application/json"
    assert json.loads(by["/api/small.json"]["response"]) == {"path": "/api/small.json"}


@pytest.mark.browser
def test_check_condition_is_true_when_the_target_is_visible_even_if_unless_also_holds(site, context):
    # documents the existing order: the target is looked at first, so `unless` only answers "no" while the
    # target is absent
    page = context.new_page()
    try:
        page.goto(f"{site.base}/both/")
        cond = {"visible": {"css": "#global-nav"}, "unless": {"visible": {"text": "Sign in"}}}
        assert ap.check_condition(page, cond) is True
        assert ap.check_condition(page, cond, timeout_ms=2000) is True
    finally:
        page.close()
