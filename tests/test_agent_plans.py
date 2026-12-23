"""Plan jobs on the local runner (spec/local-runner.md P2.2 "On the runner", P2.4 `agent login`, P2.8).

The offline part drives the real agent loop against `runner_fake` with a fake browser; the part marked `browser` runs
`LocalBrowser.run_plan` and `sign_in` for real (headless Chromium, a temporary profile) against a small site served
from 127.0.0.1 here. Never a real website."""
import copy
import json
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest
from runner_fake import BASE_URL, CODE, PLAN, SIGN_IN, TOKEN, FakeRunnerServer, plan_job

from scraper0.agent import browser as browser_mod
from scraper0.agent import cli as agent_cli
from scraper0.agent import loop, plans, store
from scraper0.agent.browser import NEEDS_LOGIN, LocalBrowser, RenderError
from scraper0.agent.client import AgentClient
from scraper0.agent.plans import MAX_CALL_BODY_BYTES, MAX_CALLS, PlanRun, to_plan_wire
from scraper0.core.redact import GENERIC

PLAN_KEYS = {"output", "session", "final_url", "calls", "stats"}


@pytest.fixture
def server():
    return FakeRunnerServer().paired()


def client_for(server) -> AgentClient:
    return AgentClient(BASE_URL, TOKEN, http=server.http())


def a_run(**over) -> PlanRun:
    run = PlanRun(output={"handle": "williamhgates", "name": "Bill Gates"}, session="ok",
                  final_url="https://fixture.test/in/williamhgates/", calls=[],
                  stats={"outcomes": {"open": "ok", "session": "ok", "top": "ok"}, "alternatives": {}, "targets": {},
                         "retries": {}, "ms": 812, "ai_calls": 0, "ai_tokens": 0, "captcha": {}, "committed": False,
                         "failed_step": None})
    for k, v in over.items():
        setattr(run, k, v)
    return run


class FakePlanBrowser:
    """Anything with render(…) and run_plan(…) is a browser to the loop; cookie_secrets is optional."""
    def __init__(self, run=None, error=None, on_run=None, secrets=None):
        self.run, self.error, self.on_run, self.secrets = run or a_run(), error, on_run, secrets
        self.plans, self.renders = [], []

    def render(self, url, timeout_s=75, block_resources=True):
        self.renders.append(url)
        raise AssertionError("a plan job must not render")

    def run_plan(self, plan, input, base_url, timeout_s=90, progress=None, **budget):
        # P3.8: `budget=` is passed only for a job that has one; a Phase 2 job never has
        assert set(budget) <= {"budget"}
        self.plans.append({"plan": plan, "input": input, "base_url": base_url, "timeout_s": timeout_s, **budget})
        if self.on_run:
            self.on_run(progress)
        if self.error:
            raise self.error
        return self.run


# ------------------------------------------------------------------ a plan job

def test_a_plan_job_completes_with_a_plan_wire(server, capsys):
    server.add_job(plan_job(handle="https://fixture.test/in/williamhgates/"))
    browser = FakePlanBrowser()
    assert loop.run_once(client_for(server), browser) == "job1"
    job = server.jobs["job1"]
    assert job["status"] == "succeeded", job
    result = job["result"]
    assert set(result) == PLAN_KEYS
    assert result["output"] == {"handle": "williamhgates", "name": "Bill Gates"}
    assert result["session"] == "ok" and result["calls"] == []
    assert result["final_url"] == "https://fixture.test/in/williamhgates/"
    assert result["stats"]["ai_calls"] == 0 and result["stats"]["failed_step"] is None
    assert set(result["stats"]) == {"outcomes", "alternatives", "targets", "retries", "ms", "failed_step", "ai_calls"}
    # the queued input is checked (normalised) again on the machine; 90 s is the plan's limit
    assert browser.plans == [{"plan": PLAN, "input": {"handle": "williamhgates"}, "base_url": "https://fixture.test",
                              "timeout_s": 90.0}]
    assert job["progress"][0]["message"] == "running read_profile on https://fixture.test"
    err = capsys.readouterr().err
    events = [line.split()[0] for line in err.splitlines()]
    assert events == ["agent_claimed", "agent_job_done"]
    assert "site=fixture-test" in err and "action=read_profile" in err and "session=ok" in err
    assert "Bill Gates" not in err                                    # no page content in the log


