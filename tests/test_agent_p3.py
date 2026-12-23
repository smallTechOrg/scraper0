"""Phase 3, the agent's half (spec/local-runner.md P3.4, P3.8, P3.9; roadmap "Slice A").

Offline: the real agent loop against `runner_fake` with fake browsers, `to_plan_wire` / `to_partial_wire` on built
outputs, and `LocalBrowser._run_plan` with a fake `ActionRunner` and a fake context (no Chrome is started). Never a
real website."""
import json
import types

import pytest
from runner_fake import BASE_URL, CODE, TOKEN, FakeRunnerServer, plan_job

from scraper0.agent import browser as browser_mod
from scraper0.agent import cli as agent_cli
from scraper0.agent import loop, plans, store
from scraper0.agent.browser import LocalBrowser, RenderError, clamp_pace_scale
from scraper0.agent.client import PLAN_LEVEL, AgentClient
from scraper0.agent.plans import (MAX_COLLECT_OUTPUT_BYTES, MAX_OUTPUT_BYTES, PlanRun, has_collect, to_partial_wire,
                                  to_plan_wire, usage_of)
from scraper0.core.action_plans import LocalStop
from scraper0.core.redact import Redactor

SECRET = "AQEDAR9xK2mPq7Lw4Zt8Vb3NcYh6JfGd"            # a session cookie value of the profile (token-like)
CSRF = "ajax:9876543210123456"
USAGE = {"page_loads": 1, "scrolls": 4, "expands": 3, "menus": 2}


@pytest.fixture
def server():
    return FakeRunnerServer().paired()


def client_for(server) -> AgentClient:
    return AgentClient(BASE_URL, TOKEN, http=server.http())


def a_run(**over) -> PlanRun:
    run = PlanRun(output={"handle": "williamhgates", "name": "Bill Gates"}, session="ok",
                  final_url="https://fixture.test/in/williamhgates/", calls=[],
                  stats={"outcomes": {"open": "ok"}, "ms": 5, "ai_calls": 0}, usage=dict(USAGE))
    for k, v in over.items():
        setattr(run, k, v)
    return run


class P3Browser:
    """A fake browser that takes Phase 3's `budget`, and whose profile has SECRET as a session cookie."""
    def __init__(self, run=None, error=None, secrets=(SECRET,)):
        self.run, self.error, self.secrets = run or a_run(), error, list(secrets)
        self.calls = []

    def render(self, url, timeout_s=75, block_resources=True):
        raise AssertionError("a plan job must not render")

    def cookie_secrets(self, url):
        return list(self.secrets)

    def run_plan(self, plan, input, base_url, timeout_s=90, progress=None, **kw):
        self.calls.append({"base_url": base_url, "timeout_s": timeout_s, **kw})
        if self.error:
            raise self.error
        return self.run


def raw_text(server) -> str:
    return b"\n".join(server.raw).decode("utf-8", "replace")


def feed_output(post_text: str, outer_html: str) -> dict:
    return {"search_url": "https://fixture.test/search/results/content/?keywords=ai",
            "posts": [{"source_ref": "urn:li:activity:7000000000000000001", "text": post_text,
                       "url": "https://fixture.test/feed/update/urn:li:activity:7000000000000000001/",
                       "raw_card": {"outer_html": outer_html, "outer_html_len": len(outer_html),
                                    "inner_text": post_text}}],
            "cards_found": 1, "stop_reason": "cap", "page_loads": 1}


# ------------------------------------------------------------------ the claim and the reports

def test_a_claim_declares_plan_level_3(server):
    assert loop.run_once(client_for(server), P3Browser()) is None
    [claim] = server.bodies("/claim")
    assert claim["plan_level"] == 3 == PLAN_LEVEL and claim["protocol"] == 1        # P5.10: level 3 since Phase 5


def test_a_level_2_job_is_never_handed_to_an_older_claim_and_the_next_job_still_is(server):
    server.add_job(plan_job("too-new"), plan_level=4)                 # a plan language this agent does not know
    server.add_job(plan_job("ok"), plan_level=2)
    browser = P3Browser()
    assert loop.run_once(client_for(server), browser) == "ok"
    assert server.jobs["too-new"]["status"] == "failed"
    assert server.jobs["too-new"]["error"]["code"] == "runner_outdated"
    assert server.jobs["ok"]["status"] == "succeeded" and len(browser.calls) == 1


def test_complete_carries_usage_and_the_done_line_names_page_loads(server, capsys):
    server.add_job(plan_job())
    loop.run_once(client_for(server), P3Browser())
    job = server.jobs["job1"]
    assert job["status"] == "succeeded" and job["usage"] == USAGE
    assert set(job["result"]) == {"output", "session", "final_url", "calls", "stats"}    # usage beside, not in it
    done = [line for line in capsys.readouterr().err.splitlines() if line.startswith("agent_job_done")]
    assert len(done) == 1 and "page_loads=1" in done[0]


