"""The Phase 3 engine in a real headless Chromium (spec/local-runner.md P3.4, P3.5): pace before every page action,
usage and the page budget, the session cookie checks, the safety latches and the classifier on real pages, scroll
steps, the new extract field options, a registered collector's CollectEnv, and cancel during a pace.

Every test runs `ActionRunner.run_in_context` in a persistent context on a temporary profile, against small pages
served by http.server on 127.0.0.1 (run with `-m browser`). Nothing here contacts a real site."""
import threading
import time
import types
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlsplit

import pytest

from scraper0.core import action_plans as ap
from scraper0.core import collectors
from scraper0.core.plans import PlanError

pytestmark = pytest.mark.browser

COOKIE = "zq_at"
SLOW_S = 3.0                                     # longer than the slow-page tests' step timeout
COOKIE_VALUE = "s3ss10nv4lu3" * 3


class Site:
    """Small pages on 127.0.0.1; every hit is recorded with the time.monotonic() it arrived."""

    def __init__(self):
        self.hits: list[tuple[str, float]] = []
        site = self

        class H(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def do_GET(self):  # noqa: N802
                site.hits.append((self.path, time.monotonic()))
                path = urlsplit(self.path).path
                status, headers, ctype = 200, [], "text/html; charset=utf-8"
                if path == "/redir":
                    status, headers, body = 302, [("Location", "/checkpoint/challenge/")], ""
                elif path == "/redir-slow":
                    status, headers, body = 302, [("Location", "/checkpoint/slow/")], ""
                elif path == "/redir-slow429":
                    status, headers, body = 302, [("Location", "/held")], ""
                elif path == "/held":            # a 429 document whose DOMContentLoaded waits on a slow script
                    status, body = 429, ('<html><head><title>Wait</title><script src="/slow.js"></script></head>'
                                         '<body><p>slow down</p></body></html>')
                elif path == "/slow.js":         # holds the parser: the page committed, its load has not
                    time.sleep(SLOW_S)
                    ctype, body = "application/javascript", ""
                elif path == "/api/throttled":
                    status, ctype, body = 429, "application/json", "{}"
                elif path.startswith("/api/"):
                    ctype, body = "application/json", "{}"
                elif path == "/forbidden":
                    status, body = 403, "<html><head><title>Nope</title></head><body><p>forbidden</p></body></html>"
                elif path == "/drop":
                    headers = [("Set-Cookie", f"{COOKIE}=; Max-Age=0; Path=/")]
                    body = "<html><head><title>Bye</title></head><body><main>bye</main></body></html>"
                else:
                    body = site.page(path)
                data = body.encode()
                self.send_response(status)
                for k, v in headers:
                    self.send_header(k, v)
                self.send_header("Content-Type", ctype)
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), H)
        self.base = f"http://127.0.0.1:{self.httpd.server_address[1]}"
        threading.Thread(target=self.httpd.serve_forever, daemon=True).start()

    def paths(self) -> list[str]:
        return [p for p, _ in self.hits if not p.startswith("/favicon")]

    def page(self, path: str) -> str:
        if path == "/captcha-slow":          # the captcha frame is in the DOM; DOMContentLoaded waits on a script
            return ('<html><head><title>Check</title></head><body><iframe src="/frames/captcha.html"></iframe>'
                    '<script src="/slow.js"></script><p>more</p></body></html>')
        if path == "/held-ok":
            return ('<html><head><title>Fine</title><script src="/slow.js"></script></head>'
                    '<body><p>fine</p></body></html>')
        if path == "/checkpoint/slow/":
            return ('<html><head><title>Security check</title><script src="/slow.js"></script></head>'
                    '<body><p>verify</p></body></html>')
        if path == "/captcha":
            return ('<html><head><title>Check</title></head><body><main>Let us check</main>'
                    '<iframe src="/frames/captcha.html"></iframe></body></html>')
        if path == "/bg429":
            return ('<html><head><title>Feed</title></head><body><main>feed</main>'
                    '<script>fetch("/api/throttled").catch(() => null);</script></body></html>')
        if path == "/text":
            return ("<html><head><title>  Contoso | Company Page  </title></head><body><main>\n"
                    "<h1>  Contoso\n   Ltd  </h1>\n<p>About   us</p><p>About us</p>\n<p></p><p>Software   Development</p>"
                    "\n</main></body></html>")
        # a tall page with a button that records clicks and a wheel listener
        return f"""<html><head><title>Page {path}</title></head><body style="margin:0">
          <main><h1>Hello</h1><button id="b" onclick="fetch('/api/clicked')">Go</button>
          <div id="ok">ok</div><div style="height:6000px">tall</div></main></body></html>"""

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
        ctx = pw.chromium.launch_persistent_context(str(tmp_path / "profile"), headless=True,
                                                    viewport={"width": 1000, "height": 800})
        try:
            yield ctx
        finally:
            ctx.close()


