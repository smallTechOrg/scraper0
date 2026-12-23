"""The local runner end to end (spec/local-runner.md, roadmap Phase 1 slice E): the real FastAPI app, the real agent
(`AgentClient` speaking the runner protocol to that app, `loop.run_once` / `run_forever` in a thread, the agent CLI),
pairing through the dashboard API and through `scraper0 create-runner-pairing`, and a `/v2` read with `run_as`
answered through the normal job.

Offline by default: the browser is a fake returning a `RenderResult`. Under the `browser` marker the same journey
runs with the real `LocalBrowser` (headless Chromium, a temporary agent home) against the agent's own demo page on
127.0.0.1. No real website is ever requested."""
import os
import json
import re
import stat
import threading
import time
from pathlib import Path
from urllib.parse import urlsplit

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import func, select
from zer0_fake import sign_in

from scraper0 import __version__
from scraper0.agent import cli as agent_cli
from scraper0.agent import demo, loop, store
from scraper0.agent.browser import LocalBrowser, RenderError
from scraper0.agent.client import AgentAuthError, AgentClient, AgentError
from scraper0.config import get_settings
from scraper0.core.render import CapturedRequest, RenderResult
from scraper0.db.models import AIUsage, Job, JobEvent, Runner
from scraper0.db.session import session_scope
from scraper0.services import runners

H = {"X-Requested-With": "scraper0"}
ADMIN = "root@example.com"
SERVER = "http://127.0.0.1:5001"            # what the agent believes it talks to; the transport is the TestClient
SITE_URL = "https://example.com"
SITE = "example-com"
PAGE = "https://example.com/pricing?x=1"
ACTION = "render_page"
CODE_RE = re.compile(r"^[ABCDEFGHJKLMNPQRSTUVWXYZ23456789]{5}-[ABCDEFGHJKLMNPQRSTUVWXYZ23456789]{5}$")
HTML = "<html><head><title>Pricing</title></head><body><h1>rendered on the runner</h1></body></html>"
DATA_BODY = '{"hello": "runner"}'
# what a signed-in profile would send and receive: none of it may reach scraper0
COOKIE_SECRET = "sessionid=COOKIE-SECRET-1f3a9d"
BEARER_SECRET = "Bearer BEARER-SECRET-9c2e77"
SET_COOKIE_SECRET = "sid=SETCOOKIE-SECRET-77aa01; HttpOnly; Secure"
SECRETS = ("COOKIE-SECRET-1f3a9d", "BEARER-SECRET-9c2e77", "SETCOOKIE-SECRET-77aa01")


# ------------------------------------------------------------------ fixtures / helpers

@pytest.fixture(autouse=True)
def never_the_real_home(tmp_path, monkeypatch):
    """The agent's home is a temporary directory for every test here, whatever a test passes or forgets."""
    monkeypatch.setenv(store.HOME_ENV, str(tmp_path / "agent-home-env"))
    monkeypatch.delenv(agent_cli.SERVER_ENV, raising=False)


@pytest.fixture
def settings(monkeypatch):
    monkeypatch.setattr(runners, "CLAIM_RECHECK_S", 0.02)
    return get_settings()


@pytest.fixture
def no_ai(monkeypatch):
    """Any LLM call on the run path fails the test."""
    from scraper0.core import llm
    calls = []

    def refuse(*a, **kw):
        calls.append(a)
        raise AssertionError("an LLM call was made on the local run path")
    monkeypatch.setattr(llm, "complete", refuse)
    return calls


@pytest.fixture
def app(settings):
    from scraper0.api import routes_public
    from scraper0.api.app import create_app
    from scraper0.bootstrap import seed
    routes_public._rl.clear()               # the pair rate limit is per client IP and lives in the process
    seed()
    return create_app(run_startup=False)


def onboard(app, admin, slug):
    """A tenant with its admin a@<slug>.org → (signed-in admin client, API-key client)."""
    ar = TestClient(app).post("/v1/access-requests", json={"name": "A", "email": f"a@{slug}.org", "organisation": slug})
    r = admin.post(f"/v1/admin/access-requests/{ar.json()['data']['id']}/approve", json={"slug": slug}, headers=H)
    assert r.status_code == 200, r.text
    c = sign_in(app, f"a@{slug}.org", "editor")
    key = c.post("/v1/api-keys", json={"name": "k"}, headers=H).json()["data"]["key"]
    return c, TestClient(app, headers={"X-API-Key": key})


def member(app, tenant_admin, email):
    r = tenant_admin.post("/v1/members", json={"email": email, "role": "member"}, headers=H)
    assert r.status_code == 201, r.text
    return sign_in(app, email, "editor")


@pytest.fixture
def world(app, no_ai):
    admin = sign_in(app, ADMIN, "admin")
    acme, acme_key = onboard(app, admin, "acme")
    zed, zed_key = onboard(app, admin, "zed")
    return {"app": app, "admin": admin, "acme": acme, "acme_key": acme_key, "zed": zed, "zed_key": zed_key}


def setup_action(c, site_url=SITE_URL, name=ACTION, lock=True) -> str:
    """Onboard the site, create the render action and lock version 1, through the dashboard API → site id."""
    made = c.post("/v2/sites", json={"base_url": site_url}, headers=H)
    assert made.status_code in (200, 201), made.text
    site_id = made.json()["data"]["site_id"]
    r = c.post(f"/v2/sites/{site_id}/actions", json={"name": name, "implementation": "render"}, headers=H)
    assert r.status_code == 201, r.text
    assert (r.json()["data"]["run_on"], r.json()["data"]["status"]) == ("local", "draft")
    if lock:
        assert c.post(f"/v2/sites/{site_id}/actions/{name}/versions/1/lock", headers=H).status_code == 200
    return site_id


def read(c, site=SITE, action=ACTION, headers=None, **body):
    return c.post(f"/v2/sites/{site}/actions/{action}/read", json=body, headers=headers or {})


