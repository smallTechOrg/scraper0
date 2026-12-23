"""Phase 5, the agent's half (spec/local-runner.md P5.6, P5.9, P5.10; roadmap "Slice A").

Offline: the real agent loop against `runner_fake` with a fake browser that calls the run's `on_commit` (the commit
handshake) and then "clicks"; the client's handshake and reports; `check_plan_job` for `site_write` jobs;
`evidence.scrub_capture` and `evidence.capture` on a fake page; and `LocalBrowser._run_plan` with a fake
`ActionRunner` (no Chrome is started). Never a real website."""
import os
import base64
import copy
import json
import threading
import time
import types
from datetime import UTC, datetime, timedelta

import pytest
import runner_fake
from runner_fake import BASE_URL, TOKEN, WRITE_PLAN, FakeRunnerServer, plan_job, write_job

from scraper0.agent import browser as browser_mod
from scraper0.agent import client as client_mod
from scraper0.agent import evidence, loop, plans
from scraper0.agent.browser import LocalBrowser, RenderError
from scraper0.agent.client import AgentClient
from scraper0.agent.plans import PlanRun
from scraper0.core.action_plans import LocalStop
from scraper0.core.redact import Redactor

SECRET = "AQEDAR9xK2mPq7Lw4Zt8Vb3NcYh6JfGd"            # a session cookie value of the profile (token-like)
CSRF = "csrf-Zq81mXv0Lp4Kt7Rw2Yb6"
USAGE = {"page_loads": 2, "scrolls": 0, "expands": 0, "menus": 0}
JPEG = b"\xff\xd8\xff\xe0" + b"\x00" * 64 + b"\xff\xd9"


@pytest.fixture
def server():
    return FakeRunnerServer().paired()


@pytest.fixture(autouse=True)
def quick_retries(monkeypatch):
    monkeypatch.setattr(client_mod, "COMMIT_RETRY_S", 0.0)
    monkeypatch.setattr(loop, "REPORT_RETRY_S", 0.0)


def client_for(server) -> AgentClient:
    return AgentClient(BASE_URL, TOKEN, http=server.http())


def raw_text(server) -> str:
    return b"\n".join(server.raw).decode("utf-8", "replace")


def a_capture(code="plan_failed", **over) -> dict:
    cap = {"step": "submit", "code": code, "message": "", "url": f"https://fixture.test/notes/new?s={SECRET}",
           "title": "New note", "page_text": f"Schedule post\ncookie {SECRET}",
           "dom_excerpt": f'<div role="dialog"><input type="hidden" name="csrfToken" value="{CSRF}">'
                          f'<p>{SECRET}</p></div>',
           "dom_truncated": False,
           "screenshot": {"mime": "image/jpeg", "data_b64": base64.b64encode(JPEG).decode(), "width": 10,
                          "height": 5}}
    cap.update(over)
    return cap


def a_run(output=None, capture=None) -> PlanRun:
    return PlanRun(output=output or {"scheduled": "2027-01-05T04:30:00Z"}, session="ok",
                   final_url="https://fixture.test/notes/", calls=[], stats={"outcomes": {"open": "ok"}, "ms": 5,
                                                                             "ai_calls": 0},
                   usage=dict(USAGE), capture=capture)


