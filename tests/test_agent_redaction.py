"""Strip on the machine (spec/local-runner.md P2.1, the user's decision): login tokens and session values never leave
the runner's machine, in results, failure reports, progress messages or log lines.

Each test plants token values in what a (fake) browser hands the real agent loop, then looks at every byte the fake
server received (`runner_fake.raw`: request line, headers and body as sent) and at everything printed on stderr."""
import pytest
from runner_fake import BASE_URL, CODE, TOKEN, FakeRunnerServer, plan_job, render_job

from scraper0.agent import browser as browser_mod
from scraper0.agent import cli as agent_cli
from scraper0.agent import loop, store
from scraper0.agent.browser import RenderError
from scraper0.agent.client import AgentClient
from scraper0.agent.plans import PlanRun
from scraper0.core.render import CapturedRequest, RenderResult

MARK = "[redacted]"
EXACT = "Qx7mZp2Lw9Rt4Vn8Ks3B"                                  # a session cookie value (only rule 4 finds it)
JWT = "eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxMjM0NTY3ODkwIn0.c2lnbmF0dXJlLXZhbHVlLWhlcmU"
LI_AT = "AQEDARaBcDeFgHiJkLmNoPqRsTuVwXyZ0123456789abcd"         # LinkedIn's li_at shape
AJAX = "ajax:4829301928374651029"                                # LinkedIn's JSESSIONID / CSRF shape
CSRF = "cv-1f2e3d4c5b6a7980"                                     # found only by its parameter's name
HIDDEN = "hv-77aa88bb99cc00dd"                                   # found only as a hidden input with a secret name
PASSWORD = "pw-not-for-the-server-42"                            # a JSON key with a secret name
RAW = "rawBearerValue0123456789xyz"                              # a dropped Authorization header's value
TOKENS = [EXACT, JWT, LI_AT, AJAX, CSRF, HIDDEN, PASSWORD, RAW]

SITE = "https://example.com"
LEAKY_URL = f"{SITE}/u/{EXACT}/?csrfToken={CSRF}&page=2"


@pytest.fixture
def server():
    return FakeRunnerServer().paired()


def client_for(server) -> AgentClient:
    return AgentClient(BASE_URL, TOKEN, http=server.http())


def assert_nothing_leaked(server, err: str):
    assert server.raw, "the fake server saw nothing"
    everything = b"\n".join(server.raw)
    for token in TOKENS:
        assert token.encode() not in everything, f"{token} reached the server"
        assert token not in err, f"{token} was printed: {err}"
    assert MARK.encode() in everything


def leaky_render() -> RenderResult:
    html = (f'<html><head><title>Feed</title><meta name="csrf-token" content="{AJAX}"></head><body>'
            f'<form><input type="hidden" name="loginCsrfParam" value="{HIDDEN}"></form>'
            f'<p>Signed in as {EXACT}</p><code style="display:none">{{&quot;JSESSIONID&quot;:&quot;{AJAX}&quot;,'
            f'&quot;csrfToken&quot;:&quot;{CSRF}&quot;}}</code><script>var t = "{JWT}";</script>'
            f'<h1>Plain profile content</h1></body></html>')
    calls = [
        CapturedRequest("POST", f"{SITE}/api/me?access_token={LI_AT}&lang=en",
                        {"content-type": "application/json", "csrf-token": AJAX},
                        f'{{"password": "{PASSWORD}", "q": "{EXACT}"}}', 200, "application/json",
                        f'{{"token": "{JWT}", "name": "Ok", "echo": "{RAW}"}}', ["authorization"],
                        {"content-type": "application/json", "x-trace": f"user {EXACT}", "set-cookie": f"li_at={LI_AT}"},
                        raw_secret_values={"authorization": f"Bearer {RAW}"}),
    ]
    return RenderResult(html=html, final_url=LEAKY_URL, json_responses=[], requests=calls)


class LeakyBrowser:
    """A browser whose every output carries token values, and whose profile has EXACT as a session cookie."""
    def __init__(self, render_result=None, render_error=None, plan_run=None, plan_error=None, notes=()):
        self.render_result, self.render_error = render_result, render_error
        self.plan_run, self.plan_error, self.notes = plan_run, plan_error, notes
        self.asked = []

    def cookie_secrets(self, url):
        self.asked.append(url)
        return [EXACT, f'"{EXACT}"']

    def render(self, url, timeout_s=75, block_resources=True):
        if self.render_error:
            raise self.render_error
        return self.render_result

    def run_plan(self, plan, input, base_url, timeout_s=90, progress=None):
        for message, data in self.notes:
            progress(message, data)
        if self.plan_error:
            raise self.plan_error
        return self.plan_run