def err(r):
    return r.json()["error"]


def job_count() -> int:
    with session_scope() as s:
        return s.scalar(select(func.count()).select_from(Job))


def pairing_code(owner: TestClient, name: str | None = None) -> str:
    r = owner.post("/v1/runners", json={"name": name} if name else {}, headers=H)
    assert r.status_code == 201, r.text
    assert CODE_RE.match(r.json()["data"]["pairing_code"])
    return r.json()["data"]["pairing_code"]


def runner_view(c: TestClient, runner_id: str) -> dict | None:
    r = c.get("/v1/runners")
    assert r.status_code == 200, r.text
    return next((x for x in r.json()["data"] if x["id"] == runner_id), None)


def wait_status(c: TestClient, runner_id: str, want: str, within_s: float = 10) -> dict:
    deadline = time.monotonic() + within_s
    while True:
        view = runner_view(c, runner_id)
        if view is not None and view["status"] == want:
            return view
        assert time.monotonic() < deadline, f"runner {runner_id} never became {want}: {view}"
        time.sleep(0.05)


def wait_job(c: TestClient, job_id: str, statuses, within_s: float = 10) -> dict:
    deadline = time.monotonic() + within_s
    while True:
        pub = c.get(f"/v1/jobs/{job_id}").json()["data"]
        if pub["status"] in statuses:
            return pub
        assert time.monotonic() < deadline, f"job {job_id} stayed {pub['status']}"
        time.sleep(0.05)


def job_events(c: TestClient, job_id: str) -> list[tuple[str, dict]]:
    """The job's events as GET /v1/jobs/{id}/events streams them (the job has ended, so the stream ends)."""
    r = c.get(f"/v1/jobs/{job_id}/events")
    assert r.status_code == 200, r.text
    out = []
    for block in r.text.split("\n\n"):
        fields = dict(line.split(": ", 1) for line in block.splitlines() if ": " in line and not line.startswith(":"))
        if "event" in fields:
            out.append((fields["event"], json.loads(fields.get("data") or "null")))
    return out


def stored(job_id: str) -> str:
    """Everything scraper0 keeps about a job, as one string: the row and its events."""
    with session_scope() as s:
        j = s.get(Job, job_id)
        events = s.scalars(select(JobEvent).where(JobEvent.job_id == job_id).order_by(JobEvent.id)).all()
        return json.dumps({"input": j.input, "result": j.result, "progress": j.progress, "error": j.error,
                           "events": [[e.type, e.data] for e in events]}, default=str)


def header_names(call: dict) -> set[str]:
    return {k.lower() for k in call["headers"]} | {k.lower() for k in call["response_headers"]}


class FakeBrowser:
    """What `loop.run_once` needs of a browser. The page it "renders" made one call carrying a session cookie and
    a bearer token, and got a Set-Cookie back, as a signed-in profile would."""
    def __init__(self, html: str = HTML, gate: threading.Event | None = None):
        self.html, self.gate = html, gate
        self.calls: list[dict] = []
        self.errors: list[Exception] = []           # raised by the next renders, one each
        self.entered = threading.Event()

    def render(self, url, timeout_s=75, block_resources=True):
        self.calls.append({"url": url, "timeout_s": timeout_s, "block_resources": block_resources})
        self.entered.set()
        if self.gate is not None:
            assert self.gate.wait(20), "the test never released the render"
        if self.errors:
            raise self.errors.pop(0)
        p = urlsplit(url)
        data_url = f"{p.scheme}://{p.netloc}/data.json"
        call = CapturedRequest(
            "GET", data_url, {"Accept": "application/json", "Cookie": COOKIE_SECRET, "Authorization": BEARER_SECRET},
            None, 200, "application/json", DATA_BODY, [],
            {"Content-Type": "application/json", "Set-Cookie": SET_COOKIE_SECRET},
            {"cookie": COOKIE_SECRET, "authorization": BEARER_SECRET})
        return RenderResult(html=self.html, final_url=url, json_responses=[(data_url, DATA_BODY)], requests=[call])


class Agent:
    """The real agent in this process: it pairs with the code over the runner protocol, then runs
    `loop.run_forever` on a thread, exactly as `scraper0 agent run` does, with the app's TestClient as transport."""
    def __init__(self, app, code: str, browser, name: str = "E2E machine"):
        self.app, self.code, self.browser = app, code, browser
        first = AgentClient(SERVER, http=TestClient(app))
        self.paired = first.pair(code, name, "test-os-1.0-arm64", __version__)
        self.id, self.token, self.email = self.paired["runner_id"], self.paired["token"], self.paired["account"]["email"]
        self.client = AgentClient(SERVER, self.token, http=TestClient(app))
        self.cancel_seen = threading.Event()        # the heartbeat was told `cancel: true`
        real_progress = self.client.progress

        def progress(job_id, message=None, data=None):
            cancel = real_progress(job_id, message=message, data=data)
            if cancel:
                self.cancel_seen.set()
            return cancel
        self.client.progress = progress
        self.error: BaseException | None = None
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None

    def start(self, poll_s: float = 0.05, heartbeat_s: float = 0.05, long_poll: bool = False):
        assert self._thread is None or not self._thread.is_alive()
        self._stop = threading.Event()
        self.error = None

        def work():
            try:
                loop.run_forever(self.client, self.browser, poll_s=poll_s, long_poll=long_poll, stop=self._stop,
                                 heartbeat_s=heartbeat_s)
            except BaseException as e:  # noqa: BLE001 - read by the test
                self.error = e
        self._thread = threading.Thread(target=work, name="e2e-agent", daemon=True)
        self._thread.start()
        return self

    def alive(self) -> bool:
        return self._thread is not None and self._thread.is_alive()

    def join(self, within_s: float = 10) -> None:
        self._thread.join(within_s)
        assert not self._thread.is_alive(), "the agent loop did not end"

    def stop(self) -> None:
        self._stop.set()
        if self._thread is not None:
            self._thread.join(15)
            assert not self._thread.is_alive(), "the agent loop did not stop"