class WriteBrowser:
    """A fake browser that runs a write as LocalBrowser does around the engine: `before` (a failure before the
    commit step), then `write["on_commit"]()` (a LocalStop it raises means nothing is clicked), then the click
    (recorded in the fake server's `events`), then `after` (a failure after the click). A dry run never calls
    on_commit and returns the dry-run output with its capture."""
    def __init__(self, server, before=None, after=None, during_click=None, capture=None, secrets=(SECRET,)):
        self.server, self.before, self.after, self.during_click = server, before, after, during_click
        self.capture = capture if capture is not None else a_capture()
        self.secrets = list(secrets)
        self.calls: list[dict] = []
        self.clicks: list[str] = []

    def render(self, url, timeout_s=75, block_resources=True):
        raise AssertionError("a write job must not render")

    def cookie_secrets(self, url):
        return list(self.secrets)

    def run_plan(self, plan, input, base_url, timeout_s=90, progress=None, budget=None, should_stop=None,
                 write=None):
        self.calls.append({"input": input, "write": write, "budget": budget, "should_stop": should_stop})
        if write["dry_run"]:
            return a_run(output={"dry_run": True, "stopped_at": "submit", "would_commit": "click #schedule",
                                 "shown": {"text": input["text"]}, "discarded": True, "output_so_far": {}},
                         capture=a_capture("dry_run"))
        if self.before is not None:
            raise RenderError(self.before, "the composer was not there", step="write", usage=dict(USAGE),
                              capture=copy.deepcopy(self.capture))
        try:
            write["on_commit"]()
        except LocalStop as e:
            raise RenderError(e.code, e.message, step="submit", usage=dict(USAGE),
                              capture=copy.deepcopy(self.capture)) from None
        job_id = self.server.handshakes[-1]
        self.clicks.append(job_id)
        self.server.events.append((job_id, "click"))
        if self.during_click is not None:
            self.during_click(job_id, should_stop)
        if self.after is not None:
            raise RenderError(self.after, "the post was not in the scheduled list", step="listed",
                              usage=dict(USAGE), committed=True, capture=copy.deepcopy(self.capture))
        return a_run()


def run_job(server, browser, job=None, heartbeat_s=10.0):
    server.add_job(job or write_job(), plan_level=3)
    return loop.run_once(client_for(server), browser, heartbeat_s=heartbeat_s)


# ------------------------------------------------------------------ the handshake (P5.6)

def test_the_handshake_happens_before_the_click_and_the_write_completes(server, capsys):
    browser = WriteBrowser(server)
    assert run_job(server, browser) == "job1"
    assert server.events == [("job1", "handshake"), ("job1", "commit"), ("job1", "click")]
    [shake] = [b for b in server.bodies("/progress") if (b.get("data") or {}).get("submit_started")]
    assert shake == {"message": "submitting", "data": {"submit_started": True}}
    job = server.jobs["job1"]
    assert job["status"] == "succeeded" and job["result"]["output"] == {"scheduled": "2027-01-05T04:30:00Z"}
    assert job["usage"] == USAGE and job["capture"] is None                 # no evidence for a success
    assert browser.calls[0]["write"]["dry_run"] is False and browser.calls[0]["budget"] == 3
    assert "committed=True" in capsys.readouterr().err


def test_commit_false_with_cancel_is_cancelled_and_nothing_is_clicked(server):
    server.commit_mode = "cancel"
    browser = WriteBrowser(server)
    run_job(server, browser)
    job = server.jobs["job1"]
    assert browser.clicks == [] and server.commits == []
    assert job["error"]["code"] == "cancelled" and job["committed"] is False and job["status"] == "cancelled"


def test_commit_refused_without_cancel_is_commit_unconfirmed(server):
    server.commit_mode = "refuse"
    browser = WriteBrowser(server)
    run_job(server, browser)
    job = server.jobs["job1"]
    assert browser.clicks == [] and job["error"]["code"] == "commit_unconfirmed" and job["committed"] is False
    assert "nothing was clicked" in job["error"]["message"]


def test_three_dropped_answers_are_commit_unconfirmed_with_no_click(server):
    server.commit_drop = 3
    browser = WriteBrowser(server)
    run_job(server, browser)
    job = server.jobs["job1"]
    assert len(server.handshakes) == 3 and browser.clicks == []
    assert job["error"]["code"] == "commit_unconfirmed" and job["committed"] is False


def test_a_handshake_never_answered_is_commit_unconfirmed(server):
    server.commit_never = True
    browser = WriteBrowser(server)
    run_job(server, browser)
    assert len(server.handshakes) == 3 and browser.clicks == []
    assert server.jobs["job1"]["error"]["code"] == "commit_unconfirmed"


def test_two_dropped_answers_then_commit_true_clicks(server):
    server.commit_drop = 2
    browser = WriteBrowser(server)
    run_job(server, browser)
    assert len(server.handshakes) == 3 and browser.clicks == ["job1"]
    assert server.jobs["job1"]["status"] == "succeeded"