def leaky_plan_run() -> PlanRun:
    return PlanRun(output={"name": f"Leaky {EXACT}", "headline": "Chair, Gates Foundation", "blob": f"see {JWT}",
                           "nested": {"csrfToken": CSRF, "profile_url": f"{SITE}/in/x/?trk=a&sid={AJAX}"},
                           "list": [{"li_at": LI_AT}, f"password={PASSWORD}"]},
                   session="ok", final_url=LEAKY_URL,
                   calls=[{"method": "GET", "url": f"{SITE}/voyager/api/me?csrfToken={CSRF}", "status": 200,
                           "content_type": "application/json",
                           "response": f'{{"JSESSIONID": "{AJAX}", "miniProfile": {{"name": "{EXACT}"}}}}'}],
                   stats={"outcomes": {"open": "ok"}, "alternatives": {}, "targets": {}, "retries": {}, "ms": 5,
                          "ai_calls": 0})


# ------------------------------------------------------------------ results

def test_a_render_result_is_stripped_before_it_is_sent(server, capsys):
    server.add_job(render_job(url=LEAKY_URL))
    browser = LeakyBrowser(render_result=leaky_render())
    loop.run_once(client_for(server), browser)
    job = server.jobs["job1"]
    assert job["status"] == "succeeded", job
    assert_nothing_leaked(server, capsys.readouterr().err)
    wire = job["result"]
    assert "Plain profile content" in wire["html"] and "Signed in as [redacted]" in wire["html"]
    assert wire["final_url"] == f"{SITE}/u/{MARK}/?csrfToken={MARK}&page=2"
    call = wire["requests"][0]
    assert "csrf-token" not in call["headers"] and set(call["secret_headers"]) == {"authorization", "csrf-token"}
    assert "set-cookie" not in call["response_headers"] and call["response_headers"]["x-trace"] == f"user {MARK}"
    assert '"name": "Ok"' in call["response"]
    assert browser.asked and all(u == LEAKY_URL for u in browser.asked)


def test_a_plan_result_is_stripped_before_it_is_sent(server, capsys):
    server.add_job(plan_job(base_url=SITE))
    browser = LeakyBrowser(plan_run=leaky_plan_run())
    loop.run_once(client_for(server), browser)
    job = server.jobs["job1"]
    assert job["status"] == "succeeded", job
    assert_nothing_leaked(server, capsys.readouterr().err)
    out = job["result"]["output"]
    assert out["name"] == f"Leaky {MARK}" and out["headline"] == "Chair, Gates Foundation"   # content untouched
    assert out["nested"]["csrfToken"] == MARK and out["list"][0]["li_at"] == MARK
    assert job["result"]["final_url"] == f"{SITE}/u/{MARK}/?csrfToken={MARK}&page=2"
    assert browser.asked == [SITE, SITE]                             # before the run, and after it (new cookies)


# ------------------------------------------------------------------ failures, progress, logs

def test_a_render_failure_report_is_stripped(server, capsys):
    server.add_job(render_job(url=LEAKY_URL))
    error = RenderError("render_failed", f"the page at {LEAKY_URL} failed with {JWT} and {EXACT}",
                        {"url": LEAKY_URL, "title": f"Hello {AJAX}"})
    loop.run_once(client_for(server), LeakyBrowser(render_error=error))
    err = capsys.readouterr().err
    assert_nothing_leaked(server, err)
    got = server.jobs["job1"]["error"]
    assert got["code"] == "render_failed" and got["evidence"]["url"] == f"{SITE}/u/{MARK}/?csrfToken={MARK}&page=2"
    assert got["evidence"]["title"] == f"Hello {MARK}"
    assert "agent_claimed" in err and "agent_job_done" in err and f"/u/{MARK}/" in err