@pytest.fixture
def agents():
    """Agents started by a test; all of them are stopped whatever happens."""
    made: list[Agent] = []

    def make(app, owner: TestClient, browser=None, start: bool = True, **start_kw) -> Agent:
        agent = Agent(app, pairing_code(owner), browser or FakeBrowser())
        made.append(agent)
        return agent.start(**start_kw) if start else agent
    yield make
    for agent in made:
        gate = getattr(agent.browser, "gate", None)
        if gate is not None:
            gate.set()
        agent._stop.set()
    for agent in made:
        if agent._thread is not None:
            agent._thread.join(15)


# ------------------------------------------------------------------ the journey

def test_pair_go_online_and_render_through_v2(world, agents, no_ai):
    """Dashboard pairing code → the agent pairs → online in /v1/runners → a locked render action read through /v2
    with run_as returns the page and its captured call through the normal job, with no AI."""
    app, acme, key = world["app"], world["acme"], world["acme_key"]
    assert setup_action(acme) == SITE

    # pair: the code from the dashboard, traded by the agent for its token
    code = pairing_code(acme, "Asha's MacBook")
    [pending] = acme.get("/v1/runners").json()["data"]
    assert (pending["status"], pending["mine"], pending["busy"], pending["account"]["email"]) == \
        ("pending", True, False, "a@acme.org")
    browser = FakeBrowser()
    agent = Agent(app, code, browser, name="Asha's MacBook")
    assert agent.token.startswith("s0r_") and agent.email == "a@acme.org"
    assert agent.paired["tenant"]["slug"] == "acme" and agent.id == pending["id"]
    view = runner_view(acme, agent.id)
    assert (view["status"], view["name"], view["agent_version"], view["platform"]) == \
        ("offline", "Asha's MacBook", __version__, "test-os-1.0-arm64")      # paired, not yet seen
    assert view["token_prefix"] == agent.token[:10] and view["sessions"] == {}

    # before the agent runs, the call fails fast and queues nothing
    r = read(key, input={"url": PAGE}, run_as="a@acme.org")
    assert r.status_code == 503 and err(r)["code"] == "runner_offline" and job_count() == 0

    # `scraper0 agent run`: one empty claim is enough to be online
    assert loop.run_once(agent.client, browser) is None
    assert wait_status(acme, agent.id, "online", within_s=2)["last_seen_at"] is not None
    assert agent.client.me()["status"] == "online" and agent.client.me()["account"]["email"] == "a@acme.org"

    agent.start()
    r = read(key, input={"url": PAGE}, run_as="a@acme.org", timeout_s=20)
    assert r.status_code == 200, r.text
    d = r.json()["data"]
    assert set(d) == {"site_id", "action", "version", "output", "job_id", "run_as"}
    assert (d["site_id"], d["action"], d["version"], d["run_as"]) == (SITE, ACTION, 1, "a@acme.org")

    # content: the HTML the runner rendered and the call the page made
    out = d["output"]
    assert set(out) == {"html", "final_url", "requests", "opened", "dropped_responses"}
    assert out["html"] == HTML and "rendered on the runner" in out["html"]
    assert out["opened"] == [] and out["dropped_responses"] == 0
    [call] = out["requests"]
    assert (call["method"], call["url"], call["status"], call["content_type"], call["response"]) == \
        ("GET", "https://example.com/data.json", 200, "application/json", DATA_BODY)
    assert call["headers"] == {"accept": "application/json"}
    assert call["response_headers"] == {"content-type": "application/json"}
    assert {"cookie", "authorization"} <= set(call["secret_headers"])           # named as dropped, never sent

    # what the runner was asked to do: the URL that was queued, with the action's render options
    [rendered] = browser.calls
    assert (rendered["timeout_s"], rendered["block_resources"]) == (75, True)
    shown = urlsplit(rendered["url"])
    assert (shown.scheme, shown.hostname, shown.path, shown.query) == ("https", "example.com", "/pricing", "x=1")
    assert out["final_url"] == rendered["url"]

    # the normal job: kind, status, result shape, the runner block, no AI
    pub = key.get(f"/v1/jobs/{d['job_id']}").json()["data"]
    assert (pub["kind"], pub["status"], pub["error"], pub["error_code"]) == ("site_lookup", "succeeded", None, None)
    assert (pub["site_id"], pub["action"]) == (SITE, ACTION)
    assert pub["input"] == {"site_id": SITE, "action": ACTION, "version": 1, "data": {"url": rendered["url"]},
                            "run_as": "a@acme.org",
                            "local": {"type": "render", "options": {"timeout_s": 75, "block_resources": True}}}
    assert set(pub["result"]) <= {"data", "runner", "ai"} and pub["result"]["data"] == out
    block = pub["result"]["runner"]
    assert set(block) == {"runner_id", "agent_version", "duration_ms"}
    assert (block["runner_id"], block["agent_version"]) == (agent.id, __version__)
    assert isinstance(block["duration_ms"], int) and block["duration_ms"] >= 0
    assert not (pub["result"].get("ai") or {}).get("calls")
    assert pub["started_at"] and pub["finished_at"]
    assert acme.get(f"/v1/jobs/{d['job_id']}").json()["data"]["status"] == "succeeded"   # the dashboard sees it too
    assert d["job_id"] in [j["id"] for j in key.get("/v1/jobs").json()["data"]]
    with session_scope() as s:
        j, owner = s.get(Job, d["job_id"]), s.get(Runner, agent.id)
        assert (j.runner_id, j.runner_user_id, j.tenant_id, j.attempts) == (agent.id, owner.user_id, owner.tenant_id, 1)
        assert s.scalar(select(func.count()).select_from(AIUsage)) == 0
    assert world["zed_key"].get(f"/v1/jobs/{d['job_id']}").status_code == 404
    assert job_count() == 1

    # progress events, as the dashboard's job page streams them
    events = job_events(key, d["job_id"])
    kinds = [kind for kind, _ in events]
    assert "progress" in kinds and kinds[-1] == "done"
    assert any(data.get("message") == f"rendering {rendered['url']}" for kind, data in events if kind == "progress")
    assert events[-1][1]["status"] == "succeeded"

    # the runner stays online and not busy, and takes the next call
    view = wait_status(acme, agent.id, "online")
    assert view["busy"] is False
    again = read(key, input={"url": SITE_URL + "/about"}, run_as="a@acme.org", timeout_s=20)
    assert again.status_code == 200 and again.json()["data"]["job_id"] != d["job_id"]
    assert urlsplit(browser.calls[-1]["url"]).path == "/about" and job_count() == 2
    assert no_ai == []


