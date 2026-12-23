"""core/safety.py (spec/local-runner.md P3.5, A62): `validate`, the classifier's order on synthetic signals (row by
row of sales0's `classify_page` table), `same_site` domain versus origin, and the latches on fake response and
navigation events. Offline: the page and context are small fakes."""
import copy
import time

import pytest

from scraper0.core import safety
from scraper0.core.action_plans import LocalStop
from scraper0.core.plans import PlanError

BASE = "https://www.linkedin.com"

LINKEDIN = {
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
    "http_error": "stop",
}


class FakeFrame:
    def __init__(self, url, parent=None):
        self.url, self.parent_frame = url, parent


class FakePage:
    def __init__(self, url=BASE + "/feed/", captcha=False, logout=False, title="Feed"):
        self.url, self.captcha, self.logout, self._title = url, captcha, logout, title
        self.handlers: dict[str, list] = {}
        self.evaluated = 0

    def evaluate(self, js, arg):
        self.evaluated += 1
        assert set(arg) == {"captcha", "logout"}
        return {"captcha": self.captcha, "logout": self.logout}

    def title(self):
        return self._title

    def wait_for_timeout(self, ms):
        pass

    def on(self, event, f):
        self.handlers.setdefault(event, []).append(f)

    def remove_listener(self, event, f):
        self.handlers[event].remove(f)


class FakeContext:
    def __init__(self, cookies=None):
        self.cookies_list = cookies if cookies is not None else [{"name": "li_at", "value": "v" * 20, "expires": -1}]
        self.handlers: dict[str, list] = {}
        self.asked: list = []

    def cookies(self, urls):
        self.asked.append(urls)
        return self.cookies_list

    def on(self, event, f):
        self.handlers.setdefault(event, []).append(f)

    def remove_listener(self, event, f):
        self.handlers[event].remove(f)


class FakeResponse:
    def __init__(self, url, status):
        self.url, self.status = url, status


def guard(**over):
    spec = copy.deepcopy(LINKEDIN)
    spec.update(over)
    return safety.Guard(spec, BASE)


# ------------------------------------------------------------------ validate

def test_the_linkedin_block_validates_and_is_normalised():
    out = safety.validate(LINKEDIN)
    assert out["session_cookie"] == "li_at" and out["http_error"] == "stop"
    assert out["url_rules"][1]["first_segment"][0] == "login"


def test_defaults_fill_every_key():
    out = safety.validate({})
    assert out == {"session_cookie": None, "same_site": "origin", "rate_limit_statuses": [], "throttle_403_paths": [],
                   "url_rules": [], "markers": {"captcha": [], "logout": []}, "http_error": "continue"}


@pytest.mark.parametrize("mutate", [
    lambda s: s.update(unknown=1),
    lambda s: s.update(same_site="host"),
    lambda s: s.update(http_error="retry"),
    lambda s: s.update(session_cookie=""),
    lambda s: s.update(session_cookie="a b"),
    lambda s: s.update(rate_limit_statuses=[429, "999"]),
    lambda s: s.update(rate_limit_statuses=[True]),
    lambda s: s.update(rate_limit_statuses=[42]),
    lambda s: s.update(throttle_403_paths=["voyager"]),
    lambda s: s.update(url_rules=[{"kind": "logout", "first_segment": ["login"], "path_prefix": ["/m/"]}]),
    lambda s: s.update(url_rules=[{"kind": "logout"}]),
    lambda s: s.update(url_rules=[{"kind": "boom", "first_segment": ["x"]}]),
    lambda s: s.update(url_rules=[{"kind": "logout", "first_segment": []}]),
    lambda s: s.update(url_rules=[{"kind": "logout", "path_prefix": ["m/login"]}]),
    lambda s: s.update(url_rules=[{"kind": "captcha", "segment_contains": ""}]),
    lambda s: s.update(url_rules="checkpoint"),
    lambda s: s.update(markers={"captcha": []}),
    lambda s: s.update(markers={"other": ["x"]}),
    lambda s: s.update(markers=["x"]),
])
def test_malformed_blocks_are_plan_errors(mutate):
    spec = copy.deepcopy(LINKEDIN)
    mutate(spec)
    with pytest.raises(PlanError):
        safety.validate(spec)
    with pytest.raises(PlanError):
        safety.validate("stop")