def test_a_plan_failure_report_and_its_progress_messages_are_stripped(server, capsys):
    server.add_job(plan_job(base_url=SITE))
    notes = [(f"Opening {LEAKY_URL}", {"url": LEAKY_URL, "token": EXACT, "step": "open"}),
             (f"Got cookie li_at={LI_AT} and {AJAX}", {"note": f"Bearer {RAW}"})]
    error = RenderError("plan_failed", f"no element matched on {LEAKY_URL}; the page said {JWT} password={PASSWORD}",
                        {"url": LEAKY_URL, "title": f"{EXACT} | Feed"}, step="top")
    loop.run_once(client_for(server), LeakyBrowser(plan_error=error, notes=notes), heartbeat_s=0.05)
    assert_nothing_leaked(server, capsys.readouterr().err)
    job = server.jobs["job1"]
    assert job["error"]["step"] == "top" and job["error"]["evidence"]["title"] == f"{MARK} | Feed"
    messages = [p.get("message") or "" for p in job["progress"]]
    assert any(m.startswith(f"Opening {SITE}/u/{MARK}/") for m in messages), messages
    data = [p["data"] for p in job["progress"] if p.get("data")]
    assert {"url": f"{SITE}/u/{MARK}/?csrfToken={MARK}&page=2", "token": MARK, "step": "open"} in data


def test_the_needs_login_hint_and_the_run_command_s_log_lines_are_stripped(server, home, monkeypatch, capsys):
    """Through `scraper0 agent run --once`: the hint, `agent_claimed url=…` and `agent_job_done`."""
    fake = FakeRunnerServer()
    monkeypatch.setattr(agent_cli, "HTTP_FACTORY", fake.http)

    class RunBrowser(LeakyBrowser):
        channel = "chromium"

        def __init__(self, *a, **k):
            super().__init__(render_error=RenderError("off_site_redirect", f"left for {LEAKY_URL}",
                                                      {"url": LEAKY_URL, "final_url": f"https://evil.example/?sid={EXACT}"}))

        def start(self):
            pass

        def close(self):
            pass
    monkeypatch.setattr(browser_mod, "LocalBrowser", RunBrowser)
    assert agent_cli.main(["pair", CODE, "--server", BASE_URL, "--home", str(home)]) == 0
    fake.add_job(render_job(url=LEAKY_URL))
    assert agent_cli.main(["run", "--once", "--headless", "--home", str(home)]) == 0
    err = capsys.readouterr().err
    assert_nothing_leaked(fake, err)
    assert "agent_claimed" in err and f"url={SITE}/u/{MARK}/" in err

    fake.add_job(plan_job("job2", base_url=SITE))
    RunBrowser.__init__ = lambda self, *a, **k: LeakyBrowser.__init__(
        self, plan_error=RenderError("runner_needs_login", f"not signed in ({EXACT})", {"url": LEAKY_URL},
                                     step="session"))
    assert agent_cli.main(["run", "--once", "--headless", "--home", str(home)]) == 0
    err = capsys.readouterr().err
    assert_nothing_leaked(fake, err)
    assert "uv run scraper0 agent login fixture-test" in err


@pytest.fixture
def home(tmp_path, monkeypatch):
    monkeypatch.delenv(store.HOME_ENV, raising=False)
    monkeypatch.delenv(agent_cli.SERVER_ENV, raising=False)
    return tmp_path / "agent-home"


def test_emit_strips_every_field(capsys):
    loop.emit("agent_claimed", job="j", url=f"https://example.com/?csrfToken={CSRF}", note=f"Bearer {RAW}",
              jwt=JWT, li=LI_AT)
    err = capsys.readouterr().err
    assert all(t not in err for t in TOKENS) and err.startswith("agent_claimed job=j url=https://example.com/?csrfToken=")


# ------------------------------------------------------------------ the door: the client's own pass