def test_nothing_of_the_profiles_session_is_stored_or_returned(world, agents, no_ai):
    """The fake page's call carried a Cookie and an Authorization header and got a Set-Cookie back: none of the
    three, the runner token or the pairing code is in the answer, the job row or its events."""
    app, acme, key = world["app"], world["acme"], world["acme_key"]
    setup_action(acme)
    agent = agents(app, acme)
    wait_status(acme, agent.id, "online")
    r = read(key, input={"url": PAGE}, run_as="a@acme.org", timeout_s=20)
    assert r.status_code == 200, r.text
    job_id = r.json()["data"]["job_id"]
    [call] = r.json()["data"]["output"]["requests"]
    assert not header_names(call) & {"cookie", "authorization", "set-cookie", "proxy-authorization"}
    assert "raw_secret_values" not in call

    kept = stored(job_id)
    public = json.dumps([r.json(), key.get(f"/v1/jobs/{job_id}").json(), job_events(key, job_id),
                         acme.get("/v1/runners").json()])
    for text in (kept, public):
        for secret in SECRETS:
            assert secret not in text
        assert agent.token not in text and agent.code not in text
        assert agent.code.replace("-", "") not in text
    assert DATA_BODY in json.loads(kept)["result"]["data"]["requests"][0]["response"]     # the body itself is kept
    assert no_ai == []


def test_session_caller_defaults_to_their_own_runner_and_bad_calls_never_reach_it(world, agents):
    """"Render on my runner" in the dashboard sends no run_as. Refused calls queue nothing and open no page."""
    app, acme, key = world["app"], world["acme"], world["acme_key"]
    setup_action(acme)
    browser = FakeBrowser()
    agent = agents(app, acme, browser)
    wait_status(acme, agent.id, "online")

    r = read(acme, headers=H, input={"url": PAGE}, timeout_s=20)                  # the signed-in person
    assert r.status_code == 200, r.text
    assert r.json()["data"]["run_as"] == "a@acme.org" and r.json()["data"]["output"]["html"] == HTML
    assert len(browser.calls) == 1 and job_count() == 1

    for body, status, code in (
            ({"input": {"url": PAGE}}, 422, "invalid_input"),                                 # API key: no run_as
            ({"input": {"url": "https://evil.example.org/"}, "run_as": "a@acme.org"}, 422, "invalid_input"),
            ({"input": {"url": "http://127.0.0.1:8765/"}, "run_as": "a@acme.org"}, 422, "invalid_input"),
            ({"input": {"url": "ftp://example.com/x"}, "run_as": "a@acme.org"}, 422, "invalid_input"),
            ({"input": {}, "run_as": "a@acme.org"}, 422, "invalid_input"),
            ({"input": {"url": PAGE}, "run_as": "nobody@acme.org"}, 404, "runner_not_found")):
        r = read(key, **body)
        assert (r.status_code, err(r)["code"]) == (status, code), (body, r.text)
    r = read(key, action="nope", input={"url": PAGE}, run_as="a@acme.org")
    assert r.status_code == 404 and err(r)["code"] == "action_not_available"
    time.sleep(0.3)                                    # several polls of the agent: nothing arrives
    assert len(browser.calls) == 1 and job_count() == 1


def test_pairing_from_the_server_command(world, agents, monkeypatch, capsys):
    """`scraper0 create-runner-pairing <tenant> <email>`: what operators and the live smoke use instead of the
    dashboard. The person becomes a member, the printed code pairs the agent, and the read runs as them."""
    from scraper0 import bootstrap, cli
    from scraper0 import logging as s0_logging
    app, acme, key = world["app"], world["acme"], world["acme_key"]
    setup_action(acme)
    monkeypatch.setattr(bootstrap, "migrate", lambda: None)          # tests build the schema without alembic
    monkeypatch.setattr(s0_logging, "configure_logging", lambda *a, **k: None)
    capsys.readouterr()
    cli.main(["create-runner-pairing", "acme", "Asha@Acme.org", "--name", "Asha's MacBook"])
    printed = capsys.readouterr()
    codes = [line.strip() for line in printed.out.splitlines() if CODE_RE.match(line.strip())]
    assert len(codes) == 1, printed.out
    assert f"scraper0 agent pair {codes[0]}" in printed.err

    members = {m["email"]: m["role"] for m in acme.get("/v1/members").json()["data"]}
    assert members["asha@acme.org"] == "member" and members["a@acme.org"] == "admin"
    [row] = acme.get("/v1/runners").json()["data"]
    assert (row["status"], row["mine"], row["name"], row["account"]["email"]) == \
        ("pending", False, "Asha's MacBook", "asha@acme.org")

    browser = FakeBrowser()
    agent = Agent(app, codes[0], browser).start()
    try:
        assert agent.email == "asha@acme.org" and agent.id == row["id"]
        wait_status(acme, agent.id, "online")
        r = read(key, input={"url": PAGE}, run_as="asha@acme.org", timeout_s=20)
        assert r.status_code == 200, r.text
        assert r.json()["data"]["run_as"] == "asha@acme.org" and r.json()["data"]["output"]["html"] == HTML
        r = read(key, input={"url": PAGE}, run_as="a@acme.org")       # the admin has no runner of their own
        assert r.status_code == 404 and err(r)["code"] == "runner_not_found"
        assert len(browser.calls) == 1

        with pytest.raises(SystemExit) as e:                           # one live runner per person per tenant
            cli.main(["create-runner-pairing", "acme", "asha@acme.org"])
        assert "runner_exists" in str(e.value.code)
        with pytest.raises(AgentError) as used:                        # and the code was single use
            Agent(app, codes[0], FakeBrowser())
        assert (used.value.status, used.value.code) == (404, "pairing_code_invalid")
    finally:
        agent.stop()