def test_a_plan_with_no_session_step_reports_session_null(server):
    server.add_job(plan_job())
    loop.run_once(client_for(server), FakePlanBrowser(run=a_run(session=None)))
    assert server.jobs["job1"]["result"]["session"] is None


def captcha_plan() -> dict:
    p = copy.deepcopy(PLAN)
    p["steps"].append({"id": "cap", "type": "captcha", "uses_ai": True, "image": {"css": "img"},
                       "into": {"css": "#c"}, "submit": [{"type": "browser", "do": "click", "target": {"css": "#go"}}],
                       "success": {"visible": [{"css": "#ok"}]}})
    return p


@pytest.mark.parametrize("job, why", [
    (plan_job(plan=captcha_plan()), "captcha"),
    (plan_job(plan=None), "removed"),
    (plan_job(plan="not a plan"), "not an object"),
    (plan_job(plan={"steps": []}), "not valid"),
    (plan_job(base_url="https://fixture.test/in/"), "origin"),
    (plan_job(base_url="https://example.comhttps://example.com"), "base URL"),
    (plan_job(base_url="ftp://fixture.test"), "base URL"),
    (plan_job(base_url="https://user:pw@fixture.test"), "base URL"),
    (plan_job(site=None), "base URL"),
    (plan_job(handle="a/b"), "input"),
    (plan_job(handle="https://evil.org/x/y/z"), "input"),
    (plan_job(input="williamhgates"), "input"),
    (plan_job(input={}), "input"),
])
def test_invalid_plan_is_failed_before_any_browser_call(server, job, why):
    server.add_job(job)
    browser = FakePlanBrowser()
    loop.run_once(client_for(server), browser)
    error = server.jobs["job1"]["error"]
    assert error["code"] == "invalid_plan", error
    assert why in error["message"]
    assert error["step"] is None and error["evidence"] is None
    assert browser.plans == [] and browser.renders == []
    assert [c["path"] for c in server.calls if "/progress" in c["path"]] == []      # nothing was started


def test_a_render_error_with_a_step_reports_that_step(server):
    server.add_job(plan_job())
    error = RenderError("plan_failed", "LinkedIn shows no profile at that address",
                        {"url": "https://fixture.test/in/nobody/", "title": "Page not found"}, step="top")
    loop.run_once(client_for(server), FakePlanBrowser(error=error))
    got = server.jobs["job1"]["error"]
    assert got == {"code": "plan_failed", "message": "LinkedIn shows no profile at that address", "step": "top",
                   "evidence": {"url": "https://fixture.test/in/nobody/", "title": "Page not found"}}


@pytest.mark.parametrize("code, step", [("url_blocked", "open"), ("off_site_redirect", None),
                                        ("job_timeout", "top"), ("browser_unavailable", None)])
def test_every_plan_failure_keeps_its_code_and_step(server, code, step):
    server.add_job(plan_job())
    loop.run_once(client_for(server), FakePlanBrowser(error=RenderError(code, "why", {"url": "https://fixture.test/"},
                                                                         step=step)))
    got = server.jobs["job1"]["error"]
    assert (got["code"], got["step"]) == (code, step)


def test_runner_needs_login_prints_the_hint_and_reports_it(server, capsys):
    server.add_job(plan_job())
    error = RenderError("runner_needs_login", "fixture: not signed in", {"url": "https://fixture.test/authwall"},
                        step="session")
    loop.run_once(client_for(server), FakePlanBrowser(error=error))
    hint = NEEDS_LOGIN.format(site_id="fixture-test")
    got = server.jobs["job1"]["error"]
    assert got["code"] == "runner_needs_login" and got["step"] == "session" and got["message"] == hint
    assert "uv run scraper0 agent login fixture-test" in hint
    err = capsys.readouterr().err
    assert hint in err.splitlines()
    assert "error_code=runner_needs_login" in err


