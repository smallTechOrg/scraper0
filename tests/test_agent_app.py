"""The desktop app's engine (agent/app.py), offline: its JSON-lines protocol and the supervisor, against the in-memory
protocol server and a fake browser."""
import io
import json
import os
import threading
import time

import pytest
from runner_fake import BASE_URL, CODE, TOKEN, FakeRunnerServer, plan_job, render_job

from scraper0.agent import app as app_mod
from scraper0.agent import cli as agent_cli
from scraper0.agent import store
from scraper0.agent.plans import PlanRun
from scraper0.core.render import RenderResult


class FakeBrowser:
    channel = "chrome"

    def __init__(self, made):
        made.append(self)
        self.started = self.closed = False
        self.shown = 0
        self.hold = None                 # an Event: a plan runs until it is set, or until it is told to stop
        self.first = False               # macOS: whether this Chrome would get the person's clicks

    def start(self):
        self.started = True

    def in_the_way(self):
        return self.first

    def make_way(self):
        if self.first:
            self.started = False

    def close(self):
        self.closed = True

    def show(self):
        self.shown += 1

    def hide(self):
        self.shown -= 1

    def render(self, url, timeout_s=75, block_resources=True):
        return RenderResult(html="<html></html>", final_url=url, json_responses=[], requests=[])

    def run_plan(self, plan, data, base_url, timeout_s=90, progress=None, should_stop=None):
        from scraper0.agent.browser import RenderError
        progress("scrolling: 2 posts so far", {})
        while self.hold is not None and not self.hold.is_set():
            if should_stop():
                raise RenderError("cancelled", "the job was cancelled while the plan was running")
            time.sleep(0.01)
        return PlanRun(output={"posts": [{"a": 1}, {"a": 2}]}, session="ok", final_url=base_url, calls=[],
                       usage={"page_loads": 1})


class Harness:
    def __init__(self, tmp_path, server):
        self.server, self.home, self.lines, self.browsers = server, tmp_path / "home", [], []
        self.chrome, self.hold, self.first = True, None, False
        self.ids = 0
        self.app = app_mod.RunnerApp(self.home, lambda o: self.lines.append(json.loads(json.dumps(o))), BASE_URL,
                                     http_factory=server.http, browser_factory=self._browser,
                                     chrome=lambda: self.chrome)

    def _browser(self):
        browser = FakeBrowser(self.browsers)
        browser.hold, browser.first = self.hold, self.first
        return browser

    @property
    def state(self):
        return next(x for x in reversed(self.lines) if x["type"] == "state")

    def until(self, check, timeout=10):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if check(self.state):
                return self.state
            time.sleep(0.01)
        raise AssertionError(f"never happened; the state is {self.state}")

    def do(self, cmd, **fields):
        self.ids += 1
        self.app.command({"id": self.ids, "cmd": cmd, **fields})
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline:
            for x in list(self.lines):
                if x["type"] == "reply" and x["id"] == self.ids:
                    return x
            time.sleep(0.01)
        raise AssertionError(f"no reply to {cmd}")


@pytest.fixture
def h(tmp_path, monkeypatch):
    monkeypatch.setattr(app_mod, "RETRY_S", 0.05)
    server = FakeRunnerServer()
    monkeypatch.setattr(agent_cli, "HTTP_FACTORY", server.http)
    harness = Harness(tmp_path, server)
    yield harness
    if harness.hold:
        harness.hold.set()
    harness.app.stop()
    if harness.app._thread.is_alive():
        harness.app.join()


def pair(h):
    h.server.paired()
    store.save(h.home, {"server_url": BASE_URL, "runner_id": "r1", "token": TOKEN, "name": "Asha's PC",
                        "tenant": {"name": "smallTech"}, "account": {"email": "asha@smalltech.in"}})


