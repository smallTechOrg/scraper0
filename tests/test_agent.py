"""The local runner agent, offline: store, pairing, status, the loop, the wire format and the SSRF guard, against
the in-memory protocol server in runner_fake.py. No browser, no network, no database."""
import json
import os
import stat
import subprocess
import sys
import threading
import time
import types
import urllib.request
from datetime import datetime, timezone

import httpx
import pytest
import runner_fake
from runner_fake import ACCOUNT, BASE_URL, CODE, TOKEN, FakeRunnerServer, render_job

from scraper0.agent import cli as agent_cli
from scraper0.agent import demo, loop, store, wire
from scraper0.agent.browser import LocalBrowser, RenderError, parse_allow_host
from scraper0.agent.client import AgentAuthError, AgentClient, AgentError, JobGone
from scraper0.core.render import CapturedRequest, RenderResult


# Windows has no mode bits: a folder in the person's profile is private by its access list
posix_only = pytest.mark.skipif(os.name != "posix", reason="file modes")
FILE_MODE, DIR_MODE = (0o600, 0o700) if os.name == "posix" else (0o666, 0o777)
# the venv's python.exe starts the real one as a child, which would count twice in the process tests
PYTHON = getattr(sys, "_base_executable", sys.executable)


def assert_running(pid: int) -> None:
    from scraper0.agent import browser as browser_mod        # not os.kill(pid, 0): on Windows that sends Ctrl-C
    assert pid in {row[0] for row in browser_mod._processes()}


def mode(path) -> int:
    return stat.S_IMODE(os.stat(path).st_mode)


@pytest.fixture
def server():
    return FakeRunnerServer()


@pytest.fixture
def home(tmp_path, monkeypatch):
    monkeypatch.delenv(store.HOME_ENV, raising=False)
    monkeypatch.delenv(agent_cli.SERVER_ENV, raising=False)
    return tmp_path / "agent-home"


@pytest.fixture
def cli(server, home, monkeypatch, capsys):
    """Run an agent command against the fake server → (exit code, stdout, stderr)."""
    monkeypatch.setattr(agent_cli, "HTTP_FACTORY", server.http)

    def run(*argv):
        code = agent_cli.main([*argv, "--home", str(home)])
        out = capsys.readouterr()
        return code, out.out, out.err
    return run


def client_for(server) -> AgentClient:
    return AgentClient(BASE_URL, TOKEN, http=server.http())


def sample_result(url="https://example.com/") -> RenderResult:
    calls = [
        CapturedRequest("GET", "https://example.com/api/items", {"accept": "application/json"}, None, 200,
                        "application/json", '[{"id": 1}]', ["cookie"], {"content-type": "application/json"}),
        CapturedRequest("POST", "https://api.other.net/track", {"content-type": "text/plain"}, "a=1", 204, "", None),
        CapturedRequest("GET", "https://example.com/api/missing", {}, None, 404, "application/json", '{"e": 1}'),
    ]
    return RenderResult(html="<html><body>Example Domain</body></html>", final_url=url,
                        json_responses=[("https://example.com/api/items", '[{"id": 1}]')], requests=calls)


class FakeBrowser:
    """Anything with render(url, timeout_s, block_resources) is a browser to the loop."""
    def __init__(self, result=None, error=None, delay=0.0, on_render=None):
        self.result, self.error, self.delay, self.on_render = result or sample_result(), error, delay, on_render
        self.renders = []

    def render(self, url, timeout_s=75, block_resources=True):
        self.renders.append((url, timeout_s, block_resources))
        if self.on_render:
            self.on_render()
        if self.delay:
            time.sleep(self.delay)
        if self.error:
            raise self.error
        return self.result


# ------------------------------------------------------------------ store

def test_store_writes_private_files_and_reads_them_back(home):
    assert store.load(home) is None                                   # not paired: no file, and nothing created
    cfg = {"server_url": BASE_URL, "runner_id": "r1", "token": TOKEN, "name": "m"}
    path = store.save(home, cfg)
    assert path == home / "config.json" and mode(path) == FILE_MODE and mode(home) == DIR_MODE
    assert store.load(home) == cfg
    assert mode(store.profile_dir(home)) == DIR_MODE and store.profile_dir(home) == home / "chrome-profile"
    store.save(home, dict(cfg, name="renamed"))                       # replaced through a temp file: none left behind
    assert store.load(home)["name"] == "renamed" and mode(path) == FILE_MODE
    assert sorted(p.name for p in home.iterdir()) == ["chrome-profile", "config.json"]
    assert store.delete(home) is True and store.delete(home) is False and store.load(home) is None
    assert (home / "chrome-profile").is_dir()                         # the profile is kept


@posix_only
def test_store_never_changes_a_directory_it_did_not_create(home):
    home.mkdir()
    for loose in (0o755, 0o750, 0o705, 0o777):
        os.chmod(home, loose)
        for use in (lambda: store.save(home, {"server_url": BASE_URL, "token": TOKEN}), lambda: store.ensure_home(home),
                    lambda: store.profile_dir(home), lambda: store.check_home(home)):
            with pytest.raises(store.InsecureHome) as e:
                use()
            assert f"chmod 700 {home}" in str(e.value) and f"mode {loose:03o}" in str(e.value)
        assert mode(home) == loose and list(home.iterdir()) == []      # untouched: no chmod, nothing written
    os.chmod(home, 0o700)                                              # already private: used as it is
    assert store.save(home, {"server_url": BASE_URL, "token": TOKEN}) == home / "config.json" and mode(home) == 0o700
    (home / "chrome-profile").mkdir(mode=0o755)                        # the same rule for the profile inside it
    os.chmod(home / "chrome-profile", 0o755)
    with pytest.raises(store.InsecureHome):
        store.profile_dir(home)
    assert mode(home / "chrome-profile") == 0o755
    file_home = home / "config.json"                                   # a file is not a home
    with pytest.raises(store.InsecureHome, match="not a directory"):
        store.ensure_home(file_home)
    store.check_home(home / "not-there")                               # nothing to refuse, and nothing created
    assert not (home / "not-there").exists()


@posix_only
def test_a_created_home_is_private_whatever_the_umask(tmp_path):
    old = os.umask(0o002)
    try:
        made = store.profile_dir(tmp_path / "deep" / "agent-home")
    finally:
        os.umask(old)
    assert mode(made) == 0o700 and mode(made.parent) == 0o700


@posix_only
def test_pair_and_run_refuse_a_loose_existing_home_before_anything_is_sent(cli, server, home):
    home.mkdir()
    os.chmod(home, 0o755)
    code, out, err = cli("pair", CODE, "--server", BASE_URL)
    assert code == 1 and "open to group or others" in err and f"chmod 700 {home}" in err
    assert server.calls == [] and server.code == CODE                  # the pairing code was not spent
    assert mode(home) == 0o755 and list(home.iterdir()) == []

    os.chmod(home, 0o700)
    assert cli("pair", CODE, "--server", BASE_URL)[0] == 0
    os.chmod(home, 0o755)                                              # loosened later: run will not put a profile there
    code, _, err = cli("run", "--headless")
    assert code == 1 and "open to group or others" in err
    assert mode(home) == 0o755 and not (home / "chrome-profile").exists()


@posix_only
def test_store_refuses_a_readable_token(home):
    path = store.save(home, {"server_url": BASE_URL, "token": TOKEN})
    assert mode(home) == 0o700
    for loose in (0o640, 0o604, 0o644):
        os.chmod(path, loose)
        with pytest.raises(store.InsecureConfig) as e:
            store.load(home)
        assert f"chmod 600 {path}" in str(e.value) and TOKEN not in str(e.value)
    os.chmod(path, 0o600)
    assert store.load(home)["token"] == TOKEN


def test_store_rejects_a_file_that_is_not_a_pairing(home):
    path = store.save(home, {"server_url": BASE_URL})                 # no token
    with pytest.raises(ValueError, match="not a pairing"):
        store.load(home)
    path.write_text("{broken")
    with pytest.raises(ValueError, match="cannot be read"):
        store.load(home)