def test_the_agent_cli_pairs_reports_status_and_learns_of_a_revoke(world, tmp_path, monkeypatch, capsys):
    """`scraper0 agent pair | status | unpair` against the real server: the config file is private, the status is
    the server's view, and a revoke from the dashboard makes `status` exit 2 (roadmap, user test step 9)."""
    app, acme = world["app"], world["acme"]
    home = tmp_path / "agent-home"
    monkeypatch.setattr(agent_cli, "HTTP_FACTORY", lambda: TestClient(app))
    assert agent_cli.main(["status", "--home", str(home)]) == 1                 # not paired yet
    code = pairing_code(acme)
    capsys.readouterr()
    assert agent_cli.main(["pair", code, "--server", SERVER, "--name", "CLI machine", "--home", str(home)]) == 0
    out = capsys.readouterr().out
    assert "a@acme.org" in out and "acme" in out and "scraper0 agent run" in out

    cfg = store.load(home)
    if os.name == "posix":
        assert stat.S_IMODE(store.config_path(home).stat().st_mode) == 0o600
        assert stat.S_IMODE(Path(home).stat().st_mode) == 0o700
    assert cfg["server_url"] == SERVER and cfg["token"].startswith("s0r_") and cfg["token"] not in out
    assert (cfg["tenant"]["slug"], cfg["account"]["email"], cfg["name"]) == ("acme", "a@acme.org", "CLI machine")
    assert runner_view(acme, cfg["runner_id"])["status"] == "offline"

    again = acme.post("/v1/runners", json={}, headers=H)                         # one live runner per person
    assert again.status_code == 409 and err(again)["code"] == "runner_exists"
    assert agent_cli.main(["pair", code, "--server", SERVER, "--home", str(home)]) == 1     # already paired here
    assert "already paired" in capsys.readouterr().err
    assert agent_cli.main(["status", "--home", str(home)]) == 0
    assert "offline" in capsys.readouterr().out                                  # `me` does not count as seen
    assert runner_view(acme, cfg["runner_id"])["status"] == "offline"

    assert acme.delete(f"/v1/runners/{cfg['runner_id']}", headers=H).status_code == 204
    assert agent_cli.main(["status", "--home", str(home)]) == 2
    assert "revoked" in capsys.readouterr().err
    assert agent_cli.main(["unpair", "--home", str(home)]) == 0                  # the server already forgot it
    assert store.load(home) is None and agent_cli.main(["status", "--home", str(home)]) == 1


# ------------------------------------------------------------------ fail fast: stopped runner

def test_a_stopped_runner_goes_offline_and_calls_fail_at_once_with_no_job(world, agents, settings, monkeypatch):
    app, acme, key = world["app"], world["acme"], world["acme_key"]
    monkeypatch.setattr(settings, "runner_online_window_s", 1)
    setup_action(acme)
    browser = FakeBrowser()
    agent = agents(app, acme, browser)
    wait_status(acme, agent.id, "online")
    r = read(key, input={"url": PAGE}, run_as="a@acme.org", timeout_s=20)
    assert r.status_code == 200, r.text
    time.sleep(1.3)                                    # longer than the window: polling alone keeps it online
    assert runner_view(acme, agent.id)["status"] == "online"

    agent.stop()                                       # Ctrl-C
    before = job_count()
    wait_status(acme, agent.id, "offline", within_s=5)
    t0 = time.monotonic()
    r = read(key, input={"url": PAGE}, run_as="a@acme.org", timeout_s=20)
    took = time.monotonic() - t0
    assert r.status_code == 503, r.text
    assert err(r)["code"] == "runner_offline" and "scraper0 agent run" in err(r)["message"]
    assert "job_id" not in err(r) and took < 1.0, took
    r = read(acme, headers=H, input={"url": PAGE})     # the dashboard's "Render on my runner" answers the same
    assert r.status_code == 503 and err(r)["code"] == "runner_offline"
    assert job_count() == before and len(browser.calls) == 1

    agent.start()                                      # started again: the same pairing, online, and it works
    wait_status(acme, agent.id, "online")
    r = read(key, input={"url": PAGE}, run_as="a@acme.org", timeout_s=20)
    assert r.status_code == 200, r.text
    assert len(browser.calls) == 2 and job_count() == before + 1


# ------------------------------------------------------------------ one tenant, one person