def test_the_handshake_is_bounded_to_ten_seconds(server, monkeypatch):
    server.add_job(write_job(), plan_level=3)
    client = client_for(server)
    client.claim()
    server.commit_never = True
    clock = {"t": 0.0}
    monkeypatch.setattr(client_mod, "_clock", lambda: clock["t"])

    def slow():                                    # each try takes 6 s of the 10
        clock["t"] += 6.0
    server.hooks["/progress"] = slow
    assert client.commit_answer("job1") is None
    assert len(server.handshakes) == 2


def test_a_job_gone_at_the_handshake_is_dropped_and_nothing_is_clicked(server, capsys):
    browser = WriteBrowser(server)
    server.add_job(write_job(), plan_level=3)
    client = client_for(server)

    orig = client.commit_answer

    def gone(job_id):
        server.status_next.append(("/progress", 409, "job_not_running"))
        return orig(job_id)
    client.commit_answer = gone
    loop.run_once(client, browser)
    assert browser.clicks == [] and server.bodies("/fail") == []
    assert "agent_job_dropped" in capsys.readouterr().err


def test_a_failure_after_the_click_reports_committed_true(server):
    browser = WriteBrowser(server, after="verify_failed")
    run_job(server, browser)
    job = server.jobs["job1"]
    assert browser.clicks == ["job1"]
    assert job["error"]["code"] == "verify_failed" and job["committed"] is True
    assert job["capture"]["code"] == "verify_failed" and job["capture"]["step"] == "listed"
    assert job["capture"]["message"] == "the post was not in the scheduled list"


def test_a_failure_before_the_handshake_reports_committed_false(server):
    browser = WriteBrowser(server, before="plan_failed")
    run_job(server, browser)
    job = server.jobs["job1"]
    assert server.handshakes == [] and job["committed"] is False and job["error"]["code"] == "plan_failed"
    assert job["capture"] is not None


def _cancel_during_click(server):
    def during(job_id, should_stop):
        server.jobs[job_id]["cancel"] = True
        deadline = time.monotonic() + 5
        while not should_stop() and time.monotonic() < deadline:     # the heartbeat has seen the cancel
            time.sleep(0.01)
        assert should_stop()
    return during


def test_a_cancel_after_the_click_still_reports_the_real_end(server):
    browser = WriteBrowser(server, during_click=_cancel_during_click(server))
    run_job(server, browser, heartbeat_s=0.05)
    job = server.jobs["job1"]
    assert job["status"] == "succeeded" and server.bodies("/fail") == []

    server2 = FakeRunnerServer().paired()
    browser = WriteBrowser(server2, during_click=_cancel_during_click(server2), after="verify_failed")
    run_job(server2, browser, heartbeat_s=0.05)
    job = server2.jobs["job1"]
    assert job["error"]["code"] == "verify_failed" and job["committed"] is True


def test_a_cancel_before_the_click_is_cancelled(server):
    server.add_job(write_job(), plan_level=3)
    server.jobs["job1"]["cancel"] = True
    browser = WriteBrowser(server)
    loop.run_once(client_for(server), browser)
    job = server.jobs["job1"]
    assert browser.calls == [] and job["error"]["code"] == "cancelled" and job["committed"] is False


# ------------------------------------------------------------------ dry runs (P5.7)

def test_a_dry_run_never_calls_commit_and_completes_with_its_capture(server):
    browser = WriteBrowser(server)
    run_job(server, browser, job=write_job(dry_run=True))
    job = server.jobs["job1"]
    assert server.handshakes == [] and browser.clicks == []
    assert browser.calls[0]["write"]["dry_run"] is True
    assert job["status"] == "succeeded" and job["result"]["output"]["dry_run"] is True
    assert job["capture"]["code"] == "dry_run" and job["capture"]["screenshot"]["mime"] == "image/jpeg"


def test_a_dry_runs_on_commit_refuses_without_asking_the_server(server):
    hb = types.SimpleNamespace(cancel=False, gone=False, auth_error=None)
    on_commit = loop._handshake(client_for(server), "job1", hb, {}, dry_run=True)
    with pytest.raises(LocalStop) as e:
        on_commit()
    assert e.value.code == "commit_unconfirmed" and server.calls == []


# ------------------------------------------------------------------ evidence on the wire (P5.9)