def signed_in(context, site) -> None:
    context.add_cookies([{"name": COOKIE, "value": COOKIE_VALUE, "url": site.base}])


def allow_all(url: str) -> bool:
    return True


SAFETY = {"session_cookie": COOKIE, "same_site": "domain", "rate_limit_statuses": [429, 999],
          "throttle_403_paths": ["/api/"],
          "url_rules": [{"kind": "captcha", "segment_contains": "captcha"},
                        {"kind": "logout", "first_segment": ["login", "authwall"]},
                        {"kind": "checkpoint", "first_segment": ["checkpoint"]}],
          "markers": {"captcha": ["iframe[src*='captcha' i]"], "logout": ["input#username"]},
          "http_error": "stop"}


def plan(steps, output=None, **over) -> dict:
    p = {"plan_version": 1, "kind": "action", "mode": "lookup", "inputs": {"n": {"type": "integer", "default": 3}},
         "steps": steps,
         "output": output or {"loads": {"from": "usage.page_loads", "type": "int"}}}
    p.update(over)
    return p


def goto(sid: str, path: str, **kw) -> dict:
    return {"id": sid, "type": "browser", "do": "goto", "url": "{site.base_url}" + path,
            "wait_until": "domcontentloaded", **kw}


def runner(p, site, **kw) -> ap.ActionRunner:
    return ap.ActionRunner(p, {}, site={"base_url": site.base}, login="report", **kw)


# ------------------------------------------------------------------ pace

def test_pace_waits_are_within_bounds_and_before_each_page_action(site, context, monkeypatch):
    from playwright.sync_api import Locator, Mouse, Page
    events: list[tuple] = []

    def recording(cls, name):
        orig = getattr(cls, name)

        def wrapped(self, *a, **k):
            events.append(("action", name))
            return orig(self, *a, **k)
        monkeypatch.setattr(cls, name, wrapped)
    recording(Page, "goto")
    recording(Locator, "click")
    recording(Mouse, "wheel")
    p = plan([goto("open", "/a/"),
              {"id": "click", "type": "browser", "do": "click", "target": {"css": "#b"}},
              {"id": "scroll", "type": "browser", "do": "scroll", "px": [600, 900], "times": 2},
              goto("next", "/b/")],
             pace={"min_ms": 3000, "max_ms": 9000})
    r = runner(p, site, pace_scale=0.01)
    waits: list[int] = []
    orig_delay = r._pacer.delay_ms

    def delay():
        ms = orig_delay()
        waits.append(ms)
        return ms
    r._pacer.delay_ms = delay
    orig_pace = r._pace

    def pace(kind="action"):
        t0 = time.monotonic()
        orig_pace(kind)
        events.append(("pace", kind, time.monotonic() - t0))
    r._pace = pace
    out = r.run_in_context(context, allow_all)
    assert out == {"loads": 2}
    assert r.usage == {"page_loads": 2, "scrolls": 2, "expands": 0, "menus": 0}
    # 2 gotos + 1 click + 2 scroll gestures, each paced, every wait within the scaled bounds
    assert len(waits) == 5 and all(30 <= w <= 90 for w in waits)
    paced = [e for e in events if e[0] == "pace"]
    assert all(0.025 <= e[2] < 1.0 for e in paced)
    # compress each scroll gesture's wheel steps into one action, then: every action right after a pace
    seq: list[tuple] = []
    for e in events:
        if e == ("action", "wheel") and seq and seq[-1] == ("action", "wheel"):
            continue
        seq.append(e)
    actions = [i for i, e in enumerate(seq) if e[0] == "action"]
    assert [seq[i][1] for i in actions] == ["goto", "click", "wheel", "wheel", "goto"]
    assert all(seq[i - 1][0] == "pace" for i in actions)