def test_only_the_named_persons_runner_gets_the_job(world, agents, settings, monkeypatch):
    """Three agents poll at once: the named person's, a colleague's in the same tenant, and another tenant's."""
    app, acme, key, zed, zed_key = (world[k] for k in ("app", "acme", "acme_key", "zed", "zed_key"))
    setup_action(acme)
    bob = member(app, acme, "b@acme.org")
    a_browser, b_browser, z_browser = FakeBrowser("<html>A</html>"), FakeBrowser("<html>B</html>"), \
        FakeBrowser("<html>Z</html>")
    a, b, z = agents(app, acme, a_browser), agents(app, bob, b_browser), agents(app, zed, z_browser)
    for owner, agent in ((acme, a), (acme, b), (zed, z)):
        wait_status(owner, agent.id, "online")
    assert {x["account"]["email"] for x in acme.get("/v1/runners").json()["data"]} == {"a@acme.org", "b@acme.org"}
    assert [x["account"]["email"] for x in zed.get("/v1/runners").json()["data"]] == ["a@zed.org"]
    assert [x["mine"] for x in bob.get("/v1/runners").json()["data"] if x["id"] == b.id] == [True]

    def served(email, caller=key):
        r = read(caller, input={"url": PAGE}, run_as=email, timeout_s=20)
        assert r.status_code == 200, r.text
        d = r.json()["data"]
        return d["output"]["html"], caller.get(f"/v1/jobs/{d['job_id']}").json()["data"]["result"]["runner"]["runner_id"], \
            d["job_id"]

    for _ in range(3):                                 # every time, not by luck of the poll order
        assert served("a@acme.org")[:2] == ("<html>A</html>", a.id)
        assert served("b@acme.org")[:2] == ("<html>B</html>", b.id)
    assert (len(a_browser.calls), len(b_browser.calls), len(z_browser.calls)) == (3, 3, 0)

    # another tenant: its key cannot name acme's person, and its own person's job is its own
    r = read(zed_key, input={"url": PAGE}, run_as="a@acme.org")
    assert r.status_code == 404 and err(r)["code"] == "runner_not_found"
    r = read(key, input={"url": PAGE}, run_as="a@zed.org")
    assert r.status_code == 404 and err(r)["code"] == "runner_not_found"
    html, runner_id, zed_job = served("a@zed.org", zed_key)
    assert (html, runner_id) == ("<html>Z</html>", z.id)
    assert key.get(f"/v1/jobs/{zed_job}").status_code == 404 and acme.get(f"/v1/jobs/{zed_job}").status_code == 404
    assert (len(a_browser.calls), len(b_browser.calls), len(z_browser.calls)) == (3, 3, 1)

    # the named person's agent has stopped (still inside the online window): the job waits for it alone, while
    # the colleague's and the other tenant's agents keep polling, then fails. Nobody else rendered it.
    monkeypatch.setattr(settings, "runner_claim_timeout_s", 1)
    a.stop()
    r = read(key, input={"url": PAGE}, run_as="a@acme.org", timeout_s=20)
    assert r.status_code == 503 and err(r)["code"] in runners.RUNNER_UNAVAILABLE, r.text
    # online by the window, yet it did not claim and runs nothing: it was most likely just stopped, so the answer is
    # runner_offline with the "did not pick up the job" message, not runner_busy (spec/local-runner.md A50)
    assert err(r)["code"] == "runner_offline" and err(r)["message"] == runners.NOT_PICKED_UP, r.text
    lost = key.get(f"/v1/jobs/{err(r)['job_id']}").json()["data"]
    assert (lost["status"], lost["error_code"], lost["error"]) == ("failed", "runner_offline", runners.NOT_PICKED_UP)
    assert lost["result"] is None
    time.sleep(0.3)
    assert (len(a_browser.calls), len(b_browser.calls), len(z_browser.calls)) == (3, 3, 1)
    assert b.alive() and z.alive() and b.error is None and z.error is None


# ------------------------------------------------------------------ failures and cancel

def test_a_runner_failure_is_action_failed_with_its_reason_and_the_agent_carries_on(world, agents):
    app, acme, key = world["app"], world["acme"], world["acme_key"]
    setup_action(acme)
    browser = FakeBrowser()
    agent = agents(app, acme, browser)
    wait_status(acme, agent.id, "online")

    browser.errors.append(RenderError("url_blocked", "the URL is not a public http(s) address as seen from this "
                                                     "machine", {"url": PAGE}))
    r = read(key, input={"url": PAGE}, run_as="a@acme.org", timeout_s=20)
    assert r.status_code == 422, r.text
    e = err(r)
    assert (e["code"], e["reason"]) == ("action_failed", "url_blocked") and "not a public" in e["message"]
    pub = key.get(f"/v1/jobs/{e['job_id']}").json()["data"]
    assert (pub["status"], pub["error_code"], pub["error"]) == ("failed", "url_blocked", e["message"])
    failure = pub["result"]["error"]
    assert (failure["code"], failure["step"], failure["evidence"]) == ("url_blocked", "goto", {"url": PAGE})
    assert pub["result"]["runner"]["runner_id"] == agent.id and "data" not in pub["result"]
    assert job_events(key, e["job_id"])[-1][1]["status"] == "failed"

    browser.errors.append(RuntimeError("the tab crashed"))             # anything unexpected: still an answer
    r = read(key, input={"url": PAGE}, run_as="a@acme.org", timeout_s=20)
    assert r.status_code == 422 and (err(r)["code"], err(r)["reason"]) == ("action_failed", "render_failed"), r.text
    assert "the tab crashed" in err(r)["message"]

    browser.html = "x" * 3_000_001                                     # over the 3 MB HTML cap
    r = read(key, input={"url": PAGE}, run_as="a@acme.org", timeout_s=20)
    assert r.status_code == 422 and (err(r)["code"], err(r)["reason"]) == ("action_failed", "result_too_large"), r.text
    assert key.get(f"/v1/jobs/{err(r)['job_id']}").json()["data"]["result"].get("data") is None

    browser.html = HTML                                                # and the agent is still serving
    assert agent.alive() and agent.error is None
    r = read(key, input={"url": PAGE}, run_as="a@acme.org", timeout_s=20)
    assert r.status_code == 200 and r.json()["data"]["output"]["html"] == HTML
    assert runner_view(acme, agent.id)["status"] == "online" and runner_view(acme, agent.id)["busy"] is False
    assert job_count() == 4