def test_home_comes_from_the_flag_then_the_environment(tmp_path, monkeypatch):
    monkeypatch.setenv(store.HOME_ENV, str(tmp_path / "from-env"))
    assert store.home_dir() == tmp_path / "from-env"
    assert store.home_dir(tmp_path / "flag") == tmp_path / "flag"
    monkeypatch.delenv(store.HOME_ENV)
    assert str(store.home_dir()).endswith(os.path.join(".scraper0", "agent"))


# ------------------------------------------------------------------ pair

def test_pair_writes_the_config_and_prints_who_it_is_paired_as(cli, server, home):
    code, out, err = cli("pair", "k7m2q-9xptd", "--server", BASE_URL + "/", "--name", "Asha's MacBook")
    assert code == 0, err
    cfg = json.loads((home / "config.json").read_text())
    assert mode(home / "config.json") == FILE_MODE and mode(home) == DIR_MODE
    assert cfg["server_url"] == BASE_URL and cfg["token"] == TOKEN and cfg["runner_id"] == "r1"
    assert cfg["name"] == "Asha's MacBook" and cfg["tenant"] == runner_fake.TENANT and cfg["account"] == ACCOUNT
    assert datetime.fromisoformat(cfg["paired_at"]).tzinfo is not None
    assert set(cfg) == {"server_url", "runner_id", "token", "name", "tenant", "account", "paired_at"}
    assert "smallTech" in out and ACCOUNT["email"] in out
    assert TOKEN not in out and TOKEN not in err                      # the token goes to the file only
    sent = server.paired_body
    assert sent["code"] == "k7m2q-9xptd" and sent["name"] == "Asha's MacBook" and sent["protocol"] == 1
    assert sent["agent_version"] and sent["platform"] and len(sent["platform"]) <= 64
    assert server.calls[0]["auth"] is None                            # pair carries no token


def test_pair_refuses_a_second_pairing_and_a_wrong_code(cli, server, home):
    code, _, err = cli("pair", "WRONG-CODE1", "--server", BASE_URL)
    assert code == 1 and "pairing_code_invalid" in err and not (home / "config.json").exists()
    assert cli("pair", CODE, "--server", BASE_URL)[0] == 0
    before = (home / "config.json").read_text()
    server.code = "AAAAA-BBBBB"
    code, _, err = cli("pair", "AAAAA-BBBBB", "--server", BASE_URL)
    assert code == 1 and "already paired" in err and "unpair" in err
    assert (home / "config.json").read_text() == before and server.code == "AAAAA-BBBBB"     # nothing was sent


@pytest.mark.parametrize("url, ok", [
    ("http://scraper0.example.com", False), ("http://10.0.0.5:5001", False), ("ftp://localhost", False),
    ("http://localhost.evil.com", False), ("scraper0.smalltech.in", False),
    ("http://localhost:3000", True), ("http://127.0.0.1:5001/", True), ("https://scraper0.smalltech.in", True)])
def test_pair_refuses_plain_http_to_another_host(cli, server, home, url, ok):
    code, _, err = cli("pair", CODE, "--server", url)
    if ok:
        assert code == 0 and json.loads((home / "config.json").read_text())["server_url"] == url.rstrip("/")
    else:
        assert code == 1 and ("--server" in err or "plain http" in err)
        assert server.calls == [] and not (home / "config.json").exists()      # the code never left the machine


def test_pair_server_defaults_to_the_environment_then_production(cli, home, monkeypatch):
    monkeypatch.setenv(agent_cli.SERVER_ENV, "http://localhost:3000")
    assert cli("pair", CODE)[0] == 0
    assert json.loads((home / "config.json").read_text())["server_url"] == "http://localhost:3000"
    assert agent_cli.DEFAULT_SERVER == "https://scraper0.smalltech.in"


def test_pair_reports_an_unreachable_server(cli, server, home):
    server.network_down = 1
    code, _, err = cli("pair", CODE, "--server", BASE_URL)
    assert code == 1 and "could not reach" in err and not (home / "config.json").exists()


# ------------------------------------------------------------------ status / unpair

def test_status_exit_codes(cli, server, home):
    code, _, err = cli("status")
    assert code == 1 and "not paired" in err and server.calls == []

    assert cli("pair", CODE, "--server", BASE_URL)[0] == 0
    code, out, err = cli("status")
    assert code == 0 and "online" in out and ACCOUNT["email"] in out and BASE_URL in out and "smallTech" in out
    assert TOKEN not in out + err
    assert server.calls[-1]["auth"] == f"Bearer {TOKEN}" and server.calls[-1]["path"] == "/v1/runner/me"

    server.network_down = 1
    code, _, err = cli("status")
    assert code == 2 and "could not reach" in err

    server.revoked = True
    code, _, err = cli("status")
    assert code == 2 and "this runner was revoked" in err

    server.revoked, server.token = False, "s0r_another"
    code, _, err = cli("status")
    assert code == 2 and "invalid_runner_token" in err and TOKEN not in err

    if os.name == "posix":
        os.chmod(home / "config.json", 0o644)
        code, _, err = cli("status")
        assert code == 1 and "chmod 600" in err


def test_unpair_revokes_on_the_server_and_keeps_the_profile(cli, server, home):
    assert cli("pair", CODE, "--server", BASE_URL)[0] == 0
    store.profile_dir(home)
    code, out, _ = cli("unpair")
    assert code == 0 and server.revoked and "DELETE /v1/runner/me" in server.paths()
    assert not (home / "config.json").exists() and (home / "chrome-profile").is_dir()
    assert cli("unpair")[0] == 0                                       # nothing to do is not an error

    server.revoked, server.code = False, CODE                          # the server is down: still unpaired here
    assert cli("pair", CODE, "--server", BASE_URL)[0] == 0
    server.network_down = 1
    code, _, err = cli("unpair")
    assert code == 0 and "could not tell the server" in err and not (home / "config.json").exists()


# ------------------------------------------------------------------ run (the command)

def test_run_exit_codes_without_a_browser(cli, server, home, monkeypatch):
    assert cli("run", "--headless")[0] == 1                            # not paired
    assert cli("pair", CODE, "--server", BASE_URL)[0] == 0
    code, _, err = cli("run", "--allow-host", "127.0.0.1")
    assert code == 1 and "HOST:PORT" in err

    import scraper0.agent.browser as browser_mod

    class NoBrowser:
        channel = None

        def __init__(self, *a, **k):
            pass

        def start(self):
            raise RenderError("browser_unavailable", "Chrome is not installed")

        def close(self):
            pass
    monkeypatch.setattr(browser_mod, "LocalBrowser", NoBrowser)
    code, _, err = cli("run")
    assert code == 3 and "Chrome is not installed" in err

    server.revoked = True                                              # rejected before any browser is started
    code, _, err = cli("run")
    assert code == 2 and "this runner was revoked" in err


def test_run_once_runs_one_job_and_prints_one_line_per_event(cli, server, home, monkeypatch):
    import scraper0.agent.browser as browser_mod
    made = {}

    class OneBrowser(FakeBrowser):
        channel = "chromium"

        def __init__(self, profile, browser="auto", headless=False, allow_hosts=(), allow=None):
            super().__init__()
            made.update(profile=profile, browser=browser, headless=headless, allow_hosts=allow_hosts, closed=False)

        def start(self):
            made["started"] = True

        def close(self):
            made["closed"] = True
    monkeypatch.setattr(browser_mod, "LocalBrowser", OneBrowser)
    assert cli("pair", CODE, "--server", BASE_URL)[0] == 0
    server.add_job()
    code, out, err = cli("run", "--once", "--headless", "--browser", "chromium", "--allow-host", "127.0.0.1:8765")
    assert code == 0, err
    assert made == {"profile": home / "chrome-profile", "browser": "chromium", "headless": True,
                    "allow_hosts": ("127.0.0.1:8765",), "started": True, "closed": True}
    assert server.jobs["job1"]["status"] == "succeeded"
    lines = err.splitlines()
    assert any(line.startswith("WARNING: --allow-host 127.0.0.1:8765") for line in lines)
    events = [line.split()[0] for line in lines if line.startswith("agent_")]
    assert events == ["agent_started", "agent_claimed", "agent_job_done"]
    done = lines[-1]
    assert "url=https://example.com/" in done and "html_chars=" in done and "calls=3" in done and "ms=" in done
    assert TOKEN not in out + err and "Example Domain" not in out + err          # no token, no page content