def test_a_plan_without_pace_does_not_wait(site, context):
    r = runner(plan([goto("open", "/a/"), goto("next", "/b/")]), site)
    t0 = time.monotonic()
    r.run_in_context(context, allow_all)
    assert time.monotonic() - t0 < 5 and r._pacer is None


# ------------------------------------------------------------------ usage and the page budget

def test_page_loads_count_every_goto_including_a_failing_one(site, context):
    p = plan([goto("open", "/a/"), {"id": "dead", "type": "browser", "do": "goto", "url": "http://127.0.0.1:1/x",
                                    "timeout_ms": 5000}])
    r = runner(p, site)
    with pytest.raises(PlanError) as e:
        r.run_in_context(context, allow_all)
    assert not isinstance(e.value, ap.LocalStop)
    assert r.usage["page_loads"] == 2


def test_a_goto_past_the_budget_stops_with_partial_output(site, context):
    p = plan([goto("open", "/text"),
              {"id": "page", "type": "extract", "target": {"css": "main"}, "fields": {"h": {"css": "h1", "whitespace": "collapse"}}},
              goto("next", "/b/")],
             output={"h": {"from": "vars.page.h", "required": True}, "loads": {"from": "usage.page_loads", "type": "int"},
                     "later": {"from": "vars.never", "required": True}})
    r = runner(p, site, budget_page_loads=1)
    with pytest.raises(ap.LocalStop) as e:
        r.run_in_context(context, allow_all)
    assert e.value.code == "page_budget" and e.value.step == "next"
    assert e.value.partial == {"h": "Contoso Ltd", "loads": 1, "later": None}
    assert r.usage["page_loads"] == 1
    assert "/b/" not in site.paths()


def test_a_budget_of_zero_opens_nothing(site, context):
    r = runner(plan([goto("open", "/a/")]), site, budget_page_loads=0)
    with pytest.raises(ap.LocalStop) as e:
        r.run_in_context(context, allow_all)
    assert e.value.code == "page_budget" and e.value.partial is None
    assert site.paths() == []


# ------------------------------------------------------------------ the session cookie

def test_no_session_cookie_before_the_first_goto_opens_nothing(site, context):
    r = runner(plan([goto("open", "/a/")], safety=SAFETY), site)
    with pytest.raises(ap.LocalStop) as e:
        r.run_in_context(context, allow_all)
    assert e.value.code == "runner_session_missing"
    assert r.usage["page_loads"] == 0 and e.value.partial is None
    assert site.paths() == []
    assert COOKIE not in e.value.message


def test_the_cookie_removed_mid_run_is_needs_login(site, context):
    signed_in(context, site)
    r = runner(plan([goto("open", "/a/"), goto("drop", "/drop"), goto("next", "/b/")], safety=SAFETY), site)
    with pytest.raises(ap.LocalStop) as e:
        r.run_in_context(context, allow_all)
    assert e.value.code == "runner_needs_login" and e.value.step == "drop"
    assert e.value.partial == {"loads": 2}
    assert "/b/" not in site.paths()


def test_signed_in_with_the_safety_block_runs(site, context):
    signed_in(context, site)
    r = runner(plan([goto("open", "/a/"), goto("next", "/b/")], safety=SAFETY), site)
    assert r.run_in_context(context, allow_all) == {"loads": 2}


# ------------------------------------------------------------------ safety stops on real pages

def test_a_429_on_a_background_fetch_latches_and_stops_at_the_next_check(site, context):
    signed_in(context, site)
    p = plan([goto("open", "/bg429"), {"id": "rest", "type": "pace", "min_ms": 1500, "max_ms": 1600},
              goto("next", "/b/")], safety=SAFETY)
    r = runner(p, site)
    with pytest.raises(ap.LocalStop) as e:
        r.run_in_context(context, allow_all)
    assert e.value.code == "site_rate_limited" and e.value.step in ("open", "rest")
    assert "a rate limit (HTTP 429)" in e.value.message
    assert e.value.partial == {"loads": 1}
    assert "/b/" not in site.paths()