def test_an_unexpected_error_of_the_browser_is_plan_failed(server):
    server.add_job(plan_job())
    loop.run_once(client_for(server), FakePlanBrowser(error=ValueError("boom")))
    got = server.jobs["job1"]["error"]
    assert got["code"] == "plan_failed" and "ValueError: boom" in got["message"]


def test_a_browser_that_cannot_run_plans_answers_unsupported_job(server):
    class RenderOnly:
        def render(self, url, timeout_s=75, block_resources=True):
            raise AssertionError("not called")
    server.add_job(plan_job())
    loop.run_once(client_for(server), RenderOnly())
    assert server.jobs["job1"]["error"]["code"] == "unsupported_job"


def test_step_notes_are_posted_and_a_cancel_stops_the_run(server):
    server.add_job(plan_job())
    seen = {}

    def on_run(progress):
        assert progress("Opening the profile", {"step": "open"}) is False
        server.jobs["job1"]["cancel"] = True                        # the caller cancels while the plan runs
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            if progress("Checking the sign-in", {"step": "session"}):
                seen["stopped"] = True
                raise RenderError("cancelled", "the job was cancelled while the plan was running")
            time.sleep(0.05)
    loop.run_once(client_for(server), FakePlanBrowser(on_run=on_run), heartbeat_s=30)
    assert seen == {"stopped": True}
    job = server.jobs["job1"]
    assert job["status"] == "cancelled" and job["error"]["code"] == "cancelled"
    messages = [p.get("message") for p in job["progress"]]
    assert "Opening the profile" in messages and {"step": "open"} in [p.get("data") for p in job["progress"]]


def test_the_note_callback_never_waits_on_the_network(server):
    server.add_job(plan_job())
    timings = []
    server.hooks["/progress"] = lambda: time.sleep(0.3)                 # a slow link

    def on_run(progress):
        for i in range(5):
            t0 = time.monotonic()
            progress(f"step {i}", {"step": str(i)})
            timings.append(time.monotonic() - t0)
    loop.run_once(client_for(server), FakePlanBrowser(on_run=on_run), heartbeat_s=30)
    assert max(timings) < 0.1
    assert server.jobs["job1"]["status"] == "succeeded"


# ------------------------------------------------------------------ the plan wire

def test_to_plan_wire_caps_the_output_and_the_calls():
    big = a_run(output={"blob": "x" * (plans.MAX_OUTPUT_BYTES + 10)})
    with pytest.raises(RenderError) as e:
        to_plan_wire(big, GENERIC)
    assert e.value.code == "result_too_large" and "1000000" in e.value.message

    calls = [{"method": "GET", "url": f"https://fixture.test/api/{i}", "status": 200, "content_type": "application/json",
              "response": '{"ok": true}', "headers": {"x": "y"}, "body": "a=1"} for i in range(MAX_CALLS + 5)]
    calls[0]["response"] = "y" * (MAX_CALL_BODY_BYTES + 1)
    wire = to_plan_wire(a_run(calls=calls), GENERIC)
    assert len(wire["calls"]) == MAX_CALLS
    assert wire["calls"][0]["response"] is None and wire["calls"][1]["response"] == '{"ok": true}'
    assert set(wire["calls"][1]) == {"method", "url", "status", "content_type", "response"}   # no headers, no body


def test_a_too_large_output_is_reported_not_sent(server):
    server.add_job(plan_job())
    loop.run_once(client_for(server), FakePlanBrowser(run=a_run(output={"blob": "x" * 1_100_000})))
    assert server.jobs["job1"]["error"]["code"] == "result_too_large"
    assert server.bodies("/complete") == []


def test_a_plan_result_carries_no_html_screenshot_or_cookie_even_if_the_run_has_them(server):
    run = a_run()
    run.stats = {**run.stats, "html": "<html>", "cookies": [{"name": "li_at"}]}
    server.add_job(plan_job())
    loop.run_once(client_for(server), FakePlanBrowser(run=run))
    result = server.jobs["job1"]["result"]
    assert set(result) == PLAN_KEYS and "html" not in result["stats"] and "cookies" not in result["stats"]