def test_run_stops_with_exit_2_when_the_token_is_revoked_mid_run(cli, server, home, monkeypatch):
    import scraper0.agent.browser as browser_mod

    class B(FakeBrowser):
        channel = "chrome"

        def __init__(self, *a, **k):
            super().__init__()

        def start(self):
            server.status_next.append(("/claim", 401, "runner_revoked"))

        def close(self):
            pass
    monkeypatch.setattr(browser_mod, "LocalBrowser", B)
    assert cli("pair", CODE, "--server", BASE_URL)[0] == 0
    code, _, err = cli("run")
    assert code == 2 and "this runner was revoked" in err


# ------------------------------------------------------------------ the loop

def test_loop_claims_renders_and_completes(server):
    server.paired().add_job(render_job(options={"timeout_s": 40, "block_resources": False}))
    browser, client = FakeBrowser(), client_for(server)
    assert loop.run_once(client, browser) == "job1"
    assert browser.renders == [("https://example.com/", 40.0, False)]
    job = server.jobs["job1"]
    assert job["status"] == "succeeded" and job["result"] == wire.to_wire(browser.result)
    assert job["result"]["html"] == "<html><body>Example Domain</body></html>"
    assert job["progress"][0] == {"message": "rendering https://example.com/"}
    [done] = server.bodies("/complete")
    assert isinstance(done["duration_ms"], int) and done["duration_ms"] >= 0
    claim = server.bodies("/claim")[0]
    assert claim["protocol"] == 1 and claim["wait_s"] == 0 and claim["agent_version"]
    assert {c["auth"] for c in server.calls} == {f"Bearer {TOKEN}"}
    assert loop.run_once(client, browser) is None and len(browser.renders) == 1      # nothing left to claim


def test_loop_uses_the_job_deadline_when_it_is_shorter(server):
    server.paired().add_job(render_job(deadline_s=30))
    browser = FakeBrowser()
    loop.run_once(client_for(server), browser)
    assert browser.renders == [("https://example.com/", 30.0, True)]


@pytest.mark.parametrize("code", ["url_blocked", "render_failed", "job_timeout", "browser_unavailable"])
def test_loop_reports_a_render_error_with_its_code(server, code):
    server.paired().add_job()
    browser = FakeBrowser(error=RenderError(code, "what went wrong", {"url": "https://example.com/"}))
    assert loop.run_once(client_for(server), browser) == "job1"
    job = server.jobs["job1"]
    assert job["status"] == "failed" and job["result"] is None
    assert job["error"]["code"] == code and job["error"]["message"] == "what went wrong"
    assert job["error"]["evidence"] == {"url": "https://example.com/"}
    assert server.bodies("/complete") == []


def test_loop_reports_an_unexpected_browser_error_as_render_failed(server):
    server.paired().add_job()
    assert loop.run_once(client_for(server), FakeBrowser(error=RuntimeError("tab crashed"))) == "job1"
    error = server.jobs["job1"]["error"]
    assert error["code"] == "render_failed" and "tab crashed" in error["message"]


def test_loop_fails_an_oversized_page_as_result_too_large(server):
    server.paired().add_job()
    big = RenderResult(html="x" * (wire.MAX_HTML_BYTES + 1), final_url="https://example.com/")
    loop.run_once(client_for(server), FakeBrowser(result=big))
    assert server.jobs["job1"]["error"]["code"] == "result_too_large" and server.bodies("/complete") == []


def test_loop_reports_result_too_large_when_the_server_answers_413(server):
    server.paired().add_job()
    server.status_next.append(("/complete", 413, "payload_too_large"))
    loop.run_once(client_for(server), FakeBrowser())
    assert server.jobs["job1"]["status"] == "failed" and server.jobs["job1"]["error"]["code"] == "result_too_large"


def test_loop_fails_an_unknown_job_type_without_rendering(server):
    server.paired().add_job(render_job(type="write"))                 # Phase 3's, unknown to this agent
    browser = FakeBrowser()
    assert loop.run_once(client_for(server), browser) == "job1"
    assert browser.renders == [] and server.jobs["job1"]["error"]["code"] == "unsupported_job"

    server.add_job(render_job("job2", input={}))                      # a render job with no URL
    loop.run_once(client_for(server), browser)
    assert browser.renders == [] and server.jobs["job2"]["error"]["code"] == "render_failed"


def test_loop_drops_a_job_that_is_gone(server):
    server.paired().add_job()
    server.status_next.append(("/progress", 409, "job_not_running"))   # ended before the render started
    browser = FakeBrowser()
    assert loop.run_once(client_for(server), browser) == "job1"
    assert browser.renders == [] and server.bodies("/complete") == [] and server.bodies("/fail") == []

    server.jobs["job1"]["status"] = "failed"                           # e.g. runner_lost decided by the server
    server.add_job(render_job("job2"))
    server.status_next.append(("/complete", 404, "not_found"))        # taken away while it rendered
    assert loop.run_once(client_for(server), browser) == "job2"
    assert len(browser.renders) == 1 and server.bodies("/fail") == []  # the result is dropped, not re-reported
    with pytest.raises(JobGone):
        client_for(server).progress("job1")


def test_loop_stops_on_a_rejected_token(server):
    server.paired().add_job()
    server.revoked = True
    with pytest.raises(AgentAuthError) as e:
        loop.run_once(client_for(server), FakeBrowser())
    assert e.value.code == "runner_revoked" and e.value.status == 401
    with pytest.raises(AgentAuthError):                                # run_forever does not swallow it either
        loop.run_forever(client_for(server), FakeBrowser(), stop=threading.Event())

    server.revoked, server.min_protocol = False, 2                     # 426: the agent is too old
    with pytest.raises(AgentAuthError) as e:
        loop.run_once(client_for(server), FakeBrowser())
    assert e.value.code == "agent_upgrade_required" and TOKEN not in str(e.value)


def test_loop_stops_when_the_token_is_rejected_during_a_job(server):
    server.paired().add_job()
    browser = FakeBrowser(delay=0.3, on_render=lambda: setattr(server, "revoked", True))
    with pytest.raises(AgentAuthError):
        loop.run_once(client_for(server), browser, heartbeat_s=0.05)
    assert server.bodies("/complete") == []


class Waits(threading.Event):
    """A stop event that records how long the loop asked to sleep, never sleeps, and stops after `limit` waits."""
    def __init__(self, limit):
        super().__init__()
        self.waits, self.limit = [], limit

    def wait(self, timeout=None):
        self.waits.append(timeout)
        if len(self.waits) >= self.limit:
            self.set()
        return self.is_set()


def test_run_forever_retries_network_errors_with_backoff_then_runs_the_job(server):
    server.paired().add_job()
    server.network_down = 3
    browser, stop = FakeBrowser(), Waits(4)
    loop.run_forever(client_for(server), browser, poll_s=3.0, stop=stop)
    assert stop.waits[:3] == [1.0, 2.0, 4.0]                           # backoff, then the job, then a normal poll
    assert server.jobs["job1"]["status"] == "succeeded" and len(browser.renders) == 1
    assert 0 < stop.waits[3] <= 3.0

    stop = Waits(8)                                                    # a server error is retried too, capped at 30 s
    server.network_down = 99
    loop.run_forever(client_for(server), browser, stop=stop)
    assert stop.waits == [1.0, 2.0, 4.0, 8.0, 16.0, 30.0, 30.0, 30.0]

    server.network_down = 0
    server.status_next.append(("/claim", 503, "unavailable"))
    stop = Waits(2)
    loop.run_forever(client_for(server), browser, stop=stop)
    assert stop.waits[0] == 1.0 and len(server.bodies("/claim")) >= 2