def test_a_run_with_no_known_usage_reports_none(server):
    server.add_job(plan_job())
    loop.run_once(client_for(server), P3Browser(run=a_run(usage={})))
    assert server.jobs["job1"]["status"] == "succeeded" and server.jobs["job1"]["usage"] is None
    assert "usage" not in server.bodies("/complete")[0]               # no report: the server keeps the reservation


def test_fail_carries_usage_and_a_redacted_partial(server, capsys):
    html = f'<div class="card">hello {SECRET}<input type="hidden" name="csrfToken" value="{CSRF}"></div>'
    error = RenderError("site_checkpoint", "fixture-test showed a security check (checkpoint) at /checkpoint/x/: "
                        "the runner stopped at once and opened nothing more. Resolve it in the runner's window.",
                        {"url": "https://fixture.test/checkpoint/x/"}, step="posts",
                        partial=feed_output(f"a post that quotes {SECRET} in its text", html),
                        usage={"page_loads": 1, "scrolls": 2, "expands": 0, "menus": 0})
    server.add_job(plan_job(budget={"page_loads": 1}))
    loop.run_once(client_for(server), P3Browser(error=error))
    job = server.jobs["job1"]
    assert job["status"] == "failed" and job["error"]["code"] == "site_checkpoint" and job["error"]["step"] == "posts"
    assert job["usage"] == {"page_loads": 1, "scrolls": 2, "expands": 0, "menus": 0}
    post = job["partial"]["output"]["posts"][0]
    assert post["text"].startswith("a post that quotes") and SECRET not in post["text"]
    assert "hello" in post["raw_card"]["outer_html"] and CSRF not in post["raw_card"]["outer_html"]
    assert post["url"] == "https://fixture.test/feed/update/urn:li:activity:7000000000000000001/"     # content kept
    raw = raw_text(server)
    assert SECRET not in raw and CSRF not in raw                       # never on the wire, in any body
    err = capsys.readouterr().err
    assert "showed a security check (checkpoint)" in err and SECRET not in err
    assert "page_loads=1" in err and "error_code=site_checkpoint" in err


def test_a_partial_is_never_sent_for_an_off_site_or_blocked_stop():
    e = LocalStop("off_site_redirect", "left the site")
    e.partial = {"posts": [{"text": "x"}]}
    assert browser_mod._partial_of(e, "off_site_redirect") is None
    assert browser_mod._partial_of(e, "url_blocked") is None
    assert browser_mod._partial_of(e, "site_captcha") == {"posts": [{"text": "x"}]}


def test_a_failure_before_the_browser_reports_zero_page_loads(server):
    server.add_job(plan_job(plan=None))                               # invalid_plan: nothing was opened
    browser = P3Browser()
    loop.run_once(client_for(server), browser)
    job = server.jobs["job1"]
    assert job["error"]["code"] == "invalid_plan" and browser.calls == []
    assert job["usage"] == {"page_loads": 0, "scrolls": 0, "expands": 0, "menus": 0} and job["partial"] is None


def test_a_cancel_returns_the_partial_output(server):
    error = RenderError("cancelled", "the job was cancelled while the plan was running",
                        partial={"posts": [{"text": "first post"}]}, usage={"page_loads": 1})
    server.add_job(plan_job())

    class Cancelled(P3Browser):
        def run_plan(self, *a, **kw):
            server.jobs["job1"]["cancel"] = True                     # cancelled while the plan ran
            return super().run_plan(*a, **kw)
    loop.run_once(client_for(server), Cancelled(error=error))
    job = server.jobs["job1"]
    assert job["status"] == "cancelled" and job["error"]["code"] == "cancelled"
    assert job["partial"] == {"output": {"posts": [{"text": "first post"}]}}
    assert job["usage"] == {"page_loads": 1, "scrolls": 0, "expands": 0, "menus": 0}


def test_a_partial_over_the_server_limit_is_dropped_and_the_failure_still_lands(server, monkeypatch):
    # an odd server that refuses this fail body as too large: the failure is sent again without the partial
    monkeypatch.setattr(plans, "MAX_COLLECT_OUTPUT_BYTES", 20_000_000)
    big = {"posts": [{"text": "lorem ipsum " * 1_000_000}]}           # 12 MB: over the fake's 10 MB fail cap
    error = RenderError("site_rate_limited", "a rate limit (HTTP 429)", partial=big, usage={"page_loads": 1})
    run = P3Browser(error=error)
    server.add_job(plan_job())
    monkeypatch.setattr(loop, "has_collect", lambda plan: True)
    loop.run_once(client_for(server), run)
    job = server.jobs["job1"]
    assert job["status"] == "failed" and job["error"]["code"] == "site_rate_limited" and job["partial"] is None
    assert any(c.get("too_large") for c in server.calls)               # the first try was refused (413)


# ------------------------------------------------------------------ the page budget

def test_the_jobs_page_budget_reaches_run_plan(server):
    server.add_job(plan_job(budget={"page_loads": 1, "day": "2026-12-23"}))
    browser = P3Browser()
    loop.run_once(client_for(server), browser)
    assert browser.calls[0]["budget"] == 1