# ------------------------------------------------------------------ agent login (offline)

@pytest.fixture
def home(tmp_path, monkeypatch):
    monkeypatch.delenv(store.HOME_ENV, raising=False)
    monkeypatch.delenv(agent_cli.SERVER_ENV, raising=False)
    return tmp_path / "agent-home"


@pytest.fixture
def cli(home, monkeypatch, capsys):
    fake = FakeRunnerServer()
    monkeypatch.setattr(agent_cli, "HTTP_FACTORY", fake.http)
    monkeypatch.setattr(browser_mod, "is_public_url", lambda url: True)    # fixture.test resolves nowhere

    def run(*argv):
        code = agent_cli.main([*argv, "--home", str(home)])
        out = capsys.readouterr()
        return code, out.out, out.err
    run.server, run.home = fake, home
    return run


def fake_login_browser(monkeypatch, signed_in=True, later=False, error=None, sign_in_error=None):
    made = {}

    class LoginBrowser:
        channel = "chromium"

        def __init__(self, profile, browser="auto", headless=False, allow_hosts=(), allow=None):
            made.update(profile=profile, headless=headless, allow_hosts=allow_hosts)

        def start(self):
            if error:
                raise error

        def sign_in(self, descriptor, timeout_s=600, poll_s=2.0, on_wait=None):
            made.update(descriptor=descriptor, timeout_s=timeout_s, poll_s=poll_s)
            if sign_in_error:
                raise sign_in_error
            if signed_in and not later:
                return True
            on_wait()
            made["waited"] = True
            return bool(later)

        def close(self):
            made["closed"] = True
    monkeypatch.setattr(browser_mod, "LocalBrowser", LoginBrowser)
    monkeypatch.setattr(browser_mod, "plain_chrome_command", lambda profile: None)
    return made


def paired_login(cli):
    assert cli("pair", CODE, "--server", BASE_URL)[0] == 0
    cli.server.sign_ins["fixture-test"] = dict(SIGN_IN)


def test_login_when_already_signed_in_reports_ok_and_exits_0(cli, monkeypatch):
    made = fake_login_browser(monkeypatch)
    paired_login(cli)
    code, out, err = cli("login", "fixture-test", "--headless", "--timeout", "30")
    assert code == 0, err
    assert out.strip().splitlines()[-1] == "already signed in to fixture-test: this runner will read fixture-test as you"
    assert "Sign in to" not in out
    assert cli.server.sessions == {"fixture-test": {"state": "ok"}}
    body = cli.server.bodies("/v1/runner/sessions/fixture-test")
    assert body == [{"state": "ok"}]                                   # only a site id and a state are sent
    assert made["descriptor"] == {k: SIGN_IN[k] for k in ("base_url", "sign_in_url", "check_url", "logged_in")}
    assert made["timeout_s"] == 30 and made["poll_s"] == 2 and made["closed"] and made["headless"]


def test_login_waits_for_the_person_then_reports_ok(cli, monkeypatch):
    made = fake_login_browser(monkeypatch, later=True)
    paired_login(cli)
    code, out, err = cli("login", "fixture-test")
    assert code == 0, err
    assert "Sign in to fixture-test in the Chrome window that opened (waiting up to 10 min)" in out
    assert out.strip().splitlines()[-1] == "signed in: this runner will read fixture-test as you"
    assert "already signed in" not in out
    assert made["waited"] and cli.server.sessions == {"fixture-test": {"state": "ok"}}