def test_the_capture_is_sent_and_a_planted_cookie_value_never_reaches_the_server(server):
    browser = WriteBrowser(server, after="verify_failed")
    run_job(server, browser)
    cap = server.jobs["job1"]["capture"]
    assert cap["screenshot"]["data_b64"] == base64.b64encode(JPEG).decode()
    assert "Schedule post" in cap["page_text"] and '<div role="dialog">' in cap["dom_excerpt"]
    raw = raw_text(server)
    assert SECRET not in raw and CSRF not in raw
    assert SECRET not in json.dumps(server.jobs["job1"])


def test_a_capture_the_server_drops_as_over_1_mb_still_lands_the_failure(server, monkeypatch):
    monkeypatch.setattr(runner_fake, "MAX_CAPTURE", 100)
    run_job(server, WriteBrowser(server, after="verify_failed"))
    job = server.jobs["job1"]
    assert job["status"] == "failed" and job["committed"] is True
    assert job["capture"] is None and job["capture_dropped"] is True


def test_a_capture_over_1_mb_is_not_sent_and_the_failure_still_lands(server, monkeypatch):
    monkeypatch.setattr(evidence, "MAX_CAPTURE_BYTES", 100)
    run_job(server, WriteBrowser(server, after="verify_failed"))
    job = server.jobs["job1"]
    assert job["status"] == "failed" and job["error"]["code"] == "verify_failed" and job["committed"] is True
    [body] = server.bodies("/fail")
    assert "capture" not in body


def test_a_413_on_a_failure_with_a_capture_retries_without_it(server):
    server.status_next.append(("/fail", 413, "payload_too_large"))
    run_job(server, WriteBrowser(server, after="verify_failed"))
    first, second = server.bodies("/fail")
    assert "capture" in first and "capture" not in second and second["committed"] is True
    assert server.jobs["job1"]["status"] == "failed"


# ------------------------------------------------------------------ check_plan_job for writes (P5.10)

def _in(minutes: int) -> str:
    """A quarter hour at most `minutes` ahead (and more than `minutes` - 15 ahead), in UTC."""
    at = (datetime.now(UTC) + timedelta(minutes=minutes)).replace(second=0, microsecond=0)
    at = at.replace(minute=at.minute - at.minute % 15)
    return at.strftime("%Y-%m-%dT%H:%M:00Z")


def test_check_plan_job_refuses_a_write_plan_that_fails_local_write_problem(server):
    bad = copy.deepcopy(WRITE_PLAN)
    del bad["pace"]                                    # a local write never runs unpaced
    with pytest.raises(RenderError) as e:
        plans.check_plan_job(write_job(plan=bad))
    assert e.value.code == "invalid_plan" and "local runner" in e.value.message
    browser = WriteBrowser(server)
    run_job(server, browser, job=write_job(plan=bad))
    assert browser.calls == [] and server.jobs["job1"]["error"]["code"] == "invalid_plan"
    assert server.jobs["job1"]["committed"] is False


def test_check_plan_job_refuses_a_scheduled_at_40_minutes_ahead_and_takes_50(server):
    with pytest.raises(RenderError) as e:
        plans.check_plan_job(write_job(scheduled_at=_in(44)))          # 30 to 44 minutes ahead
    assert e.value.code == "plan_failed" and e.value.step == "input" and "45 minutes" in e.value.message
    plan, data, base = plans.check_plan_job(write_job(scheduled_at=_in(60)))      # 45 to 60: the 15-minute grace
    assert data["scheduled_at"].endswith("Z") and base == "https://fixture.test"
    browser = WriteBrowser(server)
    run_job(server, browser, job=write_job(scheduled_at=_in(44)))
    assert browser.calls == [] and server.jobs["job1"]["error"]["code"] == "plan_failed"


def test_check_plan_job_refuses_a_lookup_plan_in_a_write_job_and_a_write_plan_in_a_lookup_job():
    with pytest.raises(RenderError) as e:
        plans.check_plan_job(write_job(plan=runner_fake.PLAN, input={"handle": "williamhgates"}))
    assert e.value.code == "invalid_plan"
    with pytest.raises(RenderError) as e:
        plans.check_plan_job(plan_job(plan=WRITE_PLAN, input={"text": "x", "scheduled_at": _in(600)}))
    assert e.value.code == "invalid_plan" and "write" in e.value.message