def test_run_forever_once_returns_after_one_job_and_long_poll_asks_to_wait(server):
    server.paired().add_job()
    server.add_job(render_job("job2"))
    browser = FakeBrowser()
    loop.run_forever(client_for(server), browser, once=True, long_poll=True, stop=Waits(50))
    assert len(browser.renders) == 1 and server.jobs["job2"]["status"] == "queued"
    assert server.bodies("/claim")[0]["wait_s"] == 25

    stop = Waits(1)                                                    # without `once`: job after job, then it polls
    loop.run_forever(client_for(server), browser, stop=stop)
    assert server.jobs["job2"]["status"] == "succeeded" and len(stop.waits) == 1


def test_a_lost_connection_while_reporting_is_retried(server, monkeypatch):
    monkeypatch.setattr(loop, "REPORT_RETRY_S", 0)
    server.paired().add_job()
    browser = FakeBrowser(on_render=lambda: setattr(server, "network_down", 2))
    loop.run_once(client_for(server), browser)
    assert server.jobs["job1"]["status"] == "succeeded" and len(server.bodies("/complete")) == 3


def test_cancel_before_the_render_reports_cancelled(server):
    server.paired().add_job()
    server.jobs["job1"]["cancel"] = True
    browser = FakeBrowser()
    assert loop.run_once(client_for(server), browser) == "job1"
    assert browser.renders == [] and server.jobs["job1"]["status"] == "cancelled"
    assert server.jobs["job1"]["error"]["code"] == "cancelled"


def test_cancel_during_the_render_reports_cancelled_and_sends_no_result(server):
    server.paired().add_job()
    browser = FakeBrowser(delay=0.4, on_render=lambda: server.jobs["job1"].update(cancel=True))
    loop.run_once(client_for(server), browser, heartbeat_s=0.05)
    assert server.jobs["job1"]["status"] == "cancelled" and server.bodies("/complete") == []
    assert server.jobs["job1"]["result"] is None


def test_heartbeats_are_sent_during_a_slow_render(server):
    server.paired().add_job()
    seen = {}
    browser = FakeBrowser(delay=0.5, on_render=lambda: seen.update(thread=threading.current_thread().name))
    loop.run_once(client_for(server), browser, heartbeat_s=0.05)
    beats = server.jobs["job1"]["progress"]
    assert beats[0] == {"message": "rendering https://example.com/"}
    assert len(beats) >= 4 and all(b == {} for b in beats[1:])        # heartbeats carry no message
    assert server.jobs["job1"]["status"] == "succeeded"
    assert seen["thread"] == threading.current_thread().name          # the render runs on the caller's thread
    assert not [t for t in threading.enumerate() if t.name == "agent-heartbeat"]     # and the thread is gone


def test_a_heartbeat_survives_a_network_error(server):
    server.paired().add_job()
    browser = FakeBrowser(delay=0.4, on_render=lambda: setattr(server, "network_down", 2))
    loop.run_once(client_for(server), browser, heartbeat_s=0.05)
    assert server.jobs["job1"]["status"] == "succeeded"


# ------------------------------------------------------------------ client

def test_client_errors_and_limits(server):
    server.paired().add_job()
    client = client_for(server)
    assert TOKEN not in repr(client)
    assert client.me()["account"] == ACCOUNT
    job = client.claim(wait_s=99)
    assert job["id"] == "job1" and server.bodies("/claim")[0]["wait_s"] == 25       # the protocol's maximum
    assert client.progress("job1", "working", {"pages": 1}) is False
    assert server.jobs["job1"]["progress"] == [{"message": "working", "data": {"pages": 1}}]
    client.fail("job1", "render_failed" + "x" * 100, "m" * 900, step="goto", evidence={"url": "u"}, duration_ms=12)
    error = server.jobs["job1"]["error"]
    assert len(error["code"]) == 64 and len(error["message"]) == 500 and error["step"] == "goto"
    assert server.bodies("/fail")[0]["duration_ms"] == 12
    with pytest.raises(JobGone) as e:
        client.complete("job1", {}, 1)
    assert e.value.status == 409 and e.value.code == "job_not_running"
    with pytest.raises(JobGone):
        client.fail("nope", "x", "y")
    server.status_next.append(("/me", 403, "tenant_suspended"))
    with pytest.raises(AgentError) as e:
        client.me()
    assert e.value.status == 403 and e.value.code == "tenant_suspended" and not isinstance(e.value, AgentAuthError)
    with pytest.raises(AgentAuthError):
        AgentClient(BASE_URL, "s0r_wrong", http=server.http()).claim()


def test_client_without_an_http_client_calls_the_server_url():
    seen = []

    def handler(request):
        seen.append(str(request.url))
        return httpx.Response(200, json={"data": {"job": None}})
    client = AgentClient("http://127.0.0.1:5001/", TOKEN)
    client._http = httpx.Client(transport=httpx.MockTransport(handler))
    assert client.claim() is None and seen == ["http://127.0.0.1:5001/v1/runner/claim"]


# ------------------------------------------------------------------ wire

def test_wire_round_trip_equals_the_render_result():
    result = sample_result()
    sent = wire.to_wire(result)
    assert set(sent) == {"html", "final_url", "requests", "opened", "dropped_responses"}
    assert set(sent["requests"][0]) == {"method", "url", "headers", "body", "status", "content_type", "response",
                                        "secret_headers", "response_headers"}
    assert sent["opened"] == [] and sent["dropped_responses"] == 0
    back = wire.from_wire(json.loads(json.dumps(sent)))
    assert back == result                                             # json_responses rebuilt from the calls
    assert back.json_responses == [("https://example.com/api/items", '[{"id": 1}]')]


def test_from_wire_rebuilds_json_responses_with_the_render_rule():
    def call(method="GET", url="https://www.example.com/api/a", status=200, ctype="application/json", body="{}"):
        return CapturedRequest(method, url, {}, None, status, ctype, body)
    calls = [call(), call(method="POST"), call(status=404), call(ctype="text/html"), call(url="https://other.net/a"),
             call(url="https://api.example.com/b"), call(body=None)]
    back = wire.from_wire(wire.to_wire(RenderResult(html="", final_url="https://example.com/x", requests=calls)))
    assert back.json_responses == [("https://www.example.com/api/a", "{}"), ("https://api.example.com/b", "{}")]
    many = [call(url=f"https://example.com/api/{i}") for i in range(70)]
    back = wire.from_wire(wire.to_wire(RenderResult(html="", final_url="https://example.com/", requests=many)))
    assert len(back.requests) == 60 and len(back.json_responses) == 40           # at most 60 calls, 40 JSON bodies
    assert wire.from_wire({}) == RenderResult(html="", final_url="")


def test_wire_never_carries_cookies_credentials_or_raw_secret_values():
    secret = "sekret-value-123"
    dirty = CapturedRequest(
        "GET", "https://example.com/api/me",
        {"Cookie": f"li_at={secret}", "Authorization": f"Bearer {secret}", "X-CSRF-Token": secret,
         "accept": "application/json", "User-Agent": "Chrome"},
        None, 200, "application/json", '{"ok": true}', ["x-api-key"],
        {"Set-Cookie": f"li_at={secret}; HttpOnly", "set-cookie2": secret, "X-Auth-Token": secret,
         "content-type": "application/json", "x-request-id": "abc"},
        {"authorization": f"Bearer {secret}"})
    sent = wire.to_wire(RenderResult(html="<p>hi</p>", final_url="https://example.com/", requests=[dirty]))
    text = json.dumps(sent)
    assert secret not in text and "raw_secret_values" not in text and "set-cookie" not in text.lower()
    call = sent["requests"][0]
    assert call["headers"] == {"accept": "application/json"}
    assert call["response_headers"] == {"content-type": "application/json", "x-request-id": "abc"}
    assert sorted(call["secret_headers"]) == ["authorization", "cookie", "x-api-key", "x-csrf-token"]   # names only
    assert wire.from_wire(sent).requests[0].raw_secret_values == {}