def test_a_redirect_to_a_checkpoint_is_site_checkpoint(site, context):
    signed_in(context, site)
    r = runner(plan([goto("open", "/redir"), goto("next", "/b/")], safety=SAFETY), site)
    with pytest.raises(ap.LocalStop) as e:
        r.run_in_context(context, allow_all)
    assert e.value.code == "site_checkpoint" and e.value.step == "open"
    assert e.value.evidence["url"] == site.base + "/checkpoint/challenge/"
    assert "/b/" not in site.paths()


def test_a_checkpoint_that_latched_then_a_goto_timeout_is_still_site_checkpoint(site, context):
    """B1: the latch fired on the redirect's commit, then page.goto timed out waiting for DOMContentLoaded: the
    safety stop wins over the step's timeout, so the server sets the cool-down."""
    signed_in(context, site)
    p = plan([goto("open", "/a/"), goto("slow", "/redir-slow", timeout_ms=1500), goto("next", "/b/")],
             safety=SAFETY)
    r = runner(p, site)
    with pytest.raises(ap.LocalStop) as e:
        r.run_in_context(context, allow_all)
    assert e.value.code == "site_checkpoint" and e.value.step == "slow"
    assert e.value.kind == "checkpoint"
    assert e.value.evidence["url"] == site.base + "/checkpoint/slow/"
    assert e.value.partial == {"loads": 2}
    assert r.usage["page_loads"] == 2
    assert "Timeout" not in e.value.message
    assert "/b/" not in site.paths()


def test_a_redirect_to_a_slow_429_page_that_times_out_is_site_rate_limited(site, context):
    signed_in(context, site)
    p = plan([goto("open", "/redir-slow429", timeout_ms=1500), goto("next", "/b/")], safety=SAFETY)
    r = runner(p, site)
    with pytest.raises(ap.LocalStop) as e:
        r.run_in_context(context, allow_all)
    assert e.value.code == "site_rate_limited" and e.value.step == "open"
    assert "a rate limit (HTTP 429)" in e.value.message
    assert e.value.partial == {"loads": 1}
    assert "/b/" not in site.paths()


def test_a_captcha_page_whose_goto_times_out_is_site_captcha(site, context):
    """No latch (no URL rule, status 200): the classifier runs on the committed page after the goto raised."""
    signed_in(context, site)
    p = plan([goto("open", "/captcha-slow", timeout_ms=1500), goto("next", "/b/")], safety=SAFETY)
    r = runner(p, site)
    with pytest.raises(ap.LocalStop) as e:
        r.run_in_context(context, allow_all)
    assert e.value.code == "site_captcha" and e.value.step == "open"
    assert e.value.partial == {"loads": 1}
    assert "/b/" not in site.paths()


def test_a_plain_goto_timeout_without_a_safety_page_stays_a_plan_error(site, context):
    signed_in(context, site)
    p = plan([goto("open", "/a/"), goto("slow", "/held-ok", timeout_ms=1500)], safety=SAFETY)
    r = runner(p, site)
    with pytest.raises(PlanError) as e:
        r.run_in_context(context, allow_all)
    assert not isinstance(e.value, ap.LocalStop)
    assert "Timeout" in str(e.value)


def test_an_optional_last_goto_that_latched_and_timed_out_does_not_succeed(site, context):
    signed_in(context, site)
    p = plan([goto("open", "/a/"), goto("slow", "/redir-slow", timeout_ms=1500, optional=True)], safety=SAFETY)
    r = runner(p, site)
    with pytest.raises(ap.LocalStop) as e:
        r.run_in_context(context, allow_all)
    assert e.value.code == "site_checkpoint"
    assert e.value.partial == {"loads": 2}