def test_a_write_job_without_its_write_block_is_refused(server):
    job = write_job()
    del job["write"]
    with pytest.raises(RenderError) as e:
        plans.check_plan_job(job)
    assert e.value.code == "invalid_plan"
    job = write_job(write={"dry_run": "no"})
    with pytest.raises(RenderError):
        plans.check_plan_job(job)


def test_a_browser_that_cannot_run_writes_is_unsupported(server):
    class OldBrowser:
        def run_plan(self, plan, input, base_url, timeout_s=90, progress=None, budget=None, should_stop=None):
            raise AssertionError("never called")
    run_job(server, OldBrowser())
    job = server.jobs["job1"]
    assert job["error"]["code"] == "unsupported_job" and job["committed"] is False


# ------------------------------------------------------------------ the client

def test_client_commit_and_reports_carry_the_phase_5_fields(server):
    server.add_job(write_job(), plan_level=3)
    client = client_for(server)
    assert client.claim()["id"] == "job1"
    assert client.commit("job1") is True
    client.fail("job1", "verify_failed", "not listed", step="listed", committed=True, capture=a_capture())
    [body] = server.bodies("/fail")
    assert body["committed"] is True and body["capture"]["code"] == "plan_failed"
    assert CSRF not in json.dumps(body)                             # GENERIC at the door: the hidden CSRF input
    server.add_job(write_job("job2", dry_run=True), plan_level=3)
    client.claim()
    client.complete("job2", {"output": {"dry_run": True}}, 5, capture=a_capture("dry_run"))
    assert server.jobs["job2"]["capture"]["code"] == "dry_run"


def test_client_commit_is_false_when_refused(server):
    server.add_job(write_job(), plan_level=3)
    client = client_for(server)
    client.claim()
    server.commit_mode = "refuse"
    assert client.commit("job1") is False
    assert client.commit_answer("job1") == {"cancel": False, "commit": False}


# ------------------------------------------------------------------ evidence helpers, offline

def test_scrub_capture_redacts_caps_and_checks_the_screenshot():
    red = Redactor([SECRET])
    cap = evidence.scrub_capture(a_capture(page_text="x" * 5000), red, step="s", code="c", message=f"m {SECRET}")
    assert cap["step"] == "s" and cap["code"] == "c" and SECRET not in cap["message"]
    assert len(cap["page_text"]) == evidence.MAX_TEXT and SECRET not in json.dumps(cap) and CSRF not in json.dumps(cap)
    bad = evidence.scrub_capture(a_capture(screenshot={"mime": "image/jpeg", "data_b64": base64.b64encode(
        b"\x89PNG\r\n\x1a\nxxxx").decode(), "width": 1, "height": 1}), red)
    assert bad["screenshot"] is None and bad["screenshot_omitted"] == "failed"
    big = evidence.scrub_capture(a_capture(dom_excerpt="<p>" + "a" * 70_000 + "</p><b>end</b>"), red)
    assert big["dom_truncated"] is True and len(big["dom_excerpt"].encode()) <= evidence.MAX_DOM_BYTES
    assert evidence.scrub_capture("nope", red) is None


def test_strip_dom_and_cut_html():
    html = ('<main><script>var t="x";</script><style>p{}</style><svg><path d="M0"/></svg>'
            '<noscript>n</noscript><img src="data:image/png;base64,AAAA"><p>keep</p></main>')
    out = evidence.strip_dom(html)
    assert 'var t' not in out and "p{}" not in out and "M0" not in out and ">n<" not in out
    assert "<script></script>" in out and "data:image" not in out and "<p>keep</p>" in out
    cut, was = evidence.cut_html("<a>" + "é" * 40 + "</a><b>x</b>", 60)
    assert was and cut.endswith("</a>") is False and not cut.endswith("<") and len(cut.encode()) <= 60
    assert evidence.lines("  a \t b \n\n  c  ") == "a b\nc"