def test_a_new_computer_is_paired_and_starts_working(h):
    h.app.start()
    h.until(lambda s: s["phase"] == "unpaired")
    assert "used or expired" in h.do("pair", code="WRONG")["error"]
    assert h.do("pair", code=f" {CODE} ") == {"type": "reply", "id": 2, "ok": True}
    state = h.until(lambda s: s["phase"] == "ready")
    assert state["runner"]["account"] == "asha@smalltech.in" and state["runner"]["workspace"] == "smallTech"
    assert h.browsers[0].started
    assert TOKEN not in json.dumps(h.lines)                          # never handed to the window
    assert "already paired" in h.do("pair", code=CODE)["error"]


def test_a_job_shows_while_it_runs_and_stays_in_the_list(h):
    pair(h)
    h.hold = threading.Event()
    h.app.start()
    h.until(lambda s: s["phase"] == "ready")
    h.server.add_job(plan_job(action="search_posts", input={"keywords": "hiring ai trainer", "handle": "x1"}))
    state = h.until(lambda s: s["job"] and s["job"]["note"] and "2 posts" in s["job"]["note"])
    assert state["phase"] == "working" and state["job"]["title"] == "Searching posts: hiring ai trainer"
    assert state["window"] == "hidden"
    assert h.do("watch")["ok"] and h.browsers[0].shown == 1 and h.state["window"] == "shown"
    assert h.do("hide")["ok"] and h.browsers[0].shown == 0 and h.state["window"] == "hidden"
    h.hold.set()
    state = h.until(lambda s: s["phase"] == "ready" and s["recent"])
    [row] = state["recent"]
    assert row["ok"] and row["items"] == 2 and row["title"].endswith("hiring ai trainer")
    assert state["sites"]["fixture-test"]["pages_today"] == 1 and state["sites"]["fixture-test"]["sign_in"] == "ok"
    again = app_mod.RunnerApp(h.home, lambda o: None, BASE_URL)      # the next start of the app
    assert again.state["recent"] == [row]
    if os.name == "posix":
        assert (h.home / app_mod.ACTIVITY_NAME).stat().st_mode & 0o777 == 0o600


def test_a_chrome_that_would_take_the_persons_clicks_is_open_only_for_jobs(h):
    pair(h)
    h.hold, h.first = threading.Event(), True
    h.app.start()
    h.until(lambda s: s["phase"] == "ready")
    assert not h.browsers[0].started                                 # nothing opens at login
    h.server.add_job(plan_job())
    h.until(lambda s: s["job"] and s["job"]["note"])
    assert h.browsers[0].started
    h.hold.set()
    h.until(lambda s: s["phase"] == "ready" and s["recent"])
    deadline = time.monotonic() + 10
    while h.browsers[0].started and time.monotonic() < deadline:
        time.sleep(0.01)
    assert not h.browsers[0].started and h.server.jobs["job1"]["status"] == "succeeded"


def test_pause_lets_the_job_finish_closes_chrome_and_outlives_a_restart(h):
    pair(h)
    h.hold = threading.Event()
    h.app.start()
    h.until(lambda s: s["phase"] == "ready")
    h.server.add_job(plan_job())
    h.until(lambda s: s["phase"] == "working")
    assert h.do("pause")["ok"]
    assert h.state["paused"] and h.state["phase"] == "working"       # the job goes on
    h.hold.set()
    h.until(lambda s: s["phase"] == "paused")
    assert h.server.jobs["job1"]["status"] == "succeeded" and h.browsers[0].closed
    assert "not open" in h.do("watch")["error"]
    assert app_mod.RunnerApp(h.home, lambda o: None, BASE_URL).state["paused"]
    h.do("resume")
    h.until(lambda s: s["phase"] == "ready")
    assert len(h.browsers) == 2


def test_quitting_stops_the_job_and_says_why(h):
    pair(h)
    h.hold = threading.Event()                                       # never set: only the quit can end the job
    h.app.start()
    h.until(lambda s: s["phase"] == "ready")
    h.server.add_job(plan_job())
    h.until(lambda s: s["job"] and s["job"]["note"])
    client = h.app._client
    h.do("quit")
    client.stopping.wait(1)
    h.app.join()
    job = h.server.jobs["job1"]
    assert not h.app._thread.is_alive() and h.browsers[0].closed
    if job["error"]["code"] != "plan_failed":
        raise AssertionError(job)
    assert job["error"]["message"] == app_mod.STOPPED