def fake_plain_chrome(monkeypatch, tmp_path, signs_in=True, checks=None):
    """The plain (unautomated) Chrome path of `agent login`: the automated browser only checks, before and after
    a plain Chrome process the person signs in with."""
    calls, state = {"checks": [], "popen": []}, {"signed_in": False}

    class CheckBrowser:
        channel = "chrome"

        def __init__(self, profile, browser="auto", headless=False, allow_hosts=(), allow=None):
            pass

        def start(self):
            pass

        def sign_in(self, descriptor, timeout_s=600, poll_s=2.0, on_wait=None):
            calls["checks"].append(timeout_s)
            assert on_wait is None
            return state["signed_in"]

        def close(self):
            pass

    import subprocess
    real_popen = subprocess.Popen

    class Proc:
        def __new__(cls, cmd, **kw):
            if cmd[0] != "/fake/chrome":                 # `ps` and anything else: the real thing
                return real_popen(cmd, **kw)
            return super().__new__(cls)

        def __init__(self, cmd, **kw):
            calls["popen"].append(cmd)
            state["signed_in"] = signs_in            # the person signed in, then quit Chrome

        def wait(self, timeout=None):
            return 0

    monkeypatch.setattr(browser_mod, "LocalBrowser", CheckBrowser)
    monkeypatch.setattr(browser_mod, "plain_chrome_command",
                        lambda profile: ["/fake/chrome", f"--user-data-dir={profile}", "--use-mock-keychain"])
    monkeypatch.setattr(subprocess, "Popen", Proc)
    return calls


def test_login_opens_a_plain_chrome_so_google_sign_in_works(cli, monkeypatch, tmp_path):
    calls = fake_plain_chrome(monkeypatch, tmp_path)
    paired_login(cli)
    code, out, err = cli("login", "fixture-test")
    assert code == 0, err
    assert "Google sign-in works there" in out
    assert out.strip().splitlines()[-1] == "signed in: this runner will read fixture-test as you"
    assert calls["checks"] == [0, 0]                                  # checked before and after, never waited on
    (cmd,) = calls["popen"]
    assert cmd[0] == "/fake/chrome" and cmd[-1] == SIGN_IN["sign_in_url"]
    assert not any("automation" in a or "remote-debugging" in a for a in cmd)
    assert cli.server.sessions == {"fixture-test": {"state": "ok"}}


def test_login_with_plain_chrome_not_signed_in_exits_4(cli, monkeypatch, tmp_path):
    calls = fake_plain_chrome(monkeypatch, tmp_path, signs_in=False)
    paired_login(cli)
    code, _, err = cli("login", "fixture-test")
    assert code == 4 and "not signed in" in err
    assert len(calls["popen"]) == 1 and cli.server.sessions == {}


def test_login_already_signed_in_opens_no_plain_chrome(cli, monkeypatch, tmp_path):
    calls = fake_plain_chrome(monkeypatch, tmp_path)
    paired_login(cli)
    import subprocess
    monkeypatch.setattr(browser_mod, "LocalBrowser", type("B", (), {
        "channel": "chrome", "__init__": lambda self, *a, **k: None, "start": lambda self: None,
        "sign_in": lambda self, d, timeout_s=0, poll_s=2.0, on_wait=None: True, "close": lambda self: None}))
    code, out, _ = cli("login", "fixture-test")
    assert code == 0 and "already signed in" in out and calls["popen"] == []
    assert subprocess.Popen is not None


def test_plain_chrome_command_matches_the_runner_keychain(tmp_path, monkeypatch):
    import sys
    fake = tmp_path / "chrome"
    fake.write_text("")
    key = "linux" if sys.platform.startswith("linux") else sys.platform
    monkeypatch.setitem(browser_mod._CHROME_BINARIES, key, [str(fake)])
    cmd = browser_mod.plain_chrome_command(tmp_path / "profile")
    assert cmd[0] == str(fake) and f"--user-data-dir={tmp_path / 'profile'}" in cmd
    assert "--use-mock-keychain" in cmd and "--password-store=basic" in cmd
    assert not any("automation" in a for a in cmd)
    monkeypatch.setitem(browser_mod._CHROME_BINARIES, key, [str(tmp_path / "missing")])
    assert browser_mod.plain_chrome_command(tmp_path / "profile") is None


def test_login_timeout_exits_4_and_reports_nothing(cli, monkeypatch):
    fake_login_browser(monkeypatch, signed_in=False)
    paired_login(cli)
    code, _, err = cli("login", "fixture-test", "--timeout", "1")
    assert code == 4 and "not signed in" in err
    assert cli.server.sessions == {} and cli.server.bodies("/v1/runner/sessions/fixture-test") == []