def test_cancel_while_the_page_renders_and_before_it_is_claimed(world, agents):
    app, acme, key = world["app"], world["acme"], world["acme_key"]
    setup_action(acme)
    gate = threading.Event()
    browser = FakeBrowser(gate=gate)
    agent = agents(app, acme, browser)
    wait_status(acme, agent.id, "online")

    # the caller stops waiting (202), then cancels while the runner is rendering
    r = read(key, input={"url": PAGE}, run_as="a@acme.org", timeout_s=0.2)
    assert r.status_code == 202, r.text
    job_id = r.json()["data"]["job_id"]
    assert r.json()["data"] == {"job_id": job_id}
    assert browser.entered.wait(5)
    running = key.get(f"/v1/jobs/{job_id}").json()["data"]
    assert running["status"] == "running" and running["progress"]["message"].startswith("rendering ")
    assert runner_view(acme, agent.id)["busy"] is True
    r = key.post(f"/v1/jobs/{job_id}/cancel")
    assert r.status_code == 200 and r.json()["data"]["status"] == "running"      # the runner has to stop it
    assert agent.cancel_seen.wait(5)                   # a heartbeat carried the cancel flag to the runner
    gate.set()
    done = wait_job(key, job_id, ("cancelled", "failed", "succeeded"))
    assert (done["status"], done["error_code"]) == ("cancelled", "cancelled"), done
    assert "data" not in (done["result"] or {})                                  # the page was not returned
    assert job_events(key, job_id)[-1][1]["status"] == "cancelled"
    wait_status(acme, agent.id, "online")
    assert runner_view(acme, agent.id)["busy"] is False

    # the runner is free again
    browser.gate = None
    r = read(key, input={"url": PAGE}, run_as="a@acme.org", timeout_s=20)
    assert r.status_code == 200, r.text
    assert len(browser.calls) == 2

    # cancelled while still queued (the agent is not polling): it ends at once and is never handed out
    agent.stop()
    r = read(key, input={"url": PAGE}, run_as="a@acme.org", timeout_s=0)
    assert r.status_code == 202, r.text
    queued = r.json()["data"]["job_id"]
    assert key.post(f"/v1/jobs/{queued}/cancel").json()["data"]["status"] == "cancelled"
    agent.start()
    time.sleep(0.3)
    assert len(browser.calls) == 2 and key.get(f"/v1/jobs/{queued}").json()["data"]["status"] == "cancelled"
    assert agent.alive() and agent.error is None


# ------------------------------------------------------------------ revoke

def test_revoke_stops_the_agent_loop(world, agents):
    app, acme, key = world["app"], world["acme"], world["acme_key"]
    setup_action(acme)
    browser = FakeBrowser()
    agent = agents(app, acme, browser)
    wait_status(acme, agent.id, "online")
    assert read(key, input={"url": PAGE}, run_as="a@acme.org", timeout_s=20).status_code == 200

    assert world["zed"].delete(f"/v1/runners/{agent.id}", headers=H).status_code == 404   # another tenant cannot
    assert agent.alive()
    assert acme.delete(f"/v1/runners/{agent.id}", headers=H).status_code == 204
    agent.join(5)                                      # its next claim is refused and the loop ends
    assert isinstance(agent.error, AgentAuthError), agent.error
    assert (agent.error.status, agent.error.code) == (401, "runner_revoked")
    assert runner_view(acme, agent.id) is None         # gone from the list
    with pytest.raises(AgentAuthError):
        agent.client.me()

    before = job_count()
    r = read(key, input={"url": PAGE}, run_as="a@acme.org")
    assert r.status_code == 404 and err(r)["code"] == "runner_not_found"
    assert job_count() == before and len(browser.calls) == 1

    # the person pairs again: a new runner, a new token, and calls work
    fresh = agents(app, acme, FakeBrowser("<html>paired again</html>"))
    assert fresh.id != agent.id and fresh.token != agent.token
    wait_status(acme, fresh.id, "online")
    r = read(key, input={"url": PAGE}, run_as="a@acme.org", timeout_s=20)
    assert r.status_code == 200 and r.json()["data"]["output"]["html"] == "<html>paired again</html>"


def test_revoke_while_a_job_runs_fails_it_as_runner_lost_and_drops_the_result(world, agents):
    app, acme, key = world["app"], world["acme"], world["acme_key"]
    setup_action(acme)
    gate = threading.Event()
    browser = FakeBrowser(gate=gate)
    agent = agents(app, acme, browser)
    wait_status(acme, agent.id, "online")

    answer = {}

    def call():
        answer["r"] = read(key, input={"url": PAGE}, run_as="a@acme.org", timeout_s=20)
    caller = threading.Thread(target=call, daemon=True)
    caller.start()
    assert browser.entered.wait(5)                     # the runner is rendering
    assert acme.delete(f"/v1/runners/{agent.id}", headers=H).status_code == 204
    caller.join(10)
    assert not caller.is_alive()
    r = answer["r"]
    assert r.status_code == 503 and err(r)["code"] == "runner_lost", r.text
    job_id = err(r)["job_id"]

    gate.set()                                         # the page finishes on the machine: too late
    agent.join(5)
    assert isinstance(agent.error, AgentAuthError) and agent.error.code == "runner_revoked"
    pub = key.get(f"/v1/jobs/{job_id}").json()["data"]
    assert (pub["status"], pub["error_code"]) == ("failed", "runner_lost")
    assert "data" not in (pub["result"] or {}) and HTML not in stored(job_id)


# ------------------------------------------------------------------ real browser (marker: browser)

@pytest.fixture
def demo_page():
    srv = demo.DemoServer(0).start()
    yield srv
    srv.stop()


def demo_host(srv) -> str:
    return f"127.0.0.1:{srv.server_address[1]}"


def assert_demo_output(out: dict, srv, visit: int) -> dict:
    """The demo page as the runner's Chromium rendered it: the marker, the data its script fetched and wrote into
    the DOM, and that one call captured with its body."""
    assert demo.DEMO_TEXT in out["html"] and '{"hello":"runner"}' in out["html"]
    assert f"visit {visit}" in out["html"]
    assert out["final_url"] == srv.url + "/" and out["opened"] == [] and out["dropped_responses"] == 0
    [call] = out["requests"]
    assert (call["method"], call["url"], call["status"]) == ("GET", srv.url + "/data.json", 200)
    assert call["response"] == json.dumps(demo.DEMO_DATA) and call["content_type"] == "application/json"
    assert not header_names(call) & {"cookie", "authorization", "set-cookie"}
    return call