def test_a_cancel_after_a_latch_is_the_safety_stop(site, context):
    """A latched safety page outranks a cancel noticed by the same failure: the cool-down must still be set."""
    signed_in(context, site)
    p = plan([goto("open", "/a/"), goto("slow", "/redir-slow", timeout_ms=1500)], safety=SAFETY)
    r = runner(p, site)

    def cancel():
        time.sleep(0.8)
        r.cancelled = True
    threading.Thread(target=cancel, daemon=True).start()
    with pytest.raises(ap.LocalStop) as e:
        r.run_in_context(context, allow_all)
    assert e.value.code == "site_checkpoint"
    assert e.value.partial == {"loads": 2}


def test_a_captcha_iframe_is_site_captcha(site, context):
    signed_in(context, site)
    r = runner(plan([goto("open", "/captcha", wait_until="load")], safety=SAFETY), site)
    with pytest.raises(ap.LocalStop) as e:
        r.run_in_context(context, allow_all)
    assert e.value.code == "site_captcha"
    assert e.value.evidence.get("title") == "Check"


def test_a_403_document_with_http_error_stop_is_site_http_error(site, context):
    signed_in(context, site)
    r = runner(plan([goto("open", "/forbidden")], safety=SAFETY), site)
    with pytest.raises(ap.LocalStop) as e:
        r.run_in_context(context, allow_all)
    assert e.value.code == "site_http_error" and "HTTP 403" in e.value.message


def test_a_403_document_with_http_error_continue_lets_the_plans_expect_decide(site, context):
    signed_in(context, site)
    steps = [goto("open", "/forbidden"),
             {"id": "found", "type": "expect", "visible": {"css": "#ok"}, "timeout_ms": 500,
              "message": "the page is not there"}]
    r = runner(plan(steps, safety=dict(SAFETY, http_error="continue")), site)
    with pytest.raises(PlanError) as e:
        r.run_in_context(context, allow_all)
    assert not isinstance(e.value, ap.LocalStop)
    assert "the page is not there" in str(e.value)
    ok = runner(plan([goto("open", "/forbidden")], safety=dict(SAFETY, http_error="continue")), site)
    assert ok.run_in_context(context, allow_all) == {"loads": 1}


# ------------------------------------------------------------------ scroll and extract fields

def test_scroll_steps_scroll_the_page_and_count(site, context):
    p = plan([goto("open", "/a/"),
              {"id": "scroll", "type": "browser", "do": "scroll", "px": [700, 800], "times": 2, "hover": "main"},
              {"id": "where", "type": "extract", "fields": {"title": {"page": "title"}}}],
             output={"scrolls": {"from": "usage.scrolls", "type": "int"}})
    r = runner(p, site, pace_scale=0.01)
    seen: dict = {}
    orig = r._after_action

    def after():
        seen["y"] = r.page.evaluate("window.scrollY")
        orig()
    r._after_action = after
    assert r.run_in_context(context, allow_all) == {"scrolls": 2}
    assert seen["y"] >= 1200


def test_whitespace_max_chars_and_page_fields(site, context):
    p = plan([goto("open", "/text"),
              {"id": "page", "type": "extract", "target": [{"css": "main"}, {"css": "body"}],
               "fields": {"text": {"text": True, "whitespace": "lines", "max_chars": 20000, "required": True},
                          "short": {"text": True, "whitespace": "collapse", "max_chars": 11},
                          "name": {"css": "h1", "whitespace": "collapse"},
                          "title": {"page": "title", "max_chars": 7}, "url": {"page": "url"}}}],
             output={k: {"from": f"vars.page.{k}"} for k in ("text", "short", "name", "title", "url")})
    out = runner(p, site).run_in_context(context, allow_all)
    assert out["text"] == "Contoso Ltd\nAbout us\nSoftware Development"
    assert out["short"] == "Contoso Ltd"
    assert out["name"] == "Contoso Ltd"
    assert out["title"] == "Contoso"
    assert out["url"] == site.base + "/text"


# ------------------------------------------------------------------ a registered collector