def test_the_client_strips_what_a_careless_caller_hands_it(server):
    """The client is the last door: shapes, names and URLs are stripped even when the caller did no redaction."""
    server.add_job(plan_job())
    client = client_for(server)
    assert client.claim() is not None
    client.progress("job1", message=f"at {SITE}/?csrfToken={CSRF} with {JWT}", data={"li_at": LI_AT, "n": 1})
    client.complete("job1", {"output": {"t": f"Bearer {RAW}", "password": PASSWORD, "ok": "Bill Gates"},
                             "session": "ok", "final_url": f"{SITE}/?access_token={LI_AT}",
                             "calls": [{"method": "GET", "url": f"{SITE}/x?csrf={CSRF}", "status": 200,
                                        "content_type": "application/json", "response": f'{{"JSESSIONID": "{AJAX}"}}'}],
                             "stats": {"outcomes": {"open": "ok"}, "ai_calls": 0, "failed_step": None}}, 10)
    server.add_job(render_job("job2"))
    assert client.claim() is not None
    client.fail("job2", "render_failed", f"failed: {JWT} {AJAX}", step="goto",
                evidence={"url": f"{SITE}/?sid={CSRF}", "title": f"li_at={LI_AT}"})
    everything = b"\n".join(server.raw)
    for token in (JWT, LI_AT, AJAX, CSRF, PASSWORD, RAW):
        assert token.encode() not in everything, token
    result = server.jobs["job1"]["result"]
    assert result["output"]["ok"] == "Bill Gates" and result["session"] == "ok"
    assert result["stats"] == {"outcomes": {"open": "ok"}, "ai_calls": 0, "failed_step": None}


# ------------------------------------------------------------------ library log lines (R1)

@pytest.fixture
def restore_logging():
    import logging

    import structlog
    saved = structlog.get_config()
    root = logging.getLogger()
    handlers, levels = list(root.handlers), {n: logging.getLogger(n).level for n in ("httpx", "httpcore")}
    yield
    structlog.configure(**saved)
    root.handlers[:] = handlers
    for n, lvl in levels.items():
        logging.getLogger(n).setLevel(lvl)


def test_library_warning_lines_on_stderr_are_stripped(capsys, restore_logging):
    """A structlog or stdlib WARNING a library writes while the agent runs passes GENERIC too (P2.1)."""
    import logging

    import structlog
    agent_cli._quiet_logging()
    log = structlog.get_logger("some.library")
    log.info("hidden below WARNING", url=f"{SITE}/?csrfToken={CSRF}")
    log.warning(f"fetch failed for {SITE}/?csrfToken={CSRF} with Bearer {RAW}", token=JWT, li=LI_AT,
                nested={"password": PASSWORD, "ok": "kept"})
    try:
        raise ValueError(f"boom {AJAX}")
    except ValueError:
        log.exception("library crashed")
    logging.getLogger("httpx").warning("retrying %s", f"{SITE}/?access_token={LI_AT}")
    captured = capsys.readouterr()
    err = captured.err
    assert "hidden below WARNING" not in err + captured.out
    assert "fetch failed for" in err and "kept" in err and "library crashed" in err and "retrying" in err
    assert MARK in err
    for token in TOKENS:
        assert token not in err + captured.out, f"{token} was printed: {err}"


# ------------------------------------------------------------------ a result that cannot be sent (R2)

@pytest.mark.parametrize("plan_run", [
    PlanRun(output={"x": EXACT.encode(), "y": f"{EXACT}"}, session=None, final_url=f"{SITE}/", stats={}),
    PlanRun(output={"y": "ok"}, session=None, final_url=f"{SITE}/", stats={"ai_calls": f"x{EXACT}"}),
], ids=["bytes-in-output", "non-numeric-ai-calls"])
def test_a_plan_result_that_cannot_be_encoded_fails_the_job_instead_of_crashing(server, capsys, plan_run):
    server.add_job(plan_job(base_url=SITE))
    loop.run_forever(client_for(server), LeakyBrowser(plan_run=plan_run), poll_s=0.01, once=True, heartbeat_s=0.05)
    job = server.jobs["job1"]
    assert job["status"] == "failed", job
    assert job["error"]["code"] == "plan_failed"
    assert job["error"]["message"] == loop.UNSENDABLE
    err = capsys.readouterr().err
    assert EXACT not in err and EXACT.encode() not in b"\n".join(server.raw)
    assert "error_code=plan_failed" in err


def test_a_render_result_that_cannot_be_encoded_fails_the_job_instead_of_crashing(server, capsys):
    server.add_job(render_job(url=f"{SITE}/x"))
    browser = LeakyBrowser(render_result=f"not a RenderResult {EXACT}")
    loop.run_forever(client_for(server), browser, poll_s=0.01, once=True, heartbeat_s=0.05)
    job = server.jobs["job1"]
    assert job["status"] == "failed", job
    assert job["error"]["code"] == "render_failed" and job["error"]["message"] == loop.UNSENDABLE
    assert EXACT not in capsys.readouterr().err