def test_a_job_without_a_budget_runs_without_one(server):
    server.add_job(plan_job())                                        # queued by a Phase 2 server
    browser = P3Browser()
    loop.run_once(client_for(server), browser)
    assert "budget" not in browser.calls[0] and server.jobs["job1"]["status"] == "succeeded"


@pytest.mark.parametrize("budget", [{"page_loads": -1}, {"page_loads": True}, {"page_loads": "2"}, {}, 3])
def test_a_malformed_budget_is_refused_before_the_browser(server, budget):
    server.add_job(plan_job(budget=budget))
    browser = P3Browser()
    loop.run_once(client_for(server), browser)
    assert browser.calls == [] and server.jobs["job1"]["error"]["code"] == "invalid_plan"


def test_the_plans_own_time_limit_is_the_jobs(server):
    server.add_job(plan_job(options={"timeout_s": 900}, deadline_s=945))   # search_posts' run_timeout_s
    browser = P3Browser()
    loop.run_once(client_for(server), browser)
    assert browser.calls[0]["timeout_s"] == 900.0


# ------------------------------------------------------------------ size: 6 MB for a collect plan, trimmed

def big_feed(n: int, each: int, key: str = "outer_html") -> dict:
    posts = []
    for i in range(n):
        body = "lorem ipsum " * ((each - i * 20_000) // 12)            # card i is a little smaller than card i-1
        posts.append({"source_ref": f"urn:li:activity:{i}", "text": f"post {i}",
                      "raw_card": {key: body, "outer_html_len": len(body), "card_index": i}})
    return {"posts": posts, "cards_found": n}


def test_a_collect_output_over_6_mb_is_trimmed_largest_html_first():
    output = big_feed(8, 900_000)                                     # about 7 MB
    assert plans._size(output) > MAX_COLLECT_OUTPUT_BYTES
    wire = to_plan_wire(a_run(output=output, collect=True), Redactor([]))
    assert plans._size(wire["output"]) <= MAX_COLLECT_OUTPUT_BYTES
    cards = [p["raw_card"] for p in wire["output"]["posts"]]
    assert cards[0].get("trimmed") is True and "outer_html" not in cards[0]        # the largest went first
    assert "outer_html" in cards[-1] and "trimmed" not in cards[-1]                 # the smallest kept
    dropped = [i for i, c in enumerate(cards) if "outer_html" not in c]
    assert dropped == list(range(len(dropped)))                       # in size order, nothing more than needed
    assert all(c["outer_html_len"] > 0 and c["card_index"] == i for i, c in enumerate(cards))
    assert [p["text"] for p in wire["output"]["posts"]] == [f"post {i}" for i in range(8)]


def test_inner_text_is_dropped_when_dropping_the_html_is_not_enough():
    output = big_feed(8, 900_000, key="inner_text")
    wire = to_plan_wire(a_run(output=output, collect=True), Redactor([]))
    cards = [p["raw_card"] for p in wire["output"]["posts"]]
    assert plans._size(wire["output"]) <= MAX_COLLECT_OUTPUT_BYTES
    assert "inner_text" not in cards[0] and cards[0]["trimmed"] is True and "inner_text" in cards[-1]


def test_a_collect_output_that_cannot_be_trimmed_to_fit_is_result_too_large():
    output = {"posts": [{"text": "lorem ipsum " * 600_000}]}           # 7 MB of text, no raw_card to drop
    with pytest.raises(RenderError) as e:
        to_plan_wire(a_run(output=output, collect=True), Redactor([]))
    assert e.value.code == "result_too_large"


def test_a_7_mb_output_of_a_plan_without_a_collect_step_is_result_too_large(server):
    server.add_job(plan_job())
    run = a_run(output={"name": "lorem ipsum " * 600_000})
    loop.run_once(client_for(server), P3Browser(run=run))
    job = server.jobs["job1"]
    assert job["error"]["code"] == "result_too_large" and server.bodies("/complete") == []
    assert job["usage"] == USAGE                                       # what the run spent is still reported
    assert str(MAX_OUTPUT_BYTES) in job["error"]["message"]


def test_a_collect_output_is_trimmed_through_the_loop(server):
    server.add_job(plan_job())
    loop.run_once(client_for(server), P3Browser(run=a_run(output=big_feed(8, 900_000), collect=True)))
    job = server.jobs["job1"]
    assert job["status"] == "succeeded"
    assert job["result"]["output"]["posts"][0]["raw_card"]["trimmed"] is True


def test_a_partial_is_trimmed_like_a_result_and_dropped_when_it_cannot_fit():
    part = to_partial_wire(big_feed(8, 900_000), Redactor([]), collect=True)
    assert part["output"]["posts"][0]["raw_card"]["trimmed"] is True
    assert plans._size(part["output"]) <= MAX_COLLECT_OUTPUT_BYTES
    assert to_partial_wire({"name": "lorem ipsum " * 100_000}, Redactor([]), collect=False) is None   # over 1 MB
    assert to_partial_wire(None, Redactor([]), collect=True) is None
    assert to_partial_wire("x", Redactor([]), collect=True) is None


def test_the_output_passes_redactor_output():
    html = f'<p>ok</p><input type="hidden" name="csrfToken" value="{CSRF}">'
    wire = to_plan_wire(a_run(output={"card_html": html, "outer_html": html, "note": f"x {SECRET}"}),
                        Redactor([SECRET]))
    out = wire["output"]
    assert CSRF not in out["card_html"] and CSRF not in out["outer_html"] and "<p>ok</p>" in out["outer_html"]
    assert SECRET not in out["note"]


def test_has_collect_and_usage_of():
    assert has_collect({"steps": [{"id": "a", "type": "browser"}, {"id": "p", "type": "collect"}]})
    assert has_collect({"steps": [{"type": "browser", "alternatives": [[{"type": "collect"}]]}]})
    assert not has_collect({"steps": [{"type": "browser"}]}) and not has_collect(None)
    assert usage_of({"page_loads": 2, "scrolls": -1, "expands": True, "menus": "3", "x": 9}) == \
        {"page_loads": 2, "scrolls": 0, "expands": 0, "menus": 0}
    assert usage_of(None) == {"page_loads": 0, "scrolls": 0, "expands": 0, "menus": 0}


# ------------------------------------------------------------------ stop hints

STOPS = [
    ("site_checkpoint", "fixture-test showed a security check (checkpoint) at /checkpoint/challenge/: the runner "
                        "stopped at once and opened nothing more. Resolve it in the runner's window."),
    ("site_captcha", "fixture-test showed a captcha at /captcha/: the runner stopped at once and opened nothing more."),
    ("site_rate_limited", "fixture-test showed a rate limit (HTTP 429) at /search/: the runner stopped at once."),
    ("site_http_error", "fixture-test answered HTTP 403 at /search/results/content/: the runner stopped."),
    ("page_budget", "the job's page budget of 1 page load is used up: the runner opened nothing more."),
    ("runner_session_missing", "fixture-test: the profile has no li_at cookie: nothing was opened."),
]


@pytest.mark.parametrize("code, message", STOPS)
def test_each_stop_prints_its_hint_and_is_reported_with_its_code(server, capsys, code, message):
    server.add_job(plan_job())
    loop.run_once(client_for(server), P3Browser(error=RenderError(code, message, {"url": "https://fixture.test/x"},
                                                                  usage={"page_loads": 1})))
    job = server.jobs["job1"]
    assert job["error"]["code"] == code and job["error"]["message"] == message
    lines = capsys.readouterr().err.splitlines()
    hints = [line for line in lines if not line.startswith("agent_")]
    assert len(hints) == 1 and hints[0].startswith(message)
    if code == "runner_session_missing":
        assert "uv run scraper0 agent login fixture-test" in hints[0]


def test_a_logout_stop_keeps_the_phase_2_hint(server, capsys):
    server.add_job(plan_job())
    loop.run_once(client_for(server), P3Browser(error=RenderError(
        "runner_needs_login", "fixture-test showed a sign-in page at /authwall", usage={"page_loads": 1})))
    hint = browser_mod.NEEDS_LOGIN.format(site_id="fixture-test")
    assert server.jobs["job1"]["error"]["message"] == hint
    assert hint in capsys.readouterr().err


def test_a_plain_plan_failure_prints_no_hint(server, capsys):
    server.add_job(plan_job())
    loop.run_once(client_for(server), P3Browser(error=RenderError("plan_failed", "no h1 on the page")))
    assert [line for line in capsys.readouterr().err.splitlines() if not line.startswith("agent_")] == []


# ------------------------------------------------------------------ pace scale (A63)

def test_pace_scale_applies_only_to_allow_host_sites(tmp_path):
    b = LocalBrowser(tmp_path / "p", allow_hosts=("127.0.0.1:8765",), pace_scale=0.05)
    assert b.pace_scale_for("http://127.0.0.1:8765") == 0.05
    assert b.pace_scale_for("http://127.0.0.1:8766") == 1.0            # another port is another site
    assert b.pace_scale_for("https://www.linkedin.com") == 1.0
    assert b.pace_scale_for("not a url") == 1.0
    assert LocalBrowser(tmp_path / "q", pace_scale=0.05).pace_scale_for("http://127.0.0.1:8765") == 1.0
    assert LocalBrowser(tmp_path / "r", allow_hosts=("127.0.0.1:8765",)).pace_scale_for("http://127.0.0.1:8765") == 1.0
    assert (clamp_pace_scale(0.0001), clamp_pace_scale(5), clamp_pace_scale("x"), clamp_pace_scale(float("nan"))) == \
        (0.01, 1.0, 1.0, 1.0)


def test_pace_scale_never_applies_to_a_public_allow_host(tmp_path):
    # A63: even named as an --allow-host, a public host is paced in full
    b = LocalBrowser(tmp_path / "p", allow_hosts=("www.linkedin.com:443", "8.8.8.8:80", "127.0.0.1:8765"),
                     pace_scale=0.01)
    assert b.pace_scale_for("https://www.linkedin.com") == 1.0
    assert b.pace_scale_for("https://www.linkedin.com:443/feed/") == 1.0
    assert b.pace_scale_for("http://8.8.8.8") == 1.0
    assert b.pace_scale_for("http://127.0.0.1:8765") == 0.01
    assert b.scaled_hosts == frozenset({"127.0.0.1:8765"})


@pytest.mark.parametrize("host,local", [
    ("127.0.0.1:8765", True), ("127.9.9.9:1", True), ("localhost:3001", True), ("app.localhost:80", True),
    ("10.1.2.3:80", True), ("192.168.1.20:8080", True), ("172.16.0.5:80", True), ("169.254.1.1:80", True),
    ("[::1]:8080", True), ("[fd00::1]:80", True),
    ("www.linkedin.com:443", False), ("linkedin.com:443", False), ("8.8.8.8:80", False), ("1.1.1.1:443", False),
    ("[2606:4700::1111]:443", False), ("localhost.example.com:80", False), ("127.0.0.1.nip.io:80", False),
    ("", False), ("nonsense", False),
])
def test_is_local_host(host, local):
    assert browser_mod.is_local_host(host) is local


class FakeCtx:
    def __init__(self):
        self.pages = []
        self.routes = []

    def route(self, pattern, handler):
        self.routes.append(pattern)

    def unroute(self, pattern, handler):
        self.routes.remove(pattern)

    def cookies(self, urls=None):
        return [{"name": "li_at", "value": SECRET}]


def fake_runner(made: list, behaviour=None):
    class Runner:
        def __init__(self, plan, input, auth, **kw):
            made.append(kw)
            self.usage = {"page_loads": 0, "scrolls": 0, "expands": 0, "menus": 0}
            self.stats = types.SimpleNamespace(as_dict=lambda: {"outcomes": {}, "ms": 1}, failed_step=None,
                                               outcomes={})
            self.calls, self.final_url, self.cancelled = [], None, False

        def run_in_context(self, ctx, allowed):
            self.usage["page_loads"] += 1
            self.usage["scrolls"] += 2
            if behaviour is not None:
                behaviour(self)
            return {"posts": []}
    return Runner


def run_direct(monkeypatch, tmp_path, base_url, behaviour=None, budget=None, plan=None):
    import scraper0.core.action_plans as ap
    made: list = []
    monkeypatch.setattr(ap, "ActionRunner", fake_runner(made, behaviour))
    b = LocalBrowser(tmp_path / "p", allow_hosts=("127.0.0.1:8765",), pace_scale=0.05)
    w = browser_mod._Worker()
    w.ctx = FakeCtx()
    monkeypatch.setattr(b, "_call", lambda fn, *a, **k: fn(w))       # the worker thread, inline
    kw = {"budget": budget} if budget is not None else {}
    try:
        return b.run_plan(plan or {"steps": [{"id": "posts", "type": "collect"}]}, {}, base_url, timeout_s=60, **kw), made
    except RenderError as e:
        return e, made


def test_run_plan_gives_the_runner_its_budget_and_pace_scale(monkeypatch, tmp_path):
    run, made = run_direct(monkeypatch, tmp_path, "http://127.0.0.1:8765", budget=3)
    assert made[0]["budget_page_loads"] == 3 and made[0]["pace_scale"] == 0.05
    assert run.usage == {"page_loads": 1, "scrolls": 2, "expands": 0, "menus": 0} and run.collect is True
    run, made = run_direct(monkeypatch, tmp_path, "https://www.linkedin.com")
    assert made[0]["budget_page_loads"] is None and made[0]["pace_scale"] == 1.0         # never scaled
    run, made = run_direct(monkeypatch, tmp_path, "http://127.0.0.1:8765", plan={"steps": [{"type": "browser"}]})
    assert run.collect is False


def test_run_plan_turns_a_stop_into_a_render_error_with_partial_and_usage(monkeypatch, tmp_path):
    def stop(runner):
        e = LocalStop("site_captcha", "fixture showed a captcha", step="posts", evidence={"url": "http://x/captcha"})
        e.partial = {"posts": [{"text": "so far"}]}
        raise e
    e, _ = run_direct(monkeypatch, tmp_path, "http://127.0.0.1:8765", behaviour=stop)
    assert isinstance(e, RenderError) and e.code == "site_captcha" and e.step == "posts"
    assert e.partial == {"posts": [{"text": "so far"}]}
    assert e.usage == {"page_loads": 1, "scrolls": 2, "expands": 0, "menus": 0}

    def budget(runner):
        e = LocalStop("page_budget", "the page budget is used up", step="open")
        e.partial = None
        raise e
    e, _ = run_direct(monkeypatch, tmp_path, "http://127.0.0.1:8765", behaviour=budget, budget=1)
    assert e.code == "page_budget" and e.partial is None and e.usage["page_loads"] == 1

    def cancelled(runner):
        e = LocalStop("cancelled", "cancelled")
        e.partial = {"posts": [{"text": "one"}]}
        raise e
    e, _ = run_direct(monkeypatch, tmp_path, "http://127.0.0.1:8765", behaviour=cancelled)
    assert e.code == "cancelled" and e.partial == {"posts": [{"text": "one"}]}


def test_run_plan_reports_usage_on_a_plain_failure(monkeypatch, tmp_path):
    from scraper0.core.plans import PlanError

    def fails(runner):
        raise PlanError("step 'top': no h1")
    e, _ = run_direct(monkeypatch, tmp_path, "http://127.0.0.1:8765", behaviour=fails)
    assert e.code == "plan_failed" and e.usage["page_loads"] == 1 and e.partial is None


# ------------------------------------------------------------------ a cancel needs no note (P3.7)

def run_direct_stoppable(monkeypatch, tmp_path, behaviour, should_stop):
    import scraper0.core.action_plans as ap
    made: list = []
    monkeypatch.setattr(ap, "ActionRunner", fake_runner(made, behaviour))
    b = LocalBrowser(tmp_path / "p", allow_hosts=("127.0.0.1:8765",))
    w = browser_mod._Worker()
    w.ctx = FakeCtx()
    monkeypatch.setattr(b, "_call", lambda fn, *a, **k: fn(w))
    try:
        return b.run_plan({"steps": [{"id": "posts", "type": "collect"}]}, {}, "http://127.0.0.1:8765",
                          timeout_s=60, should_stop=should_stop)
    except RenderError as e:
        return e


def test_should_stop_reaches_the_runners_cancelled_flag_without_a_note(monkeypatch, tmp_path):
    flag = {"stop": False, "reads": 0}

    def should_stop():
        flag["reads"] += 1
        return flag["stop"]

    def collector_phase(runner):          # polls `cancelled` like the engine's wait slices; never emits a note
        assert runner.cancelled is False
        flag["stop"] = True               # the heartbeat thread learned of a cancel
        assert runner.cancelled is True
        flag["stop"] = False
        assert runner.cancelled is True   # once seen, it stays
        e = LocalStop("cancelled", "cancelled", step="posts")
        e.partial = {"posts": [{"text": "read before the cancel"}]}
        raise e
    e = run_direct_stoppable(monkeypatch, tmp_path, collector_phase, should_stop)
    assert isinstance(e, RenderError) and e.code == "cancelled"
    assert e.partial == {"posts": [{"text": "read before the cancel"}]} and e.usage["page_loads"] == 1
    assert flag["reads"] >= 2


def test_a_broken_stop_source_is_read_as_no_stop(monkeypatch, tmp_path):
    def should_stop():
        raise RuntimeError("boom")

    def phase(runner):
        assert runner.cancelled is False
        runner.cancelled = True           # a note's answer still stops it
        assert runner.cancelled is True
    run = run_direct_stoppable(monkeypatch, tmp_path, phase, should_stop)
    assert run.output == {"posts": []}


class SilentPlanBrowser(P3Browser):
    """A collector phase that emits no note: it only polls `should_stop`, as the engine's wait slices do."""
    def __init__(self, on_start=None, max_s=20.0):
        super().__init__()
        self.on_start, self.max_s, self.stopped_after = on_start, max_s, None

    def run_plan(self, plan, input, base_url, timeout_s=90, progress=None, budget=None, should_stop=None):
        import time
        self.calls.append({"should_stop": should_stop is not None})
        assert should_stop is not None, "the agent must hand run_plan its stop source"
        if self.on_start:
            self.on_start()
        t0 = time.monotonic()
        while time.monotonic() - t0 < self.max_s:
            if should_stop():
                self.stopped_after = time.monotonic() - t0
                raise RenderError("cancelled", "the job was cancelled while the plan was running",
                                  partial={"posts": [{"text": "first post"}]},
                                  usage={"page_loads": 1, "scrolls": 3, "expands": 0, "menus": 0})
            time.sleep(0.02)
        raise AssertionError("the run was never told to stop")


def test_a_cancel_during_a_silent_collector_phase_stops_the_run_at_the_next_beat(server):
    server.add_job(plan_job())
    browser = SilentPlanBrowser(on_start=lambda: server.jobs["job1"].update(cancel=True))
    loop.run_once(client_for(server), browser, heartbeat_s=0.3)
    assert browser.calls == [{"should_stop": True}]
    assert browser.stopped_after is not None and browser.stopped_after < 3
    job = server.jobs["job1"]
    assert job["status"] == "cancelled" and job["error"]["code"] == "cancelled"
    assert job["partial"] == {"output": {"posts": [{"text": "first post"}]}}
    assert job["usage"] == {"page_loads": 1, "scrolls": 3, "expands": 0, "menus": 0}
    assert all(not p.get("message") for p in job["progress"][1:])        # beats only: the run sent no note


def test_a_job_that_expires_on_the_server_stops_a_silent_run(server):
    from scraper0.agent.client import JobGone
    server.add_job(plan_job())
    browser = SilentPlanBrowser(on_start=lambda: server.jobs["job1"].update(status="failed"))   # runner_lost
    try:
        loop.run_once(client_for(server), browser, heartbeat_s=0.3)
    except JobGone:
        pass
    assert browser.stopped_after is not None and browser.stopped_after < 3


def test_an_older_browser_is_not_handed_should_stop(server):
    server.add_job(plan_job())
    browser = P3Browser()                 # run_plan(..., **kw): no named should_stop
    loop.run_once(client_for(server), browser)
    assert "should_stop" not in browser.calls[0]
    assert loop._takes(SilentPlanBrowser().run_plan, "should_stop") is True
    assert loop._takes(P3Browser().run_plan, "should_stop") is False


# ------------------------------------------------------------------ the command line

@pytest.fixture
def home(tmp_path, monkeypatch):
    monkeypatch.delenv(store.HOME_ENV, raising=False)
    monkeypatch.delenv(agent_cli.SERVER_ENV, raising=False)
    return tmp_path / "agent-home"


@pytest.fixture
def cli(home, monkeypatch, capsys):
    fake = FakeRunnerServer()
    monkeypatch.setattr(agent_cli, "HTTP_FACTORY", fake.http)
    made = {}

    class B:
        channel = "chromium"

        def __init__(self, profile, browser="auto", headless=False, allow_hosts=(), allow=None, **kw):
            made.clear()
            made.update(allow_hosts=allow_hosts, **kw)

        def start(self):
            pass

        def close(self):
            pass

        def render(self, url, timeout_s=75, block_resources=True):
            raise RenderError("render_failed", "not in this test")
    monkeypatch.setattr(browser_mod, "LocalBrowser", B)

    def run(*argv):
        code = agent_cli.main([*argv, "--home", str(home)])
        out = capsys.readouterr()
        return code, out.out, out.err
    assert run("pair", CODE, "--server", BASE_URL)[0] == 0
    fake.add_job()                    # one render job, so `run --once` ends after it
    run.made = made
    return run


def test_pace_scale_flag_is_passed_and_says_where_it_applies(cli):
    code, _, err = cli("run", "--once", "--headless", "--pace-scale", "0.05", "--allow-host", "127.0.0.1:8765")
    assert code == 0, err
    assert cli.made == {"allow_hosts": ("127.0.0.1:8765",), "pace_scale": 0.05}
    assert "--pace-scale 0.05 applies only to 127.0.0.1:8765" in err and "LinkedIn included" in err


def test_pace_scale_without_allow_host_is_ignored_with_a_warning(cli):
    code, _, err = cli("run", "--once", "--headless", "--pace-scale", "0.05")
    assert code == 0, err
    assert "WARNING: --pace-scale 0.05 is ignored" in err


def test_pace_scale_with_a_public_allow_host_says_it_is_paced_in_full(cli):
    code, _, err = cli("run", "--once", "--headless", "--pace-scale", "0.01", "--allow-host", "www.linkedin.com:443",
                       "--allow-host", "127.0.0.1:8765")
    assert code == 0, err
    assert "WARNING: --pace-scale 0.01 is ignored for www.linkedin.com:443" in err
    assert "--pace-scale 0.01 applies only to 127.0.0.1:8765 (--allow-host)" in err


def test_pace_scale_with_only_a_public_allow_host_is_ignored(cli):
    code, _, err = cli("run", "--once", "--headless", "--pace-scale", "0.01", "--allow-host", "www.linkedin.com:443")
    assert code == 0, err
    assert "applies only to www.linkedin.com" not in err
    assert "WARNING: --pace-scale 0.01 is ignored:" in err


def test_no_pace_scale_flag_passes_none(cli):
    code, _, err = cli("run", "--once", "--headless")
    assert code == 0, err
    assert cli.made == {"allow_hosts": ()}
    assert "pace-scale" not in err


@pytest.mark.parametrize("bad", ["0", "1.5", "nan", "fast"])
def test_a_pace_scale_out_of_range_is_refused(cli, bad, capsys):
    with pytest.raises(SystemExit) as e:
        agent_cli.main(["run", "--pace-scale", bad])
    assert e.value.code == 2
    assert "--pace-scale" in capsys.readouterr().err


def test_job_bodies_stay_json(server):
    """A sanity check on the wire: the fail body with a partial is plain JSON the server can read back."""
    server.add_job(plan_job())
    loop.run_once(client_for(server), P3Browser(error=RenderError("site_captcha", "captcha", partial={"a": 1},
                                                                  usage=USAGE)))
    [body] = server.bodies("/fail")
    assert json.loads(json.dumps(body))["partial"] == {"output": {"a": 1}} and body["usage"] == USAGE


# ------------------------------------------------------------------ a real browser on a page served here (browser)

class _Pages:
    """Two small pages on 127.0.0.1 (a free port): /a and /b."""
    def __init__(self):
        import threading
        from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

        class H(BaseHTTPRequestHandler):
            def do_GET(self):
                body = f"<html><head><title>t</title></head><body><h1>page {self.path}</h1></body></html>".encode()
                self.send_response(200)
                self.send_header("content-type", "text/html; charset=utf-8")
                self.send_header("content-length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *a):
                pass
        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), H)
        self.host = f"127.0.0.1:{self.httpd.server_address[1]}"
        self.url = f"http://{self.host}"
        threading.Thread(target=self.httpd.serve_forever, daemon=True).start()

    def stop(self):
        self.httpd.shutdown()
        self.httpd.server_close()