@pytest.mark.parametrize("field, value", [
    ("sign_in_url", "https://evil.example/login"),
    ("check_url", "https://fixture.test.evil.example/feed/"),
    ("check_url", "http://fixture.test:8080/feed/"),
    ("sign_in_url", "https://user:pw@fixture.test/login"),
    ("sign_in_url", "javascript:alert(1)"),
    ("logged_in", None),
])
def test_login_refuses_a_descriptor_that_is_not_on_the_site(cli, monkeypatch, field, value):
    made = fake_login_browser(monkeypatch)
    paired_login(cli)
    cli.server.sign_ins["fixture-test"][field] = value
    code, _, err = cli("login", "fixture-test")
    assert code == 1 and "the server sent a sign-in address that is not on fixture-test" in err
    assert "descriptor" not in made and cli.server.sessions == {}


def test_login_refuses_a_private_address_unless_allow_host_names_it(cli, monkeypatch):
    monkeypatch.setattr(browser_mod, "is_public_url", lambda url: False)
    fake_login_browser(monkeypatch)
    paired_login(cli)
    cli.server.sign_ins["fixture-test"].update(base_url="http://127.0.0.1:9", sign_in_url="http://127.0.0.1:9/login",
                                               check_url="http://127.0.0.1:9/feed/")
    assert cli("login", "fixture-test")[0] == 1
    assert cli("login", "fixture-test", "--allow-host", "127.0.0.1:9")[0] == 0


def test_login_exit_codes_for_unknown_site_rejected_token_and_no_browser(cli, monkeypatch):
    assert cli("login", "fixture-test")[0] == 1                       # not paired
    fake_login_browser(monkeypatch)
    paired_login(cli)
    code, _, err = cli("login", "nowhere-com")
    assert code == 1 and "scraper0 knows no sign-in page for nowhere-com" in err

    fake_login_browser(monkeypatch, error=RenderError("browser_unavailable", "Chrome is not installed"))
    code, _, err = cli("login", "fixture-test")
    assert code == 3 and "Chrome is not installed" in err and cli.server.sessions == {}

    fake_login_browser(monkeypatch, sign_in_error=RenderError("browser_unavailable", "the browser stopped answering"))
    assert cli("login", "fixture-test")[0] == 3

    cli.server.revoked = True
    code, _, err = cli("login", "fixture-test")
    assert code == 2 and "revoked" in err

    cli.server.revoked = False
    cli.server.network_down = 1
    code, _, err = cli("login", "fixture-test")
    assert code == 2 and "could not reach" in err


def test_login_refuses_while_the_runner_has_the_profile_open(cli, monkeypatch):
    fake_login_browser(monkeypatch)
    monkeypatch.setattr(browser_mod, "profile_pids", lambda profile: {4242})
    paired_login(cli)
    code, _, err = cli("login", "fixture-test")
    assert code == 3 and "stop `scraper0 agent run` first" in err


def test_login_refuses_while_run_holds_the_profile_under_another_spelling(cli, monkeypatch, tmp_path):
    """`agent run` started with a symlinked home: its Chrome's command line names the other spelling (R4)."""
    made = fake_login_browser(monkeypatch)
    paired_login(cli)
    home = cli.home
    store.profile_dir(home).mkdir(parents=True, exist_ok=True)
    alias = tmp_path / "alias-home"
    alias.symlink_to(home)
    held = f"/Applications/Google Chrome --user-data-dir={store.profile_dir(alias)} --no-first-run"
    monkeypatch.setattr(browser_mod, "_processes", lambda: [(4242, 1, held)])
    code, _, err = cli("login", "fixture-test")
    assert code == 3 and "stop `scraper0 agent run` first" in err and "profile" not in made


# ------------------------------------------------------------------ for real (headless Chromium)

COOKIE = "sess_token"
COOKIE_VALUE = "Zk3q9TnW2xY7pLm4Rs8vB1cD"          # token-like: 24 characters, letters and digits