class FakePage:
    """Enough of a Playwright page for `evidence.capture`: a body locator, a title, and a screenshot."""
    def __init__(self, shot=JPEG, shot_delay=0.0, visible=("body",)):
        self.url = f"https://fixture.test/notes/new?csrfToken={CSRF}"
        self.shot, self.shot_delay, self.visible = shot, shot_delay, visible
        self.evaluated: list[str] = []
        self.shots: list[int] = []

    def title(self):
        return "New note"

    def locator(self, css):
        page = self

        class Loc:
            first = None

            def is_visible(self):
                return css in page.visible

            def inner_text(self, timeout=None):
                return f"Hello   world\n\n{SECRET}"

            def evaluate(self, js, timeout=None):
                return f'<body><input type="hidden" name="csrf" value="{CSRF}"><script>s()</script>{SECRET}</body>'
        loc = Loc()
        loc.first = loc
        return loc

    def evaluate(self, js, arg=None):
        self.evaluated.append(js)

    def screenshot(self, type="jpeg", quality=60, full_page=False, timeout=None):
        self.shots.append(quality)
        if self.shot_delay:
            time.sleep(min(self.shot_delay, (timeout or 0) / 1000))
            raise TimeoutError("screenshot timed out")
        return self.shot


def test_capture_on_a_fake_page_redacts_on_the_machine():
    page = FakePage()
    cap = evidence.capture(page, {"hide": ["#msg-overlay"]}, Redactor([SECRET]), "submit", "verify_failed", "m")
    blob = json.dumps(cap)
    assert SECRET not in blob and CSRF not in blob and "s()" not in blob
    assert cap["page_text"].startswith("Hello world") and cap["title"] == "New note"
    assert cap["screenshot"]["mime"] == "image/jpeg" and len(page.evaluated) == 2       # hidden, then restored
    assert page.shots == [60]


def test_capture_reencodes_then_omits_a_screenshot_that_is_too_large():
    page = FakePage(shot=JPEG + b"\x00" * 5000)
    cap = evidence.capture(page, None, Redactor(), None, "plan_failed", "", max_shot_bytes=1000)
    assert page.shots == [60, 35] and cap["screenshot"] is None and cap["screenshot_omitted"] == "too_large"


def test_capture_keeps_to_its_time_bound():
    page = FakePage(shot_delay=30)
    t0 = time.monotonic()
    cap = evidence.capture(page, None, Redactor(), None, "plan_failed", "", timeout_s=0.5)
    assert time.monotonic() - t0 < 2.0
    assert cap["screenshot"] is None and cap["screenshot_omitted"] == "timeout" and cap["page_text"]


def test_jpeg_size_reads_the_frame_header():
    sof = b"\xff\xd8\xff\xc0\x00\x11\x08\x00\x20\x00\x40\x03" + b"\x00" * 9
    assert evidence.jpeg_size(sof) == (64, 32)
    assert evidence.jpeg_size(b"\xff\xd8") is None


# ------------------------------------------------------------------ LocalBrowser._run_plan with a fake engine

class FakeCtx:
    def __init__(self):
        self.pages = []

    def route(self, pattern, handler):
        pass

    def unroute(self, pattern, handler):
        pass

    def cookies(self, urls=None):
        return [{"name": "li_at", "value": SECRET}]


def fake_runner(made: list, behaviour=None):
    class Runner:
        def __init__(self, plan, input, auth, **kw):
            made.append(kw)
            self.kw = kw
            self.usage = {"page_loads": 0, "scrolls": 0, "expands": 0, "menus": 0}
            self.stats = types.SimpleNamespace(as_dict=lambda: {"outcomes": {}, "ms": 1}, failed_step=None,
                                               outcomes={})
            self.calls, self.final_url, self.cancelled = [], None, False
            self.committed_click, self.capture = False, None

        def run_in_context(self, ctx, allowed):
            self.usage["page_loads"] += 1
            if behaviour is not None:
                return behaviour(self)
            return {"ok": True}
    return Runner


def run_direct(monkeypatch, tmp_path, behaviour=None, write=None, tz=None):
    import scraper0.core.action_plans as ap
    made: list = []
    monkeypatch.setattr(ap, "ActionRunner", fake_runner(made, behaviour))
    b = LocalBrowser(tmp_path / "home" / "profile", allow_hosts=("127.0.0.1:8765",), tz=tz)
    w = browser_mod._Worker()
    w.ctx = FakeCtx()
    monkeypatch.setattr(b, "_call", lambda fn, *a, **k: fn(w))
    plan = {"steps": [{"id": "open", "type": "browser"}, {"id": "submit", "commit": True},
                      {"id": "check", "type": "verify"}]}
    try:
        return b.run_plan(plan, {}, "http://127.0.0.1:8765", timeout_s=60, write=write), made, b
    except RenderError as e:
        return e, made, b