TWO_PAGES = {
    "plan_version": 1, "kind": "action", "mode": "lookup", "name": "two pages", "inputs": {},
    "pace": {"min_ms": 3000, "max_ms": 9000},
    "steps": [
        {"id": "a", "type": "browser", "do": "goto", "url": "{site.base_url}/a"},
        {"id": "first", "type": "extract", "target": {"css": "body"}, "fields": {"h": {"css": "h1"}}},
        {"id": "b", "type": "browser", "do": "goto", "url": "{site.base_url}/b"},
        {"id": "second", "type": "extract", "target": {"css": "body"}, "fields": {"h": {"css": "h1"}}},
    ],
    "output": {"first": {"from": "vars.first.h"}, "second": {"from": "vars.second.h"},
               "page_loads": {"from": "usage.page_loads"}},
}


@pytest.mark.browser
def test_a_real_run_is_scaled_for_an_allow_host_site_and_stops_at_its_page_budget(tmp_path):
    import time
    pages = _Pages()
    b = LocalBrowser(tmp_path / "profile", browser="chromium", headless=True, allow_hosts=(pages.host,),
                     allow=lambda _url: False, pace_scale=0.01)
    try:
        t0 = time.monotonic()
        run = b.run_plan(TWO_PAGES, {}, pages.url, timeout_s=60)
        # two paces of 3-9 s at full pace; at 0.01 they take well under a second each
        assert time.monotonic() - t0 < 20
        assert run.output == {"first": "page /a", "second": "page /b", "page_loads": 2}
        assert run.usage["page_loads"] == 2 and run.collect is False

        with pytest.raises(RenderError) as e:
            b.run_plan(TWO_PAGES, {}, pages.url, timeout_s=60, budget=1)
        assert e.value.code == "page_budget" and e.value.usage["page_loads"] == 1
        assert e.value.partial is not None and e.value.partial.get("first") == "page /a"
        assert e.value.partial.get("second") is None
    finally:
        b.close()
        pages.stop()