class Fixture(ThreadingHTTPServer):
    """A small signed-in site: `/signin` sets the session cookie; `/in/<handle>/` shows a profile when it is there
    (a sign-in wall otherwise); `/in/leaky/` puts the cookie's value in its name; `/in/away/` redirects to `other`;
    `/login` signs in by itself after 300 ms; `/feed/` is the check page."""
    daemon_threads = True

    def __init__(self):
        super().__init__(("127.0.0.1", 0), _FixtureHandler)
        self.other = ""
        threading.Thread(target=self.serve_forever, daemon=True).start()

    @property
    def host(self) -> str:
        return f"127.0.0.1:{self.server_address[1]}"

    @property
    def url(self) -> str:
        return f"http://{self.host}"

    def stop(self):
        self.shutdown()
        self.server_close()


class _FixtureHandler(BaseHTTPRequestHandler):
    def do_GET(self):  # noqa: N802
        path = self.path.partition("?")[0]
        signed_in = f"{COOKIE}={COOKIE_VALUE}" in (self.headers.get("Cookie") or "")
        headers = {"Content-Type": "text/html; charset=utf-8"}
        status = 200
        if path == "/signin":
            headers["Set-Cookie"] = f"{COOKIE}={COOKIE_VALUE}; Path=/; HttpOnly"
            body = "<html><body><main><h1>signed in</h1></main></body></html>"
        elif path == "/signout":
            headers["Set-Cookie"] = f"{COOKIE}=; Path=/; Max-Age=0"
            body = "<html><body>bye</body></html>"
        elif path == "/login":
            body = ("<html><body><form><input id='u'></form><script>setTimeout(function(){"
                    "fetch('/signin').then(function(){ location.href = '/feed/'; }); }, 300);</script></body></html>")
        elif path == "/in/away/":
            status, headers["Location"], body = 302, self.server.other + "/", ""
        elif path.startswith("/in/") or path == "/feed/":
            handle = path.strip("/").split("/")[-1]
            if not signed_in:
                body = "<html><head><title>Sign in</title></head><body><main><h1>Join now</h1></main></body></html>"
            else:
                name = f"Leaky {COOKIE_VALUE}" if handle == "leaky" else f"Person {handle}"
                body = (f"<html><head><title>{name}</title></head><body><header><span id='me'>me</span></header>"
                        f"<main><h1>{name}</h1></main></body></html>")
        else:
            status, body = 404, "<html><body>not found</body></html>"
        data = body.encode()
        self.send_response(status)
        for k, v in headers.items():
            self.send_header(k, v)
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def log_message(self, *args):
        pass


@pytest.fixture
def fixture_sites():
    site, other = Fixture(), Fixture()
    site.other = other.url
    yield site, other
    site.stop()
    other.stop()


@pytest.fixture
def real_browser(tmp_path, fixture_sites):
    site, other = fixture_sites
    b = LocalBrowser(tmp_path / "profile", browser="chromium", headless=True, allow_hosts=(site.host, other.host))
    yield b
    b.close()


def fast_plan(**changes) -> dict:
    p = copy.deepcopy(PLAN)
    p["steps"][1]["logged_in"]["timeout_ms"] = 1500
    p["timeout_ms"] = 5000
    p.update(changes)
    return p


def sign_in_profile(b, site):
    b.render(site.url + "/signin", timeout_s=30)


@pytest.mark.browser
def test_run_plan_reads_a_signed_in_page_in_the_profile(real_browser, fixture_sites):
    site, _ = fixture_sites
    sign_in_profile(real_browser, site)
    run = real_browser.run_plan(fast_plan(), {"handle": "williamhgates"}, site.url, timeout_s=30)
    assert run.output == {"handle": "williamhgates", "name": "Person williamhgates"}
    assert run.session == "ok" and run.final_url == site.url + "/in/williamhgates/"
    assert run.stats["ai_calls"] == 0 and run.calls == []
    assert COOKIE_VALUE in real_browser.cookie_secrets(site.url)       # rule 4: the profile's session cookie
    assert len(real_browser._ctx.pages) <= 1                          # the plan's tab was closed