# ------------------------------------------------------------------ redact before cut (final audit)

@pytest.mark.parametrize("kind", ["render", "plan"])
def test_an_unexpected_exception_is_redacted_by_the_job_s_redactor_before_it_is_cut(server, capsys, kind):
    """The cookie value straddles the 300-character cut: cut first, its head would no longer be recognised."""
    pad = "x" * (300 - len("ValueError: ") - 6)
    boom = ValueError(pad + " " + EXACT + " and more")
    if kind == "render":
        server.add_job(render_job(url=LEAKY_URL))
        browser = LeakyBrowser(render_error=boom)
    else:
        server.add_job(plan_job(base_url=SITE))
        browser = LeakyBrowser(plan_error=boom)
    loop.run_once(client_for(server), browser)
    err = capsys.readouterr().err
    got = server.jobs["job1"]["error"]
    assert got["code"] == f"{kind}_failed"
    assert got["message"] == ("ValueError: " + pad + " " + MARK)[:300]
    everything = b"\n".join(server.raw)
    assert EXACT[:5].encode() not in everything and EXACT[:5] not in err


def test_an_unexpected_exception_without_secrets_keeps_its_text(server, capsys):
    server.add_job(plan_job(base_url=SITE))
    loop.run_once(client_for(server), LeakyBrowser(plan_error=ValueError("the tab crashed")))
    assert server.jobs["job1"]["error"]["message"] == "ValueError: the tab crashed"


def test_browser_clip_redacts_then_cuts():
    secret = "Zq9Wm4Tx8Lp2Rv6Ny3Bk"
    text = "y" * 180 + " password: " + secret
    assert browser_mod.clip(text, 200) == ("y" * 180 + " password: " + MARK)[:200]
    assert "Zq9" not in browser_mod.clip(text, 200)
    exact = "x" * 195 + secret                          # an exact cookie value, cut at 200 if it were cut first
    assert browser_mod.clip(exact, 200, [secret]) == "x" * 195 + MARK[:5]
    assert browser_mod.clip("line one\nline two", 200) == "line one?line two"        # printable after redaction
    assert browser_mod.clip("", 200) == ""


def test_browser_site_secrets_reads_the_cache_and_the_window():
    b = browser_mod.LocalBrowser.__new__(browser_mod.LocalBrowser)
    b._cookie_cache = {browser_mod._site_key(SITE)[1]: [EXACT]}

    class Ctx:
        def cookies(self, urls):
            return [{"name": "li_at", "value": LI_AT}]

    class DeadCtx:
        def cookies(self, urls):
            raise RuntimeError("Target closed")
    assert b._site_secrets(Ctx(), SITE) == [EXACT, LI_AT]
    assert b._site_secrets(DeadCtx(), SITE) == [EXACT]
    assert b._site_secrets(None, SITE) == [EXACT]


# ------------------------------------------------------------------ an unexpected error in the CLI

def test_an_unexpected_cli_error_is_one_redacted_line(home, monkeypatch, capsys):
    monkeypatch.delenv(agent_cli.DEBUG_ENV, raising=False)

    def boom(args):
        raise RuntimeError(f"it broke\n  at li_at={LI_AT}\n  password: {PASSWORD}")
    monkeypatch.setattr(agent_cli, "cmd_status", boom)             # the parser binds it when main builds it
    code = agent_cli.main(["status", "--home", str(home)])
    out, err = capsys.readouterr()
    assert code == 1
    assert err == (f"error: RuntimeError: it broke at li_at={MARK} password: {MARK} "
                   f"(set {agent_cli.DEBUG_ENV}=1 for the full traceback)\n")
    assert "Traceback" not in err and LI_AT not in err and PASSWORD not in err


def test_the_debug_env_var_lets_the_traceback_through(home, monkeypatch):
    monkeypatch.setenv(agent_cli.DEBUG_ENV, "1")

    def boom(args):
        raise RuntimeError("boom")
    monkeypatch.setattr(agent_cli, "cmd_status", boom)
    with pytest.raises(RuntimeError, match="boom"):
        agent_cli.main(["status", "--home", str(home)])