def test_run_plan_hands_the_write_to_the_engine(monkeypatch, tmp_path):
    def on_commit():
        pass
    run, made, b = run_direct(monkeypatch, tmp_path, write={"dry_run": False, "on_commit": on_commit})
    kw = made[0]
    assert kw["on_commit"] is on_commit and kw["dry_run"] is False
    assert callable(kw["on_failure"]) and kw["download"] == b.download_image
    assert "local_tz" not in kw and run.capture is None
    run, made, _ = run_direct(monkeypatch, tmp_path)                            # a lookup: none of them
    assert not {"on_commit", "dry_run", "on_failure", "download", "local_tz"} & set(made[0])
    run, made, _ = run_direct(monkeypatch, tmp_path, tz="Asia/Kolkata")
    assert str(made[0]["local_tz"]) == "Asia/Kolkata"


def test_a_dry_run_gets_no_on_commit_and_returns_its_capture(monkeypatch, tmp_path):
    def dry(runner):
        runner.capture = {"code": "dry_run"}
        return {"dry_run": True}
    run, made, _ = run_direct(monkeypatch, tmp_path, behaviour=dry, write={"dry_run": True, "on_commit": None})
    assert made[0]["dry_run"] is True and "on_commit" not in made[0]
    assert run.output == {"dry_run": True} and run.capture == {"code": "dry_run"}


def test_a_failure_after_the_click_is_verify_failed_with_committed_and_capture(monkeypatch, tmp_path):
    from scraper0.core.plans import PlanError

    def after(runner):
        runner.committed_click = True
        runner.stats.failed_step = "listed"
        runner.capture = {"code": "plan_failed", "dom_excerpt": "<p/>"}
        raise PlanError("step listed: not found")
    e, _, _ = run_direct(monkeypatch, tmp_path, behaviour=after, write={"dry_run": False, "on_commit": lambda: None})
    assert e.code == "verify_failed" and e.committed is True and e.capture["dom_excerpt"] == "<p/>"

    def click_failed(runner):                       # the commit click itself failed after it started
        runner.committed_click = True
        runner.stats.failed_step = "submit"
        raise PlanError("step submit: detached")
    e, _, _ = run_direct(monkeypatch, tmp_path, behaviour=click_failed,
                         write={"dry_run": False, "on_commit": lambda: None})
    assert e.code == "plan_failed" and e.committed is True

    def stop(runner):                               # a safety stop after the click keeps its code
        runner.committed_click = True
        raise LocalStop("site_rate_limited", "slow down", step="listed")
    e, _, _ = run_direct(monkeypatch, tmp_path, behaviour=stop, write={"dry_run": False, "on_commit": lambda: None})
    assert e.code == "site_rate_limited" and e.committed is True


def test_a_failure_before_the_click_is_not_committed(monkeypatch, tmp_path):
    from scraper0.core.plans import PlanError

    def before(runner):
        raise PlanError("step write: no editor")
    e, _, _ = run_direct(monkeypatch, tmp_path, behaviour=before, write={"dry_run": False, "on_commit": lambda: None})
    assert e.code == "plan_failed" and e.committed is False


def test_on_failure_captures_with_the_sites_cookie_values_redacted(monkeypatch, tmp_path):
    def fail(runner):
        runner.capture = runner.kw["on_failure"](FakePage(), "submit", "plan_failed")
        raise LocalStop("not_page_admin", "you do not administer this page", step="check")
    e, _, _ = run_direct(monkeypatch, tmp_path, behaviour=fail, write={"dry_run": False, "on_commit": lambda: None})
    assert e.code == "not_page_admin" and e.committed is False
    blob = json.dumps(e.capture)
    assert SECRET not in blob and CSRF not in blob and e.capture["code"] == "plan_failed"


def test_an_unknown_tz_is_refused_at_once(tmp_path):
    with pytest.raises(Exception):
        LocalBrowser(tmp_path / "p", tz="Mars/Olympus")


def test_the_image_tmp_dir_is_beside_the_profile(tmp_path):
    b = LocalBrowser(tmp_path / "home" / "profile")
    assert b.tmp_dir == tmp_path / "home" / "tmp"