def test_a_registered_collector_gets_a_working_collect_env(site, context):
    seen: dict = {}

    def collect(env):
        seen.update(page_url=env.page_url, base_url=env.base_url, today=env.today, limits=env.limits,
                    selectors=env.selectors, left=env.time_left(), jitter=env.jitter_ms(1000), r=env.randint(1, 1))
        env.pace("action")
        env.pace("short")
        env.wheel(900)
        env.wait_ms(50)
        env.latch()
        env.checkpoint()
        env.count("expands")
        env.count("menus")
        env.note("scrolled", {"scrolls": 1})
        seen["y"] = env.page.evaluate("window.scrollY")
        env.publish({"posts": [{"text": "first"}]})
        return {"posts": [{"text": "first"}, {"text": "second"}], "stop_reason": "cap"}
    collectors.register("test_env", types.SimpleNamespace(collect=collect))
    try:
        p = plan([goto("open", "/a/"),
                  {"id": "posts", "type": "collect", "collector": "test_env", "into": "feed",
                   "limits": {"max_posts": "{input.n}", "fixed": 2}, "selectors": {"card": "div.card"}}],
                 output={"posts": {"from": "vars.feed.posts", "type": "list"},
                         "stop_reason": {"from": "vars.feed.stop_reason"},
                         "loads": {"from": "usage.page_loads", "type": "int"}},
                 pace={"min_ms": 500, "max_ms": 600}, safety=SAFETY)
        signed_in(context, site)
        notes: list = []
        r = ap.ActionRunner(p, {"n": 5}, site={"base_url": site.base}, login="report", pace_scale=0.01,
                            deadline_s=120, progress=lambda m, d=None: notes.append((m, d)))
        out = r.run_in_context(context, allow_all)
    finally:
        collectors.unregister("test_env")
    assert out == {"posts": [{"text": "first"}, {"text": "second"}], "stop_reason": "cap", "loads": 1}
    assert seen["page_url"] == site.base + "/a/" and seen["base_url"] == site.base
    assert seen["limits"] == {"max_posts": 5, "fixed": 2} and seen["selectors"] == {"card": "div.card"}
    assert seen["today"].isoformat() == ap.today_ist()
    assert 60 < seen["left"] <= 120 and 6 <= seen["jitter"] <= 16 and seen["r"] == 1
    assert seen["y"] > 0
    assert r.usage == {"page_loads": 1, "scrolls": 1, "expands": 1, "menus": 1}
    assert ("scrolled", {"scrolls": 1, "step": "posts"}) in notes


def test_publish_then_a_stop_gives_partial(site, context):
    def collect(env):
        env.publish({"posts": [{"text": "read before the stop"}], "stop_reason": None})
        env.page.evaluate("fetch('/api/throttled').catch(() => null)")
        for _ in range(40):
            env.wait_ms(100)                      # the latch stops it
        raise AssertionError("the latch never stopped the collector")
    collectors.register("test_stop", types.SimpleNamespace(collect=collect))
    try:
        signed_in(context, site)
        p = plan([goto("open", "/a/"),
                  {"id": "posts", "type": "collect", "collector": "test_stop", "into": "feed", "limits": {},
                   "selectors": {}}],
                 output={"posts": {"from": "vars.feed.posts", "type": "list", "required": True},
                         "loads": {"from": "usage.page_loads", "type": "int"}},
                 safety=SAFETY)
        with pytest.raises(ap.LocalStop) as e:
            runner(p, site).run_in_context(context, allow_all)
    finally:
        collectors.unregister("test_stop")
    assert e.value.code == "site_rate_limited" and e.value.step == "posts"
    assert e.value.partial == {"posts": [{"text": "read before the stop"}], "loads": 1}


# ------------------------------------------------------------------ cancel

def test_cancel_during_a_pace_stops_within_300_ms(site, context):
    p = plan([goto("open", "/a/"), {"id": "rest", "type": "pace", "min_ms": 60000, "max_ms": 60000},
              goto("next", "/b/")])
    r = runner(p, site)
    when: dict = {}

    def cancel():
        time.sleep(1.0)
        when["t"] = time.monotonic()
        r.cancelled = True
    threading.Thread(target=cancel, daemon=True).start()
    with pytest.raises(ap.LocalStop) as e:
        r.run_in_context(context, allow_all)
    stopped = time.monotonic()
    assert e.value.code == "cancelled"
    assert stopped - when["t"] < 0.3
    assert e.value.partial == {"loads": 1}
    assert "/b/" not in site.paths()