@pytest.mark.browser
def test_browser_journey_with_the_agent_commands(world, demo_page, tmp_path, monkeypatch, capsys):
    """`scraper0 agent pair` then `scraper0 agent run --once --headless --allow-host 127.0.0.1:<port>` (the real
    commands, the real LocalBrowser, a temporary --home) serve a /v2 read of the demo page."""
    app, acme, key = world["app"], world["acme"], world["acme_key"]
    home = tmp_path / "agent-home"
    site_id = setup_action(acme, site_url=demo_page.url)
    assert site_id == f"127-0-0-1-{demo_page.server_address[1]}"
    monkeypatch.setattr(agent_cli, "HTTP_FACTORY", lambda: TestClient(app))
    assert agent_cli.main(["pair", pairing_code(acme), "--server", SERVER, "--home", str(home)]) == 0
    cfg = store.load(home)

    exit_code = {}

    def run():
        exit_code["rc"] = agent_cli.main(["run", "--once", "--headless", "--browser", "chromium", "--allow-host",
                                          demo_host(demo_page), "--home", str(home)])
    runner_thread = threading.Thread(target=run, name="e2e-agent-run", daemon=True)
    runner_thread.start()
    try:
        wait_status(acme, cfg["runner_id"], "online", within_s=60)     # Chromium starts, then the first claim
        r = read(key, site=site_id, input={"url": demo_page.url + "/"}, run_as="a@acme.org", timeout_s=60)
        assert r.status_code == 200, r.text
        d = r.json()["data"]
        assert_demo_output(d["output"], demo_page, visit=1)
        pub = key.get(f"/v1/jobs/{d['job_id']}").json()["data"]
        assert (pub["kind"], pub["status"], pub["error_code"]) == ("site_lookup", "succeeded", None)
        assert pub["result"]["runner"]["runner_id"] == cfg["runner_id"] and pub["result"]["data"] == d["output"]
        assert not (pub["result"].get("ai") or {}).get("calls")
    finally:
        runner_thread.join(60)                                         # --once: it exits after that one job
    assert not runner_thread.is_alive() and exit_code == {"rc": 0}
    log = capsys.readouterr().err
    assert "agent_started" in log and "agent_job_done" in log and f"--allow-host {demo_host(demo_page)}" in log
    assert cfg["token"] not in log
    # the profile lives under the temporary home, private, and nothing was written under the env default either
    assert (home / store.PROFILE_NAME).is_dir() and any((home / store.PROFILE_NAME).iterdir())
    if os.name == "posix":
        assert stat.S_IMODE((home / store.PROFILE_NAME).stat().st_mode) == 0o700
    assert not (tmp_path / "agent-home-env").exists()
    assert demo_page.data_cookies and len(demo_page.data_cookies) == 1


@pytest.mark.browser
def test_browser_profile_persists_and_its_cookie_never_reaches_scraper0(world, demo_page, agents, tmp_path):
    """Two reads through the real LocalBrowser: the second sees the cookie the first set (the dedicated profile
    persists), the browser did send it to the site, and no cookie is in what scraper0 received or stored."""
    app, acme, key = world["app"], world["acme"], world["acme_key"]
    site_id = setup_action(acme, site_url=demo_page.url)
    browser = LocalBrowser(tmp_path / "agent-home" / "chrome-profile", browser="chromium", headless=True,
                           allow_hosts=(demo_host(demo_page),))
    try:
        browser.start()
        agent = agents(app, acme, browser, heartbeat_s=0.5)
        wait_status(acme, agent.id, "online")
        jobs = []
        for visit in (1, 2):
            r = read(key, site=site_id, input={"url": demo_page.url + "/"}, run_as="a@acme.org", timeout_s=60)
            assert r.status_code == 200, r.text
            call = assert_demo_output(r.json()["data"]["output"], demo_page, visit)
            jobs.append((r.json()["data"]["job_id"], call))
        assert "s0_demo_visits=2" in demo_page.data_cookies[-1]        # the browser sent the profile's cookie…
        assert "cookie" in jobs[-1][1]["secret_headers"]               # …the runner dropped it, and says so
        for job_id, _ in jobs:
            kept = json.loads(stored(job_id))
            for c in kept["result"]["data"]["requests"]:
                assert not header_names(c) & {"cookie", "set-cookie", "authorization"}
            assert agent.token not in json.dumps(kept)
        assert agent.error is None and agent.alive()
    finally:
        browser.close()


@pytest.mark.browser
def test_browser_without_allow_host_refuses_the_local_page(world, demo_page, agents, tmp_path):
    """The SSRF guard is the runner's: nothing the server or the caller sends widens it. Without --allow-host the
    same render fails with url_blocked and the page is never requested."""
    app, acme, key = world["app"], world["acme"], world["acme_key"]
    site_id = setup_action(acme, site_url=demo_page.url)
    browser = LocalBrowser(tmp_path / "agent-home" / "chrome-profile", browser="chromium", headless=True)
    try:
        agent = agents(app, acme, browser, heartbeat_s=0.5)
        wait_status(acme, agent.id, "online")
        r = read(key, site=site_id, input={"url": demo_page.url + "/"}, run_as="a@acme.org", timeout_s=60)
        assert r.status_code == 422, r.text
        assert (err(r)["code"], err(r)["reason"]) == ("action_failed", "url_blocked")
        pub = key.get(f"/v1/jobs/{err(r)['job_id']}").json()["data"]
        assert (pub["status"], pub["error_code"]) == ("failed", "url_blocked")
        assert demo.DEMO_TEXT not in stored(err(r)["job_id"]) and demo_page.data_cookies == []
    finally:
        browser.close()