# ------------------------------------------------------------------ the guarded image download (A88)

class ImageServer:
    """A local HTTP server for the download: /a.png, /fake.png (text in a PNG's clothes), /note.txt, /big.png,
    /hop (a redirect to /a.png), /away (a redirect to another host), and it records every request's headers."""
    def __init__(self):
        from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
        png = b"\x89PNG\r\n\x1a\n" + b"\x00" * 100
        routes = {"/a.png": (200, "image/png", png), "/fake.png": (200, "image/png", b"hello, not a png"),
                  "/note.txt": (200, "text/plain", b"hello"), "/big.png": (200, "image/png", png + b"\x00" * 3000)}
        seen = self.seen = []

        class H(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def do_GET(self):  # noqa: N802
                seen.append(dict(self.headers))
                if self.path == "/hop":
                    self.send_response(302)
                    self.send_header("Location", "/a.png")
                    self.end_headers()
                    return
                if self.path == "/away":
                    self.send_response(302)
                    self.send_header("Location", "http://10.255.255.1:9/x.png")
                    self.end_headers()
                    return
                status, ctype, body = routes.get(self.path, (404, "text/plain", b"no"))
                self.send_response(status)
                self.send_header("Content-Type", ctype)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), H)
        self.httpd.daemon_threads = True
        threading.Thread(target=self.httpd.serve_forever, daemon=True).start()
        self.host = f"127.0.0.1:{self.httpd.server_address[1]}"
        self.url = f"http://{self.host}"

    def stop(self):
        self.httpd.shutdown()
        self.httpd.server_close()


@pytest.fixture
def images():
    srv = ImageServer()
    yield srv
    srv.stop()


def test_download_image_is_guarded_typed_capped_and_kept_under_home_tmp(images, tmp_path):
    from scraper0.core.plans import PlanError
    b = LocalBrowser(tmp_path / "home" / "profile", allow_hosts=(images.host,), allow=lambda _u: False)
    path, ctype = b.download_image(images.url + "/hop")
    assert ctype == "image/png"
    assert path.startswith(str(tmp_path / "home" / "tmp")) and path.endswith(".png")
    if os.name == "posix":
        assert (tmp_path / "home" / "tmp").stat().st_mode & 0o777 == 0o700
    assert open(path, "rb").read().startswith(b"\x89PNG")
    assert all("cookie" not in {k.lower() for k in h} and "authorization" not in {k.lower() for k in h}
               for h in images.seen)
    for name, why in (("/note.txt", "not a JPEG"), ("/fake.png", "content is not"), ("/away", "not a public")):
        with pytest.raises(PlanError) as e:
            b.download_image(images.url + name)
        assert str(e.value).startswith("the image could not be used:") and why in str(e.value)
    with pytest.raises(PlanError) as e:
        b.download_image(images.url + "/big.png", max_bytes=1000)
    assert "over" in str(e.value)
    assert sorted(p.name for p in (tmp_path / "home" / "tmp").iterdir()) == [os.path.basename(path)]
    b._forget_downloads()                           # the run's end
    assert list((tmp_path / "home" / "tmp").iterdir()) == []
    blocked = LocalBrowser(tmp_path / "home2" / "profile", allow=lambda _u: False)     # no --allow-host
    with pytest.raises(PlanError):
        blocked.download_image(images.url + "/a.png")
    for url in ("file:///etc/passwd", "http://user:pw@" + images.host + "/a.png", images.url + "/a b.png"):
        with pytest.raises(PlanError):
            b.download_image(url)


def test_a_screenshot_timeout_is_said_even_when_it_fires_before_the_deadline():
    """Playwright's timer may fire some ms before our clock reaches the deadline (Windows' clock is coarse)."""
    from playwright.sync_api import TimeoutError as PlaywrightTimeout

    from scraper0.agent import evidence

    def page(error):
        def screenshot(**_kw):
            raise error
        return types.SimpleNamespace(screenshot=screenshot)
    assert evidence._screenshot(page(PlaywrightTimeout("Timeout 4990ms exceeded")), [], lambda: 7, 1000) == (None, "timeout")
    assert evidence._screenshot(page(RuntimeError("the tab closed")), [], lambda: 7, 1000) == (None, "failed")