def test_the_code_table():
    assert safety.CODES == {"session_missing": "runner_session_missing", "logout": "runner_needs_login",
                            "checkpoint": "site_checkpoint", "captcha": "site_captcha",
                            "rate_limited": "site_rate_limited", "http_error": "site_http_error"}


# ------------------------------------------------------------------ the classifier, row by row

@pytest.mark.parametrize("status", [429, 999])
def test_a_rate_limit_status_wins_over_everything(status):
    page = FakePage(BASE + "/checkpoint/challenge/", captcha=True, logout=True)
    assert guard().classify(page, status, FakeContext([])) == ("rate_limited", f"status:{status}")


def test_a_captcha_marker_comes_next():
    page = FakePage(BASE + "/checkpoint/challenge/", captcha=True, logout=True)
    assert guard().classify(page, 200, FakeContext([])) == ("captcha", "captcha_marker")


@pytest.mark.parametrize("path,kind", [
    ("/security/captcha-v2/", "captcha"),
    ("/login", "logout"), ("/login-submit", "logout"), ("/uas/login", "logout"), ("/authwall", "logout"),
    ("/signup/cold-join", "logout"), ("/signin", "logout"), ("/reg/join", "logout"),
    ("/checkpoint/lg/login-submit", "logout"), ("/checkpoint/rm/sign-in-another-account", "logout"),
    ("/m/login/", "logout"),
    ("/checkpoint/challenge/", "checkpoint"), ("/CHECKPOINT/challenge/x", "checkpoint"),
])
def test_each_url_rule(path, kind):
    g = guard()
    assert g.classify(FakePage(BASE + path), 200, FakeContext()) == (kind, f"path:{path}")
    assert g.classify_url(BASE + path) == kind


def test_url_rules_apply_in_order_captcha_before_checkpoint():
    assert guard().classify_url(BASE + "/checkpoint/captcha/") == "captcha"


def test_a_query_containing_login_does_not_match():
    g = guard()
    url = BASE + "/search/results/content/?keywords=login%20signin&origin=checkpoint"
    assert g.classify_url(url) is None
    assert g.classify(FakePage(url), 200, FakeContext()) == ("ok", "ok")


def test_the_session_cookie_missing_is_logout():
    g = guard()
    assert g.classify(FakePage(), 200, FakeContext([])) == ("logout", "no_cookie")
    assert g.classify(FakePage(), 200, FakeContext([{"name": "li_at", "value": "", "expires": -1}]))[0] == "logout"
    expired = [{"name": "li_at", "value": "v" * 20, "expires": time.time() - 10}]
    assert g.classify(FakePage(), 200, FakeContext(expired))[0] == "logout"
    other = [{"name": "JSESSIONID", "value": "v" * 20, "expires": -1}]
    assert g.classify(FakePage(), 200, FakeContext(other))[0] == "logout"
    later = [{"name": "li_at", "value": "v" * 20, "expires": time.time() + 3600}]
    assert g.classify(FakePage(), 200, FakeContext(later)) == ("ok", "ok")


def test_the_cookie_is_asked_for_the_base_url():
    ctx = FakeContext()
    guard().cookie_present(ctx)
    assert ctx.asked == [[BASE]]


def test_no_session_cookie_named_means_no_cookie_check():
    assert guard(session_cookie=None).cookie_present(FakeContext([])) is True
    g = safety.Guard({k: v for k, v in LINKEDIN.items() if k != "session_cookie"}, BASE)
    assert g.classify(FakePage(), 200, FakeContext([])) == ("ok", "ok")


def test_a_login_form_or_authwall_marker_is_logout():
    assert guard().classify(FakePage(logout=True), 200, FakeContext()) == ("logout", "logout_marker")


def test_a_404_is_an_http_error_and_200_is_ok():
    g = guard()
    assert g.classify(FakePage(), 404, FakeContext()) == ("http_error", "status:404")
    assert g.classify(FakePage(), 200, FakeContext()) == ("ok", "ok")
    assert g.classify(FakePage(), None, FakeContext()) == ("ok", "ok")


def test_markers_are_not_evaluated_when_none_are_named():
    page = FakePage()
    g = guard(markers={})
    assert g.classify(page, 200, FakeContext()) == ("ok", "ok")
    assert page.evaluated == 0


def test_a_failing_marker_read_counts_as_no_marker():
    class Broken(FakePage):
        def evaluate(self, js, arg):
            raise RuntimeError("Execution context was destroyed")
    assert guard().classify(Broken(), 200, FakeContext()) == ("ok", "ok")