@pytest.mark.browser
def test_run_plan_reports_a_logged_out_profile_as_runner_needs_login(real_browser, fixture_sites):
    site, _ = fixture_sites
    with pytest.raises(RenderError) as e:
        real_browser.run_plan(fast_plan(), {"handle": "williamhgates"}, site.url, timeout_s=30)
    assert e.value.code == "runner_needs_login" and e.value.step == "session"
    assert e.value.evidence["url"] == site.url + "/in/williamhgates/"


@pytest.mark.browser
def test_run_plan_refuses_a_goto_off_the_site_and_a_redirect_away(real_browser, fixture_sites):
    site, other = fixture_sites
    sign_in_profile(real_browser, site)
    off = fast_plan()
    off["steps"][0]["url"] = other.url + "/in/{input.handle}/"
    with pytest.raises(RenderError) as e:
        real_browser.run_plan(off, {"handle": "williamhgates"}, site.url, timeout_s=30)
    assert e.value.code == "url_blocked" and e.value.step == "open" and "not a page of" in e.value.message

    with pytest.raises(RenderError) as e:
        real_browser.run_plan(fast_plan(), {"handle": "away"}, site.url, timeout_s=30)
    assert e.value.code == "off_site_redirect" and e.value.step == "open"
    assert e.value.evidence["final_url"].startswith(other.url)


@pytest.mark.browser
def test_a_plan_step_that_fails_is_plan_failed_with_its_step(real_browser, fixture_sites):
    site, _ = fixture_sites
    sign_in_profile(real_browser, site)
    p = fast_plan()
    p["steps"].insert(2, {"id": "found", "type": "expect", "all": [{"visible": [{"css": "#nothing"}],
                                                                     "timeout_ms": 500}],
                          "message": "the fixture shows no profile at that address"})
    with pytest.raises(RenderError) as e:
        real_browser.run_plan(p, {"handle": "williamhgates"}, site.url, timeout_s=30)
    assert e.value.code == "plan_failed" and e.value.step == "found"
    assert "the fixture shows no profile at that address" in e.value.message


@pytest.mark.browser
def test_sign_in_already_signed_in_then_signed_in_later_then_timeout(real_browser, fixture_sites, monkeypatch):
    monkeypatch.setattr(browser_mod, "SIGN_IN_FIRST_MS", 2000)       # the first check waits 15 s in real use
    site, _ = fixture_sites
    descriptor = {"base_url": site.url, "sign_in_url": site.url + "/login", "check_url": site.url + "/feed/",
                  "logged_in": {"visible": [{"css": "#me"}]}}
    waited = []
    assert real_browser.sign_in(descriptor, timeout_s=20, poll_s=0.2, on_wait=lambda: waited.append(1)) is True
    assert waited == [1]                                              # the fixture's /login signed in by itself
    assert real_browser.sign_in(descriptor, timeout_s=5, poll_s=0.2, on_wait=lambda: waited.append(2)) is True
    assert waited == [1]                                              # already signed in: no waiting

    real_browser.render(site.url + "/signout", timeout_s=30)
    real_browser.close()                                              # the signed-in tabs of the first call go too
    never = dict(descriptor, sign_in_url=site.url + "/feed/")         # a page that never signs anyone in
    t0 = time.monotonic()
    assert real_browser.sign_in(never, timeout_s=1.5, poll_s=0.2, on_wait=lambda: waited.append(3)) is False
    assert waited == [1, 3] and time.monotonic() - t0 < 30


@pytest.mark.browser
def test_a_plan_job_through_the_loop_strips_the_profile_s_cookie_value(real_browser, fixture_sites, capsys):
    site, _ = fixture_sites
    sign_in_profile(real_browser, site)
    server = FakeRunnerServer().paired()
    server.add_job(plan_job(handle="leaky", plan=fast_plan(), base_url=site.url))
    loop.run_once(client_for(server), real_browser)
    job = server.jobs["job1"]
    assert job["status"] == "succeeded", job
    assert job["result"]["output"] == {"handle": "leaky", "name": "Leaky [redacted]"}
    assert all(COOKIE_VALUE.encode() not in raw for raw in server.raw)
    assert COOKIE_VALUE not in capsys.readouterr().err
    assert json.dumps(job["result"]).count("[redacted]") == 1