def test_wire_size_caps(monkeypatch):
    with pytest.raises(RenderError) as e:
        wire.to_wire(RenderResult(html="é" * (wire.MAX_HTML_BYTES // 2 + 1), final_url="https://example.com/"))
    assert e.value.code == "result_too_large"                         # bytes, not characters
    at_limit = wire.to_wire(RenderResult(html="x" * wire.MAX_HTML_BYTES, final_url="https://example.com/"))
    assert len(at_limit["html"]) == wire.MAX_HTML_BYTES

    def call(i, size):
        return CapturedRequest("GET", f"https://example.com/api/{i}", {}, None, 200, "application/json", "y" * size)
    big = wire.to_wire(RenderResult(html="", final_url="https://example.com/", requests=[
        call(0, wire.MAX_BODY_BYTES + 1), call(1, wire.MAX_BODY_BYTES),
        CapturedRequest("POST", "https://example.com/up", {}, "z" * (wire.MAX_BODY_BYTES + 1), 200, "text/plain", "ok")]))
    assert [c["response"] is None for c in big["requests"]] == [True, False, False]
    assert big["requests"][2]["body"] is None and big["dropped_responses"] == 1      # a body over 500 KB is sent as null

    monkeypatch.setattr(wire, "MAX_RESULT_BYTES", 1_500)              # the whole result: largest bodies go first
    fit = wire.to_wire(RenderResult(html="<p>small</p>", final_url="https://example.com/",
                                    requests=[call(0, 300), call(1, 900), call(2, 600)]))
    assert [c["response"] is None for c in fit["requests"]] == [False, True, True]
    assert fit["dropped_responses"] == 2 and wire.encoded_size(fit) <= 1_500
    with pytest.raises(RenderError) as e:                             # nothing left to drop
        wire.to_wire(RenderResult(html="h" * 2_000, final_url="https://example.com/", requests=[call(0, 10)]))
    assert e.value.code == "result_too_large"


# ------------------------------------------------------------------ the SSRF guard

def test_guard_blocks_local_addresses_unless_allow_host_names_them(tmp_path):
    browser = LocalBrowser(tmp_path / "profile")                       # the real guard: core.fetch.is_public_url
    try:
        for url in ("http://127.0.0.1:8765/", "http://localhost:8765/", "http://10.0.0.1/", "http://169.254.169.254/",
                    "file:///etc/passwd", "chrome://settings", "javascript:alert(1)", "http://[::1]:8765/"):
            with pytest.raises(RenderError) as e:
                browser.render(url)
            assert e.value.code == "url_blocked" and e.value.evidence == {"url": url}
        assert browser._ctx is None and not (tmp_path / "profile").exists()      # no browser was started for them
    finally:
        browser.close()

    allowed = LocalBrowser(tmp_path / "profile", allow_hosts=("127.0.0.1:8765",))
    assert allowed.allowed("http://127.0.0.1:8765/page") and allowed.allowed("http://127.0.0.1:8765/data.json")
    assert not allowed.allowed("http://127.0.0.1:8766/")               # exact host:port only
    assert not allowed.allowed("http://127.0.0.1/") and not allowed.allowed("http://localhost:8765/")
    assert not allowed.allowed("https://127.0.0.1/") and not allowed.allowed("file:///127.0.0.1:8765")
    assert not allowed.allowed("http://127.0.0.1:8765@10.0.0.1/")      # userinfo is not the host


def test_guard_uses_the_injected_predicate_and_a_job_cannot_widen_it(server, tmp_path):
    seen = []
    browser = LocalBrowser(tmp_path / "p", allow=lambda url: seen.append(url) or False)
    with pytest.raises(RenderError):
        browser.render("https://example.com/")
    assert seen == ["https://example.com/"]
    browser.close()

    server.paired().add_job(render_job(url="http://127.0.0.1:8765/", options={
        "timeout_s": 75, "block_resources": True, "allow_hosts": ["127.0.0.1:8765"], "allow_host": "127.0.0.1:8765"}))
    strict = LocalBrowser(tmp_path / "p")
    try:
        loop.run_once(client_for(server), strict)
    finally:
        strict.close()
    assert server.jobs["job1"]["status"] == "failed" and server.jobs["job1"]["error"]["code"] == "url_blocked"
    assert server.jobs["job1"]["error"]["step"] == "goto"


def test_allow_host_takes_exactly_host_and_port():
    assert parse_allow_host("127.0.0.1:8765") == "127.0.0.1:8765" and parse_allow_host("LocalHost:3000") == "localhost:3000"
    for bad in ("127.0.0.1", "http://127.0.0.1:8765", ":8765", "host:", "host:0", "host:99999", "host:80/path", ""):
        with pytest.raises(ValueError):
            parse_allow_host(bad)
    with pytest.raises(ValueError):
        LocalBrowser("/nonexistent", browser="firefox")


# ------------------------------------------------------------------ demo page

def test_demo_page_serves_the_page_and_its_data():
    srv = demo.DemoServer(0).start()
    try:
        page = urllib.request.urlopen(srv.url + "/", timeout=5).read().decode()
        assert "scraper0 local runner demo" in page and 'fetch("/data.json")' in page
        data = urllib.request.urlopen(srv.url + "/data.json", timeout=5)
        assert data.headers["Content-Type"] == "application/json" and data.read().decode() == '{"hello": "runner"}'
        with pytest.raises(urllib.error.HTTPError):
            urllib.request.urlopen(srv.url + "/etc/passwd", timeout=5)
        assert srv.server_address[0] == "127.0.0.1"
    finally:
        srv.stop()


# ------------------------------------------------------------------ the entry point

FORBIDDEN = ("scraper0.db", "scraper0.bootstrap", "scraper0.core.llm", "scraper0.services", "scraper0.config",
             "scraper0.api", "scraper0.jobs", "scraper0.core.llm_extract", "scraper0.core.crawler",
             "scraper0.core.captcha", "sqlalchemy", "alembic", "openai", "anthropic", "litellm", "curl_cffi", "bs4")

PROBE = """
import sys
from scraper0.cli import main
codes = []
for argv in (["agent", "status"], ["agent", "run", "--headless"], ["agent", "unpair"]):
    try:
        main(argv)
    except SystemExit as e:
        codes.append(e.code)
import scraper0.agent.browser, scraper0.agent.cli, scraper0.agent.client, scraper0.agent.demo
import scraper0.agent.loop, scraper0.agent.plans, scraper0.agent.store, scraper0.agent.wire
import scraper0.agent.evidence
bad = sorted(m for m in sys.modules if m in FORBIDDEN or m.startswith(tuple(f + "." for f in FORBIDDEN)))
print("CODES", codes)
print("LOADED", bad)
print("FEED", "scraper0.core.collectors.feed_posts" in sys.modules)
"""


def agent_process(tmp_path, code=None, args=None):
    env = {k: v for k, v in os.environ.items() if not k.startswith("SCRAPER0_")}        # no server settings at all
    env[store.HOME_ENV] = str(tmp_path / "home")
    cmd = [sys.executable, "-c", code] if code else [sys.executable, "-m", "scraper0.cli", *args]
    (tmp_path / "cwd").mkdir(exist_ok=True)
    return subprocess.run(cmd, env=env, capture_output=True, text=True, timeout=120, cwd=str(tmp_path / "cwd"))


def test_agent_commands_never_load_the_database_the_server_or_an_ai_client(tmp_path):
    done = agent_process(tmp_path, code=PROBE.replace("FORBIDDEN", repr(FORBIDDEN)))
    assert done.returncode == 0, done.stderr
    assert "CODES [1, 1, 0]" in done.stdout                            # not paired ×2; unpair of nothing is fine
    assert "LOADED []" in done.stdout, done.stdout
    assert "FEED False" in done.stdout, done.stdout                   # loaded on a collect step only (P3.14)
    assert list((tmp_path / "cwd").iterdir()) == []                   # and no database (or any file) appeared


def test_agent_sources_import_no_ai_client_and_no_server_module():
    import ast
    import pathlib

    import scraper0.agent
    files = sorted(pathlib.Path(scraper0.agent.__file__).parent.glob("*.py"))
    assert {f.name for f in files} == {"__init__.py", "app.py", "browser.py", "cli.py", "client.py", "demo.py", "evidence.py",
                                       "loop.py", "plans.py", "store.py", "wire.py"}
    for path in files:
        for node in ast.walk(ast.parse(path.read_text())):
            names = []
            if isinstance(node, ast.Import):
                names = [a.name for a in node.names]
            elif isinstance(node, ast.ImportFrom):
                names = [node.module or ""] + [f"{node.module}.{a.name}" for a in node.names]
            for name in names:
                assert not name.startswith(FORBIDDEN), f"{path.name} imports {name}"


def test_the_scraper0_entry_point_routes_agent_before_any_server_setup(tmp_path):
    done = agent_process(tmp_path, args=["agent", "status"])
    assert done.returncode == 1 and "not paired" in done.stderr and done.stdout == ""
    listed = agent_process(tmp_path, args=["agent", "--help"])
    assert listed.returncode == 0
    for word in ("pair", "run", "status", "unpair", "demo-page", "--home"):
        assert word in listed.stdout
    flags = agent_process(tmp_path, args=["agent", "run", "--help"]).stdout
    for flag in ("--browser", "--headless", "--allow-host", "--long-poll", "--once", "--home"):
        assert flag in flags
    before = agent_process(tmp_path, args=["agent", "--home", str(tmp_path / "other"), "status"])
    assert before.returncode == 1                                      # --home is accepted before the command too


# ------------------------------------------------------------------ create-runner-pairing (server command)

def test_create_runner_pairing_prints_a_code_and_adds_the_person_as_a_member_once(monkeypatch, capsys):
    """The command's own logic, with slice A's `create_pairing` replaced by a recorder of its documented signature."""
    from sqlalchemy import select

    import scraper0.bootstrap
    import scraper0.services
    from scraper0 import cli
    from scraper0.db.models import Membership, Tenant, User
    from scraper0.db.session import session_scope
    from scraper0.services.auth import add_member
    from scraper0.services.sites import SiteError

    seen = []

    def create_pairing(s, tenant_id, user_id, name=None):
        seen.append((tenant_id, user_id, name))
        if name == "taken":
            raise SiteError(409, "runner_exists", "this person already has a paired runner here")
        return object(), "K7M2Q-9XPTD", datetime(2026, 12, 22, 10, 10, tzinfo=timezone.utc)
    fake = types.SimpleNamespace(create_pairing=create_pairing)
    monkeypatch.setitem(sys.modules, "scraper0.services.runners", fake)
    monkeypatch.setattr(scraper0.services, "runners", fake, raising=False)
    monkeypatch.setattr(scraper0.bootstrap, "migrate", lambda: None)   # conftest already built the schema

    with session_scope() as s:
        tenant = Tenant(slug="smalltech", name="smallTech")
        s.add(tenant)
        s.flush()
        tenant_id = tenant.id
        boss, _ = add_member(s, tenant_id, "boss@smalltech.in", "admin")
        boss_id = boss.id

    cli.main(["create-runner-pairing", "smalltech", "Asha@SmallTech.in", "--name", "Asha's MacBook"])
    out = capsys.readouterr()
    assert out.out.strip() == "K7M2Q-9XPTD" and "expires 2026-12-22T10:10:00+00:00" in out.err
    with session_scope() as s:
        asha = s.scalar(select(User).where(User.email == "asha@smalltech.in"))
        assert s.get(Membership, (asha.id, tenant_id)).role == "member"        # added, as a member
        assert seen == [(tenant_id, asha.id, "Asha's MacBook")]

    cli.main(["create-runner-pairing", "smalltech", "boss@smalltech.in"])       # an existing admin stays an admin
    with session_scope() as s:
        assert s.get(Membership, (boss_id, tenant_id)).role == "admin"
    assert seen[-1] == (tenant_id, boss_id, None)

    with pytest.raises(SystemExit) as e:
        cli.main(["create-runner-pairing", "smalltech", "boss@smalltech.in", "--name", "taken"])
    assert "runner_exists" in str(e.value.code)
    with pytest.raises(SystemExit, match="no tenant nowhere"):
        cli.main(["create-runner-pairing", "nowhere", "asha@smalltech.in"])
    with pytest.raises(SystemExit, match="valid email"):
        cli.main(["create-runner-pairing", "smalltech", "not-an-email"])


# ------------------------------------------------------------------ audit fixes (SMA-187 slice C)

@pytest.mark.parametrize("url, why", [
    ("https://example.com\\@10.0.0.1/", "backslash"),
    ("https://example.com/a b", "whitespace"),
    ("https://example.com/\tx", "whitespace"),
    ("https://exa\nmple.com/", "whitespace"),
    (" https://example.com/", "whitespace"),
    ("https://example.com/\x00", "control"),
    ("https://example.com/\x7f", "control"),
    ("https://example.com/\u00a0", "whitespace"),
    ("https://example.com/\ud800", "broken character"),
    ("https://user@example.com/", "user name"),
    ("https://user:pw@example.com/", "user name"),
    ("https://example.com:80@10.0.0.1/", "user name"),
    ("ftp://example.com/", "http(s)"),
    ("file:///etc/passwd", "http(s)"),
    ("//example.com/", "http(s)"),
    ("https:///path", "no host"),
    ("https://example.com:port/", "valid URL"),
    ("", "empty"),
    (None, "empty"),
])
def test_a_job_url_parsers_could_disagree_about_is_refused_before_the_browser(tmp_path, url, why):
    from scraper0.agent.browser import check_job_url
    seen = []
    browser = LocalBrowser(tmp_path / "profile", allow=lambda u: seen.append(u) or True)     # a guard that says yes
    try:
        with pytest.raises(RenderError) as e:
            browser.render(url)
    finally:
        browser.close()
    assert e.value.code == "url_blocked" and why in e.value.message
    assert seen == [] and browser._w is None and not (tmp_path / "profile").exists()       # no lookup, no browser
    json.dumps(e.value.evidence, ensure_ascii=False).encode("utf-8")   # the evidence can always be sent
    for fine in ("https://example.com/", "http://EXAMPLE.com:8080/a?b=c#d", "https://xn--bcher-kva.example/%20x"):
        check_job_url(fine)


def test_a_broken_job_url_is_failed_and_reported_not_crashed_on(server, tmp_path, capsys):
    server.paired().add_job(render_job(url="https://example.com/\ud800\n"))
    browser = LocalBrowser(tmp_path / "profile", allow=lambda u: True)
    try:
        assert loop.run_once(client_for(server), browser) == "job1"
    finally:
        browser.close()
    job = server.jobs["job1"]
    assert job["status"] == "failed" and job["error"]["code"] == "url_blocked" and job["error"]["step"] == "goto"
    assert job["error"]["evidence"] == {"url": "https://example.com/??"}
    assert job["progress"] == [{"message": "rendering https://example.com/??"}]
    lines = [line for line in capsys.readouterr().err.splitlines() if line.startswith("agent_")]
    assert len(lines) == 2 and all("url=https://example.com/??" in line for line in lines)   # still one line each


@pytest.mark.parametrize("requested, final, same", [
    ("https://example.com/a", "https://example.com/b?x=1", True),
    ("https://example.com/", "https://www.example.com/", True),           # one leading www. is ignored, either side
    ("https://www.example.com/", "https://example.com/", True),
    ("https://EXAMPLE.com/", "https://example.com/", True),
    ("http://example.com/", "https://example.com/", True),                # the upgrade, default ports
    ("http://example.com/", "https://www.example.com/", True),
    ("https://example.com/", "http://example.com/", False),               # a downgrade is another port
    ("http://example.com:8080/", "https://example.com/", False),
    ("http://example.com/", "https://example.com:8443/", False),
    ("https://example.com/", "https://example.com:444/", False),
    ("https://example.com:443/", "https://example.com/", True),           # the effective port
    ("https://example.com/", "https://evil.com/", False),
    ("https://example.com/", "https://sub.example.com/", False),
    ("https://example.com/", "https://example.com.evil.com/", False),
    ("https://www.com/", "https://com/", False),                          # www. is kept when nothing with a dot is left
    ("https://www.www.example.com/", "https://example.com/", False),      # one www., not two
    ("http://127.0.0.1:8765/", "http://localhost:8765/", False),
    ("https://bücher.example/", "https://xn--bcher-kva.example/", True),
    ("https://example.com/", "about:blank", False),
    ("https://example.com/", "https://example.com:x/", False),
])
def test_on_site_compares_host_and_effective_port(requested, final, same):
    from scraper0.agent.browser import on_site
    assert on_site(requested, final) is same


def test_loop_reports_an_off_site_redirect_with_both_urls(server):
    error = RenderError("off_site_redirect", "the page left example.com and ended on evil.com",
                        {"url": "https://example.com/", "final_url": "https://evil.com/x"})
    server.paired().add_job()
    loop.run_once(client_for(server), FakeBrowser(error=error))
    job = server.jobs["job1"]
    assert job["status"] == "failed" and job["result"] is None and server.bodies("/complete") == []
    assert job["error"] == {"code": "off_site_redirect", "message": error.message, "step": "goto",
                            "evidence": {"url": "https://example.com/", "final_url": "https://evil.com/x"}}


def test_from_wire_uses_the_requested_site_like_the_renderer():
    """render.py keeps the JSON of the site that was ASKED for. `from_wire(d, url)` applies exactly that; without
    `url` the final URL stands in, which is the same site for every result a runner sends (no off-site result)."""
    result = sample_result(url="https://www.example.com/landing")
    sent = json.loads(json.dumps(wire.to_wire(result)))
    assert wire.from_wire(sent).json_responses == result.json_responses
    assert wire.from_wire(sent, "http://example.com/").json_responses == result.json_responses
    assert wire.from_wire(sent, "https://other.net/").json_responses == []      # the requested site decides
    assert wire.from_wire(sent, "https://other.net/").final_url == "https://www.example.com/landing"


@pytest.mark.parametrize("down, status", [(1, None), (0, 503), (0, 500), (0, 400)])
def test_a_failed_first_progress_call_is_a_missed_beat_not_a_lost_job(server, capsys, down, status):
    server.paired().add_job()
    browser = FakeBrowser()
    real, state = server.handler, {"first": True}

    def handler(request):                                             # only the first progress call fails
        if request.url.path.endswith("/progress") and state["first"]:
            state["first"] = False
            if status is None:
                raise httpx.ConnectError("connection refused", request=request)
            return httpx.Response(status, json={"error": {"code": "unavailable", "message": "try later"}})
        return real(request)
    server.handler = handler
    assert loop.run_once(client_for(server), browser) == "job1"       # nothing raised out of run_once
    assert len(browser.renders) == 1 and server.jobs["job1"]["status"] == "succeeded"
    assert "agent_retry" in capsys.readouterr().err and down in (0, 1)


def test_the_first_progress_call_still_stops_on_a_rejected_token_or_a_gone_job(server):
    server.paired().add_job()
    server.status_next.append(("/progress", 409, "job_not_running"))
    browser = FakeBrowser()
    assert loop.run_once(client_for(server), browser) == "job1" and browser.renders == []     # dropped
    server.add_job(render_job("job2"))
    server.jobs["job1"]["status"] = "failed"
    server.status_next.append(("/progress", 401, "runner_revoked"))
    with pytest.raises(AgentAuthError):
        loop.run_once(client_for(server), browser)
    assert browser.renders == []


def test_a_failure_report_is_retried_over_transient_errors_with_backoff(server, monkeypatch):
    waits = []
    monkeypatch.setattr(loop.time, "sleep", waits.append)
    server.paired().add_job()
    browser = FakeBrowser(error=RenderError("render_failed", "the page did not load", {"url": "https://example.com/"}),
                          on_render=lambda: (setattr(server, "network_down", 1),
                                             server.status_next.extend([("/fail", 503, "unavailable"),
                                                                        ("/fail", 502, "bad_gateway")])))
    loop.run_once(client_for(server), browser)
    assert server.jobs["job1"]["status"] == "failed" and server.jobs["job1"]["error"]["code"] == "render_failed"
    assert len(server.bodies("/fail")) == 4 and waits == [1.0, 2.0, 4.0]       # dropped, 503, 502, accepted

    server.add_job(render_job("job2"))                                 # a result is retried the same way over a 503
    waits.clear()
    browser = FakeBrowser(on_render=lambda: server.status_next.append(("/complete", 503, "unavailable")))
    loop.run_once(client_for(server), browser)
    assert server.jobs["job2"]["status"] == "succeeded" and waits == [1.0]


def test_a_report_is_not_retried_when_the_error_is_not_transient_and_gives_up_in_the_end(server, monkeypatch):
    waits = []
    monkeypatch.setattr(loop.time, "sleep", waits.append)
    server.paired().add_job()
    browser = FakeBrowser(error=RenderError("render_failed", "x"),
                          on_render=lambda: server.status_next.append(("/fail", 422, "invalid")))
    with pytest.raises(AgentError):
        loop.run_once(client_for(server), browser)
    assert len(server.bodies("/fail")) == 1 and waits == []            # a refusal is an answer

    server.jobs["job1"]["status"] = "failed"
    server.add_job(render_job("job2"))
    browser = FakeBrowser(error=RenderError("render_failed", "x"), on_render=lambda: setattr(server, "network_down", 9))
    with pytest.raises(httpx.TransportError):                          # run_forever backs off and claims again
        loop.run_once(client_for(server), browser)
    assert len(server.bodies("/fail")) == 1 + loop.REPORT_TRIES and waits == [1.0, 2.0, 4.0]
    server.network_down = 0

    server.jobs["job2"]["status"] = "failed"                           # a rejected token is never retried
    server.add_job(render_job("job3"))
    waits.clear()
    browser = FakeBrowser(error=RenderError("render_failed", "x"), on_render=lambda: setattr(server, "revoked", True))
    with pytest.raises(AgentAuthError):
        loop.run_once(client_for(server), browser)
    assert waits == []


def test_heartbeats_continue_while_the_result_uploads(server):
    server.paired().add_job()
    seen = {}

    def slow_upload():
        before = len(server.jobs["job1"]["progress"])
        time.sleep(0.5)
        seen["beats"] = len(server.jobs["job1"]["progress"]) - before
    server.hooks["/complete"] = slow_upload
    assert loop.run_once(client_for(server), FakeBrowser(), heartbeat_s=0.05) == "job1"       # no JobGone, no error
    assert seen["beats"] >= 3, seen                                    # the runner was not silent during the upload
    assert server.jobs["job1"]["status"] == "succeeded"
    assert not [t for t in threading.enumerate() if t.name == "agent-heartbeat"]


def test_heartbeats_continue_while_a_failure_report_is_retried(server, monkeypatch):
    monkeypatch.setattr(loop, "REPORT_RETRY_S", 0.2)
    server.paired().add_job()
    seen = {}

    def on_render():
        seen["before"] = len(server.jobs["job1"]["progress"])
        server.status_next.append(("/fail", 503, "unavailable"))
    browser = FakeBrowser(error=RenderError("render_failed", "x"), on_render=on_render)
    loop.run_once(client_for(server), browser, heartbeat_s=0.04)
    assert server.jobs["job1"]["status"] == "failed"
    assert len(server.jobs["job1"]["progress"]) - seen["before"] >= 2


def test_failure_evidence_carries_the_page_title_when_a_page_had_loaded(monkeypatch):
    from scraper0.agent.browser import evidence_of, page_title
    assert page_title("<html><head><TITLE lang=en>\n  Sign in &amp; continue \n</TITLE></head></html>") == "Sign in & continue"
    assert page_title("<html><body>no title</body></html>") is None and page_title(None) is None
    assert page_title("<title></title>") is None and len(page_title("<title>" + "x" * 900 + "</title>")) == 200
    assert evidence_of("https://example.com/", "<title>Home</title>") == {"url": "https://example.com/", "title": "Home"}
    assert evidence_of("https://example.com/") == {"url": "https://example.com/"}

    monkeypatch.setattr(wire, "MAX_HTML_BYTES", 50)
    big = RenderResult(html="<html><head><title>Big page</title></head><body>" + "x" * 100 + "</body></html>",
                       final_url="https://example.com/big")
    with pytest.raises(RenderError) as e:
        wire.to_wire(big)
    assert e.value.code == "result_too_large"
    assert e.value.evidence == {"url": "https://example.com/big", "title": "Big page"}


def test_the_agents_hints_are_commands_that_run_from_a_checkout(cli, server, home):
    code, _, err = cli("status")
    assert code == 1 and "uv run scraper0 agent pair <code>" in err
    code, out, _ = cli("pair", CODE, "--server", BASE_URL)
    assert code == 0 and "start it with: uv run scraper0 agent run" in out
    code, _, err = cli("pair", CODE, "--server", BASE_URL)
    assert code == 1 and "`uv run scraper0 agent unpair`" in err
    server.revoked = True
    code, _, err = cli("status")
    assert code == 2 and "`uv run scraper0 agent unpair`" in err


def test_the_demo_page_hint_is_a_command_that_runs_from_a_checkout(monkeypatch, capsys):
    monkeypatch.setattr(demo.DemoServer, "serve_forever", lambda self: None)
    assert agent_cli.main(["demo-page", "--port", "0"]) == 0
    assert "uv run scraper0 agent run --allow-host 127.0.0.1:" in capsys.readouterr().out


def test_only_this_process_s_browsers_on_the_profile_are_killed_and_a_stale_lock_is_cleared(tmp_path):
    """The kill path, without a browser: stand-in processes that carry Chrome's `--user-data-dir=<profile>`."""
    from scraper0.agent import browser as browser_mod
    profile, other = tmp_path / "profile", tmp_path / "profile2"
    profile.mkdir()
    other.mkdir()
    sleeper = "import time; time.sleep(60)"
    ours = subprocess.Popen([PYTHON, "-c", sleeper, f"--user-data-dir={profile}", "--other-flag"])
    near = subprocess.Popen([PYTHON, "-c", sleeper, f"--user-data-dir={other}"])       # another profile
    os.symlink("host-12345", profile / "SingletonLock")               # dangling, as a killed Chrome leaves it
    (profile / "SingletonCookie").write_text("x")
    (profile / "Default").mkdir()
    try:
        deadline = time.monotonic() + 10
        while ours.pid not in browser_mod.profile_pids(profile) and time.monotonic() < deadline:
            time.sleep(0.05)
        assert browser_mod.profile_pids(profile) == {ours.pid} and browser_mod.profile_pids(other) == {near.pid}
        assert browser_mod.clear_stale_profile_lock(profile) is False              # in use: the lock stays
        assert os.path.islink(profile / "SingletonLock")

        assert browser_mod.kill_profile_browsers(profile) == {ours.pid}
        assert ours.wait(timeout=10) != 0 and near.poll() is None                  # the other profile's lives
        assert browser_mod.profile_pids(profile) == set()
        assert browser_mod.clear_stale_profile_lock(profile) is True
        assert sorted(p.name for p in profile.iterdir()) == ["Default"]            # only the lock files went
    finally:
        for proc in (ours, near):
            proc.kill()
            proc.wait(timeout=10)


def test_the_driver_is_killed_only_while_it_is_still_this_process_s_playwright_child():
    """The driver's pid is recorded at launch; by the time of the kill it can belong to another process."""
    from scraper0.agent import browser as browser_mod
    sleeper = "import time; time.sleep(60)"
    driver = subprocess.Popen([PYTHON, "-c", sleeper, "/x/playwright/driver/node", "run-driver"])
    plain = subprocess.Popen([PYTHON, "-c", sleeper, "something-else"])       # our child, not a driver
    # a driver-looking process that is not our child: started by an intermediate process that exits at once
    spawn = ("import subprocess, sys; p = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)', "
             "'/x/playwright/driver/node'], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL); print(p.pid)")
    foreign = int(subprocess.run([PYTHON, "-c", spawn], capture_output=True, text=True, timeout=30).stdout)
    try:
        deadline = time.monotonic() + 10
        while not browser_mod.is_own_driver(driver.pid) and time.monotonic() < deadline:
            time.sleep(0.05)
        assert browser_mod.is_own_driver(driver.pid)
        assert not browser_mod.is_own_driver(plain.pid) and not browser_mod.is_own_driver(foreign)
        rows = [(41, os.getpid(), "node /x/playwright/driver/cli.js run-driver"), (42, 1, "node playwright"),
                (43, os.getpid(), "python other")]
        assert [browser_mod.is_own_driver(pid, rows) for pid in (41, 42, 43, 44)] == [True, False, False, False]

        assert browser_mod.kill_driver(None) is False
        assert browser_mod.kill_driver(plain.pid) is False and browser_mod.kill_driver(foreign) is False
        time.sleep(0.2)
        assert plain.poll() is None
        assert_running(foreign)                                          # both still running
        assert browser_mod.kill_driver(driver.pid) is True
        assert driver.wait(timeout=10) != 0
        assert browser_mod.kill_driver(driver.pid) is False            # gone (reaped): nothing to kill
    finally:
        for proc in (driver, plain):
            proc.kill()
            proc.wait(timeout=10)
        try:
            os.kill(foreign, 9)
        except OSError:
            pass


def test_a_browser_another_process_started_on_the_profile_is_left_alone(tmp_path):
    from scraper0.agent import browser as browser_mod
    profile = tmp_path / "profile"
    profile.mkdir()
    # started by an intermediate process that exits at once: not a descendant of this one any more
    spawn = ("import subprocess, sys; p = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)', "
             f"{f'--user-data-dir={profile}'!r}], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL); print(p.pid)")
    pid = int(subprocess.run([PYTHON, "-c", spawn], capture_output=True, text=True, timeout=30).stdout)
    try:
        deadline = time.monotonic() + 10
        while pid not in browser_mod.profile_pids(profile) and time.monotonic() < deadline:
            time.sleep(0.05)
        assert browser_mod.profile_pids(profile) == {pid}
        assert browser_mod.kill_profile_browsers(profile) == set()
        assert_running(pid)                                              # still running
        assert browser_mod.kill_profile_browsers(profile, known={pid}) == {pid}    # unless it was recorded as ours
    finally:
        try:
            os.kill(pid, 9)
        except OSError:
            pass


# ------------------------------------------------------------------ hardening: userinfo in the server URL (R3)

@pytest.mark.parametrize("url", ["https://u:pw@scraper0.example.com", "https://user@scraper0.example.com",
                                 "http://u:pw@localhost:3000", "https://:pw@scraper0.example.com"])
def test_a_server_url_with_userinfo_is_refused(cli, server, home, url):
    with pytest.raises(ValueError):
        agent_cli.check_server_url(url)
    code, _, err = cli("pair", CODE, "--server", url)
    assert code == 1 and "user name or password" in err and "pw" not in err
    assert server.calls == [] and not (home / "config.json").exists()


# ------------------------------------------------------------------ hardening: the profile under any spelling (R4)

def test_profile_pids_matches_the_profile_written_or_resolved(tmp_path):
    from scraper0.agent import browser as browser_mod
    real = tmp_path / "real-home" / "profile"
    real.mkdir(parents=True)
    link = tmp_path / "link-home"
    link.symlink_to(tmp_path / "real-home")
    spelt = link / "profile"
    rows = [(11, 1, f"/Applications/Google Chrome --user-data-dir={spelt} --no-first-run"),
            (12, 1, f"chromium --headless --user-data-dir={os.path.realpath(real)}"),
            (13, 1, f"chrome --user-data-dir={real}2 --x"),                  # another profile with a longer name
            (14, 1, "chrome --user-data-dir=/elsewhere/profile")]
    assert browser_mod.profile_pids(real, rows) == {11, 12}
    assert browser_mod.profile_pids(spelt, rows) == {11, 12}
    assert browser_mod.profile_pids(tmp_path / "nothing", rows) == set()


@pytest.mark.skipif(not os.path.islink("/tmp"), reason="/tmp is a symlink to /private/tmp on macOS only")
def test_profile_pids_treats_tmp_and_private_tmp_as_one_place():
    from scraper0.agent import browser as browser_mod
    rows = [(21, 1, "chrome --user-data-dir=/tmp/s0-agent-home-x/profile --no-first-run"),
            (22, 1, "chrome --user-data-dir=/private/tmp/s0-agent-home-x/profile")]
    # the directory need not exist: `agent run` may hold it under the other spelling
    assert browser_mod.profile_pids("/private/tmp/s0-agent-home-x/profile", rows) == {21, 22}
    assert browser_mod.profile_pids("/tmp/s0-agent-home-x/profile", rows) == {21, 22}