# ------------------------------------------------------------------ check → LocalStop

@pytest.mark.parametrize("page,status,code", [
    (FakePage(BASE + "/checkpoint/challenge/"), 200, "site_checkpoint"),
    (FakePage(captcha=True), 200, "site_captcha"),
    (FakePage(), 429, "site_rate_limited"),
    (FakePage(BASE + "/login"), 200, "runner_needs_login"),
    (FakePage(), 403, "site_http_error"),
])
def test_check_raises_the_stop_of_the_verdict(page, status, code):
    with pytest.raises(LocalStop) as e:
        guard().check(page, FakeContext(), status)
    assert e.value.code == code
    assert e.value.evidence["url"].startswith(BASE)
    assert e.value.evidence.get("title") == "Feed"
    assert "li_at" not in e.value.message


def test_check_with_http_error_continue_lets_the_plan_decide():
    assert guard(http_error="continue").check(FakePage(), FakeContext(), 403) == "http_error"
    assert guard().check(FakePage(), FakeContext(), 200) == "ok"


def test_messages_name_the_kind_and_the_path_only():
    with pytest.raises(LocalStop) as e:
        guard().check(FakePage(BASE + "/checkpoint/challenge/?token=abc#x"), FakeContext(), 200)
    assert e.value.message == ("linkedin-com showed a security check (checkpoint) at /checkpoint/challenge/: the "
                               "runner stopped at once and opened nothing more. Resolve it in the runner's window.")
    assert e.value.evidence["url"] == BASE + "/checkpoint/challenge/"
    with pytest.raises(LocalStop) as e:
        guard().check(FakePage(), FakeContext(), 999)
    assert "a rate limit (HTTP 999)" in e.value.message


def test_before_goto_first_checks_only_the_cookie():
    g = guard()
    with pytest.raises(LocalStop) as e:
        g.before_goto(FakePage(), FakeContext([]), first=True)
    assert e.value.code == "runner_session_missing"
    g.latched = ("rate_limited", "status:429", BASE + "/voyager/api/x")
    g.before_goto(FakePage(), FakeContext(), first=True)          # the latch is not looked at before the first
    with pytest.raises(LocalStop) as e:
        g.before_goto(FakePage(), FakeContext(), first=False)
    assert e.value.code == "site_rate_limited"
    with pytest.raises(LocalStop) as e:
        guard().before_goto(FakePage(), FakeContext([]), first=False)
    assert e.value.code == "runner_needs_login"


# ------------------------------------------------------------------ same_site

def test_same_site_domain_takes_any_subdomain():
    g = guard(same_site="domain")
    for url in ("https://www.linkedin.com/x", "https://linkedin.com/x", "https://static.licdn.com.linkedin.com/a",
                "https://api.linkedin.com/voyager/api/x", "http://www.linkedin.com/x"):
        assert g.same_site(url), url
    for url in ("https://evil-linkedin.com/x", "https://linkedin.com.evil.org/x", "https://licdn.com/x",
                "ftp://www.linkedin.com/x", "https://www.linkedin.com:8443/x"):
        assert not g.same_site(url), url


def test_same_site_origin_takes_only_the_site_host():
    g = guard(same_site="origin")
    assert g.same_site("https://www.linkedin.com/x") and g.same_site("https://linkedin.com/x")
    assert not g.same_site("https://api.linkedin.com/voyager/api/x")
    assert not g.same_site("http://www.linkedin.com/x")             # no downgrade


@pytest.mark.parametrize("mode", ["origin", "domain"])
def test_an_address_with_a_port_is_that_exact_origin_in_both_modes(mode):
    g = safety.Guard(dict(LINKEDIN, same_site=mode), "http://127.0.0.1:8123")
    assert g.same_site("http://127.0.0.1:8123/voyager/api/x")
    assert not g.same_site("http://127.0.0.1:8124/x")
    assert not g.same_site("http://localhost:8123/x")
    assert not g.same_site("https://127.0.0.1:8123/x")


def test_url_rules_apply_to_same_site_urls_only():
    g = guard(same_site="origin")
    assert g.classify_url("https://other.example/checkpoint/x") is None
    assert g.classify_url("https://api.linkedin.com/checkpoint/x") is None


# ------------------------------------------------------------------ latches

def attached():
    g, ctx, page = guard(), FakeContext(), FakePage()
    g.attach(ctx, page)
    return g, ctx, page