def test_a_signed_out_site_asks_for_the_person_until_they_sign_in(h, monkeypatch):
    pair(h)
    h.app.start()
    h.until(lambda s: s["phase"] == "ready")
    h.app.on_job(plan_job(site_id="linkedin-com"))
    h.app.on_done("runner_needs_login", "sign in again", None, {"page_loads": 1})
    assert h.state["attention"] == {"kind": "sign_in", "site": "linkedin-com"}
    assert h.state["recent"][0]["error"] == "LinkedIn needs you to sign in."
    seen = []

    def login(args, done=None):
        seen.append((args.site_id, h.browsers[0].closed, h.state["phase"]))      # the profile is free by now
        assert done.wait(10)                                                     # "I have signed in"
        h.server.sessions["linkedin-com"] = {"state": "ok"}                      # what cmd_login reports
        return 0
    monkeypatch.setattr(agent_cli, "cmd_login", login)
    assert h.do("sign_in", site="linkedin-com")["ok"]
    h.until(lambda s: s["phase"] == "signing_in")
    h.do("sign_in_done")
    state = h.until(lambda s: s["phase"] == "ready")
    assert seen == [("linkedin-com", True, "signing_in")]
    assert state["attention"] is None and state["sites"]["linkedin-com"]["sign_in"] == "ok"


def test_no_chrome_a_revoked_runner_and_an_old_app_are_said_plainly(h):
    pair(h)
    h.chrome = False
    h.app.start()
    h.until(lambda s: s["phase"] == "chrome_missing")
    h.chrome = True                                                  # installed meanwhile: picked up by itself
    h.until(lambda s: s["phase"] == "ready")
    h.server.min_protocol = 99
    h.until(lambda s: s["phase"] == "update_required")
    h.server.min_protocol = 1
    h.server.revoked = True
    h.do("resume")
    h.until(lambda s: s["phase"] == "revoked")
    h.do("unpair")
    h.until(lambda s: s["phase"] == "unpaired")
    assert store.load(h.home) is None


def test_the_network_going_away_shows_and_clears(h):
    pair(h)
    h.server.network_down = 2
    h.app.start()
    h.until(lambda s: s["phase"] == "offline")
    h.until(lambda s: s["phase"] == "ready")


def test_serve_speaks_json_lines_and_ends_with_stdin(tmp_path):
    out = io.StringIO()
    code = app_mod.serve(tmp_path / "home", BASE_URL, stdin=io.StringIO('nonsense\n{"id": 7, "cmd": "state"}\n{"id": 8, "cmd": "fly"}\n'),
                         stdout=out)
    lines = [json.loads(x) for x in out.getvalue().splitlines()]
    assert code == 0 and {"type": "reply", "id": 7, "ok": True} in lines
    assert {"type": "reply", "id": 8, "ok": False, "error": "unknown command"} in lines


def test_job_titles_name_the_subject_and_hide_secrets():
    assert app_mod.job_title(render_job(url="https://example.com/a")) == "Reading a page: https://example.com/a"
    assert app_mod.job_title(plan_job(action="some_new_action", input={})) == "Some new action"
    title = app_mod.job_title(render_job(url="https://example.com/a?access_token=abcdef0123456789"))
    assert "abcdef0123456789" not in title


def test_the_sign_in_window_is_closed_when_the_person_says_done(monkeypatch):
    import subprocess
    import sys
    closed = []
    monkeypatch.setattr(app_mod, "close_window", lambda proc: (closed.append(proc.pid), proc.kill()))
    proc = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])
    done = threading.Event()
    done.set()
    agent_cli._wait_for_sign_in(proc, 60, done)
    assert closed == [proc.pid] and proc.poll() is not None