@pytest.mark.browser
def test_a_real_run_stops_on_should_stop_during_a_collector_that_emits_no_note(tmp_path):
    import threading
    import time

    from scraper0.core import collectors
    seen: dict = {}

    def collect(env):                     # one note-less wait, like the content wait or the permalink phase
        env.publish({"posts": [{"text": "read before the cancel"}]})
        seen["t0"] = time.monotonic()
        timer.start()                     # from here: a cold browser start may take longer than the timer
        while time.monotonic() - seen["t0"] < 30:
            env.wait_ms(200)
            env.latch()
        raise AssertionError("the run was never stopped")
    collectors.register("test_silent", types.SimpleNamespace(collect=collect))
    pages = _Pages()
    b = LocalBrowser(tmp_path / "profile", browser="chromium", headless=True, allow_hosts=(pages.host,),
                     allow=lambda _url: False)
    stop = threading.Event()
    notes: list = []
    plan = {"plan_version": 1, "kind": "action", "mode": "lookup", "name": "silent", "inputs": {},
            "steps": [{"id": "open", "type": "browser", "do": "goto", "url": "{site.base_url}/a",
                       "wait_until": "domcontentloaded"},
                      {"id": "posts", "type": "collect", "collector": "test_silent", "into": "feed", "limits": {},
                       "selectors": {}}],
            "output": {"posts": {"from": "vars.feed.posts", "type": "list"},
                       "loads": {"from": "usage.page_loads", "type": "int"}}}
    timer = threading.Timer(1.5, stop.set)            # the heartbeat thread learns of the cancel
    try:
        with pytest.raises(RenderError) as e:
            b.run_plan(plan, {}, pages.url, timeout_s=60, progress=lambda m, d=None: notes.append(m),
                       should_stop=stop.is_set)
        took = time.monotonic() - seen["t0"]
    finally:
        timer.cancel()
        collectors.unregister("test_silent")
        b.close()
        pages.stop()
    assert e.value.code == "cancelled"
    assert took < 8
    assert e.value.partial == {"posts": [{"text": "read before the cancel"}], "loads": 1}
    assert e.value.usage["page_loads"] == 1
    assert notes == []                                # the collector sent no note: should_stop alone stopped it


def test_a_session_missing_stop_from_the_guard_prints_its_login_hint_once(server, capsys):
    from scraper0.core import safety
    message = safety.Guard({"session_cookie": "li_at"}, "https://fixture.test").message(
        "session_missing", "no_cookie", "https://fixture.test/feed/")
    assert message.count("scraper0 agent login") == 1
    server.add_job(plan_job())
    loop.run_once(client_for(server), P3Browser(error=RenderError("runner_session_missing", message,
                                                                  {"url": "https://fixture.test/feed/"})))
    assert server.jobs["job1"]["error"]["message"] == message
    hints = [line for line in capsys.readouterr().err.splitlines() if not line.startswith("agent_")]
    assert hints == [message]
    assert "".join(hints).count("scraper0 agent login") == 1 and "Chrome profile has no session" not in hints[0]