def test_attach_and_detach_the_two_events():
    g, ctx, page = attached()
    assert len(ctx.handlers["response"]) == 1 and len(page.handlers["framenavigated"]) == 1
    g.detach()
    assert ctx.handlers["response"] == [] and page.handlers["framenavigated"] == []


def test_a_same_site_429_latches_and_the_first_wins():
    g, ctx, page = attached()
    ctx.handlers["response"][0](FakeResponse("https://www.linkedin.com/voyager/api/search?start=4", 200))
    assert g.latched is None
    ctx.handlers["response"][0](FakeResponse("https://www.linkedin.com/voyager/api/search?start=8", 429))
    page.handlers["framenavigated"][0](FakeFrame(BASE + "/checkpoint/challenge/"))
    ctx.handlers["response"][0](FakeResponse("https://www.linkedin.com/x", 999))
    assert g.latched[0:2] == ("rate_limited", "status:429")
    with pytest.raises(LocalStop) as e:
        g.check(FakePage(), ctx)
    assert e.value.code == "site_rate_limited"
    with pytest.raises(LocalStop):                     # never cleared within the run
        g.check_latch(page)


def test_an_off_site_429_is_ignored():
    g, ctx, _ = attached()
    ctx.handlers["response"][0](FakeResponse("https://ads.example.org/pixel", 429))
    assert g.latched is None


def test_a_403_latches_only_under_a_throttle_path():
    g, ctx, _ = attached()
    ctx.handlers["response"][0](FakeResponse("https://www.linkedin.com/static/app.js", 403))
    assert g.latched is None
    ctx.handlers["response"][0](FakeResponse("https://www.linkedin.com/voyager/api/feed", 403))
    assert g.latched[0] == "rate_limited"


def test_a_main_frame_navigation_to_a_rule_latches_and_a_sub_frame_does_not():
    g, _, page = attached()
    main = FakeFrame(BASE + "/feed/")
    page.handlers["framenavigated"][0](FakeFrame(BASE + "/checkpoint/challenge/", parent=main))
    assert g.latched is None
    page.handlers["framenavigated"][0](FakeFrame(BASE + "/feed/"))
    assert g.latched is None
    page.handlers["framenavigated"][0](FakeFrame(BASE + "/checkpoint/challenge/"))
    assert g.latched[0] == "checkpoint"
    page.handlers["framenavigated"][0](FakeFrame(BASE + "/login"))
    assert g.latched[0] == "checkpoint"                 # the first latch wins


def test_a_broken_event_object_never_raises():
    g, ctx, page = attached()
    ctx.handlers["response"][0](object())
    page.handlers["framenavigated"][0](object())
    assert g.latched is None


# ------------------------------------------------------------------ the site id named in login hints

@pytest.mark.parametrize("base_url", ["https://www.linkedin.com", "https://linkedin.com/", "http://127.0.0.1:55643",
                                      "http://www.example.co.uk:8080/x", "https://www.com", "https://Example.COM:443",
                                      "https://www.BÜCHER.de", "http://localhost:3001"])
def test_the_login_hint_site_id_is_the_servers(base_url):
    from scraper0.services.sites import parse_base_url
    assert safety._site_id_of(base_url) == parse_base_url(base_url)[0]


def test_login_hints_name_the_port_of_an_address():
    assert safety._site_id_of("https://www.linkedin.com") == "linkedin-com"
    assert safety._site_id_of("http://127.0.0.1:55643") == "127-0-0-1-55643"
    g = safety.Guard(dict(LINKEDIN, same_site="origin"), "http://127.0.0.1:55643")
    with pytest.raises(LocalStop) as e:
        g.before_goto(FakePage("http://127.0.0.1:55643/feed/"), FakeContext([]), first=True)
    assert e.value.code == "runner_session_missing"
    assert e.value.message.endswith("uv run scraper0 agent login 127-0-0-1-55643")
    with pytest.raises(LocalStop) as e:
        g.before_goto(FakePage("http://127.0.0.1:55643/feed/"), FakeContext([]), first=False)
    assert e.value.message.endswith("uv run scraper0 agent login 127-0-0-1-55643")
    with pytest.raises(LocalStop) as e:
        g.check(FakePage("http://127.0.0.1:55643/feed/", logout=True), FakeContext(), 200)
    assert e.value.message.endswith("uv run scraper0 agent login 127-0-0-1-55643")
    assert safety._site_id_of("not a url") == "not a url"                     # never raises
