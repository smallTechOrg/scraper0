"""Local calls through /v2 (spec/local-runner.md, slice B): the render action (create, lock, contract, export) and
reads of a local action with `run_as`, answered by a runner played over the runner protocol's HTTP endpoints from a
thread (pair → claim → complete or fail). Offline: no network, no browser."""
import json
import threading
from datetime import timedelta

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import func, select
from test_v2 import (H, PORTAL_SITE, app, everest, portal_code, read, settings, tenants, track)  # noqa: F401 - fixtures
from zer0_fake import sign_in

from scraper0.db import session as db_session
from scraper0.db.models import Base, Job, Runner, SiteAction, now
from scraper0.db.session import session_scope
from scraper0.services import recipe_export as rx
from scraper0.services import runners
from scraper0.services.sites import SiteError

SITE = "example-com"
URL = "https://example.com/pricing?x=1"
OPTIONS = {"timeout_s": 75, "block_resources": True}
RENDER = {"html": "<html><title>Example Domain</title><body>Example Domain</body></html>",
          "final_url": "https://example.com/pricing?x=1",
          "requests": [{"method": "GET", "url": "https://example.com/data.json", "headers": {"accept": "*/*"},
                        "body": None, "status": 200, "content_type": "application/json",
                        "response": "{\"hello\": \"runner\"}", "secret_headers": ["cookie"], "response_headers": {}}],
          "opened": [], "dropped_responses": 0}


# ------------------------------------------------------------------ fixtures / helpers

@pytest.fixture(autouse=True)
def fast(settings, monkeypatch):  # noqa: F811
    monkeypatch.setattr(runners, "CLAIM_RECHECK_S", 0.02)


class FakeRunner:
    """A paired runner played over HTTP: its owner's pairing code traded for a token, then claim/complete/fail."""
    def __init__(self, app, owner: TestClient):  # noqa: F811
        r = owner.post("/v1/runners", json={"name": "Test machine"}, headers=H)
        assert r.status_code == 201, r.text
        p = TestClient(app).post("/v1/runner/pair", json={"code": r.json()["data"]["pairing_code"], "name": "Test machine",
                                                          "platform": "test", "agent_version": "0.1.0", "protocol": 1})
        assert p.status_code == 201, p.text
        self.id, self.email = p.json()["data"]["runner_id"], p.json()["data"]["account"]["email"]
        self.http = TestClient(app, headers={"Authorization": f"Bearer {p.json()['data']['token']}"})
        self.jobs: list[dict] = []
        self.errors: list[BaseException] = []
        self._threads: list[threading.Thread] = []

    def claim(self, wait_s: float = 0):
        r = self.http.post("/v1/runner/claim", json={"wait_s": wait_s, "agent_version": "0.1.0", "protocol": 1})
        assert r.status_code == 200, r.text
        return r.json()["data"]["job"]

    def complete(self, job_id, result=RENDER):
        return self.http.post(f"/v1/runner/jobs/{job_id}/complete", json={"result": result, "duration_ms": 12})

    def fail(self, job_id, code, message, **more):
        return self.http.post(f"/v1/runner/jobs/{job_id}/fail",
                              json={"error": {"code": code, "message": message, **more}, "duration_ms": 7})

    def online(self):
        """One claim with nothing queued: marks the runner seen."""
        assert self.claim() is None
        return self

    def serve(self, then, wait_s: float = 10, gate: threading.Event | None = None):
        """In a thread: wait for the next job (long-poll), then `then(runner, job)`. → the thread."""
        def work():
            try:
                job = self.claim(wait_s)
                assert job is not None, "no job arrived"
                self.jobs.append(job)
                if gate is not None:
                    assert gate.wait(10)
                then(self, job)
            except BaseException as e:  # noqa: BLE001 - surfaced by join()
                self.errors.append(e)
        t = threading.Thread(target=work, daemon=True)
        t.start()
        self._threads.append(t)
        return t

    def join(self):
        for t in self._threads:
            t.join(15)
            assert not t.is_alive()
        assert not self.errors, self.errors


def ok(runner, job):
    assert runner.complete(job["id"]).status_code == 200


def setup_action(c, lock=True, site_url="https://example.com", name="render_page"):
    made = c.post("/v2/sites", json={"base_url": site_url}, headers=H)
    assert made.status_code in (200, 201), made.text
    site_id = made.json()["data"]["site_id"]
    r = c.post(f"/v2/sites/{site_id}/actions", json={"name": name, "implementation": "render"}, headers=H)
    assert r.status_code == 201, r.text
    if lock:
        assert c.post(f"/v2/sites/{site_id}/actions/{name}/versions/1/lock", headers=H).status_code == 200
    return r.json()["data"]


def post_json(c, path, body, headers=None):
    """POST a body as ASCII JSON, so a lone surrogate travels as its "\\ud800" escape, as an attacker would send it
    (the client's own `json=` cannot encode one)."""
    return c.post(path, content=json.dumps(body), headers={"Content-Type": "application/json", **(headers or {})})


def local_read(c, site=SITE, action="render_page", headers=None, **body):
    return post_json(c, f"/v2/sites/{site}/actions/{action}/read", body, headers)


def job_count() -> int:
    with session_scope() as s:
        return s.scalar(select(func.count()).select_from(Job))


def err(r):
    return r.json()["error"]


@pytest.fixture
def world(app, tenants):  # noqa: F811
    """acme has a locked render action and its admin a@acme.org has a paired, online runner."""
    setup_action(tenants["acme"])
    return {**tenants, "app": app, "runner": FakeRunner(app, tenants["acme"]).online()}


# ------------------------------------------------------------------ the render action

def test_create_lock_and_contract_of_a_render_action(app, tenants):  # noqa: F811
    acme, key = tenants["acme"], tenants["acme_key"]
    assert acme.post("/v2/sites", json={"base_url": "https://example.com"}, headers=H).status_code == 201
    made = acme.post(f"/v2/sites/{SITE}/actions", json={"name": "render_page", "implementation": "render"}, headers=H)
    assert made.status_code == 201, made.text
    a = made.json()["data"]
    assert (a["kind"], a["entity"], a["implementation"], a["run_on"], a["status"]) == \
        ("read", "page", "render", "local", "draft")
    assert a["locked_version"] is None and a["seed_urls"] == ["https://example.com"]
    assert a["input_schema"] == {"type": "object", "properties": {"url": {
        "type": "string", "format": "uri", "description": "a page on this site"}}, "required": ["url"]}
    out = a["output_schema"]["properties"]
    assert set(out) == {"html", "final_url", "requests", "opened", "dropped_responses"}
    assert "response_headers" in out["requests"]["items"]["properties"]
    with session_scope() as s:
        row = s.scalar(select(SiteAction).where(SiteAction.site_id == SITE, SiteAction.name == "render_page"))
        assert (row.mode, row.run_on, row.created_by_tenant is not None) == ("lookup", "local", True)

    [v] = acme.get(f"/v2/sites/{SITE}/actions/render_page/versions").json()["data"]
    assert v["version"] == 1 and v["status"] == "draft" and v["preview"] is None
    assert v["implementation_snapshot"] == {"implementation": "render", "render": OPTIONS}

    # explicit, matching kind and run_on are accepted; anything else is refused
    r = acme.post(f"/v2/sites/{SITE}/actions", headers=H,
                  json={"name": "render_two", "implementation": "render", "kind": "read", "run_on": "local"})
    assert r.status_code == 201 and r.json()["data"]["run_on"] == "local"
    for bad in ({"kind": "write"}, {"run_on": "cloud"}, {"run_on": True}, {"plan": {"mode": "lookup"}}):
        r = acme.post(f"/v2/sites/{SITE}/actions", json={"name": "render_bad", "implementation": "render", **bad},
                      headers=H)
        assert r.status_code == 422 and err(r)["code"] == "invalid_input", (bad, r.text)
    r = acme.post(f"/v2/sites/{SITE}/actions", json={"name": "learned_local", "run_on": "local"}, headers=H)
    assert r.status_code == 422 and err(r)["code"] == "invalid_input"       # only a render action is local (Phase 1)
    r = acme.post(f"/v2/sites/{SITE}/actions", json={"name": "render_page", "implementation": "render"}, headers=H)
    assert r.status_code == 409 and err(r)["code"] == "action_exists"
    r = acme.post("/v2/sites/nope-org/actions", json={"name": "render_page", "implementation": "render"}, headers=H)
    assert r.status_code == 404 and err(r)["code"] == "site_not_onboarded"
    assert key.post(f"/v2/sites/{SITE}/actions", json={"name": "x", "implementation": "render"}).status_code == 403

    # a draft cannot be called, and has no contract
    r = local_read(key, input={"url": URL}, run_as="a@acme.org")
    assert r.status_code == 404 and err(r)["code"] == "action_not_available"
    assert acme.get(f"/v2/sites/{SITE}/actions/render_page/contract").status_code == 404

    # learn, repair, refresh and plan versions do not apply to it
    for path, body in (("learn", None), ("repair", None), ("versions", {"plan": {}})):
        r = acme.post(f"/v2/sites/{SITE}/actions/render_page/{path}", json=body, headers=H)
        assert r.status_code == 422 and err(r)["code"] == "invalid_input", (path, r.text)
    assert job_count() == 0

    lock = acme.post(f"/v2/sites/{SITE}/actions/render_page/versions/1/lock", headers=H)     # no preview needed
    assert lock.status_code == 200, lock.text
    c = acme.get(f"/v2/sites/{SITE}/actions/render_page/contract").json()["data"]
    assert c == lock.json()["data"]
    assert (c["kind"], c["version"], c["run_on"]) == ("read", 1, "local")
    assert c["endpoint"].endswith(f"/v2/sites/{SITE}/actions/render_page/read")
    assert '"run_as": "<member email>"' in c["curl"] and '"url": "https://example.com/"' in c["curl"]
    assert "Idempotency-Key" not in c["curl"]
    a = acme.get(f"/v2/sites/{SITE}/actions/render_page").json()["data"]
    assert (a["status"], a["locked_version"], a["run_on"]) == ("locked", 1, "local")
    r = acme.post(f"/v2/sites/{SITE}/actions/render_page/refresh", headers=H)             # only list actions refresh
    assert r.status_code == 422 and err(r)["code"] == "invalid_input" and job_count() == 0
    r = acme.post("/v1/sources", json={"name": "s", "site_id": SITE, "action": "render_page"}, headers=H)   # schedules
    assert r.status_code == 422 and err(r)["code"] == "invalid_input"

    # the site summary marks it local (what /app/runners lists); the site view carries run_on on every action
    summary = {s["site_id"]: s for s in acme.get("/v2/sites").json()["data"]}
    assert {"name": "render_page", "kind": "read", "mode": "lookup", "status": "locked", "run_on": "local"} \
        in summary[SITE]["actions"]
    assert all("run_on" in x for site in summary.values() for x in site["actions"])     # on every entry
    assert summary["teameverest-ngo"]["actions"] == [
        {"name": "fetch_events", "kind": "read", "mode": "list", "status": "locked", "run_on": "cloud"}]
    full = acme.get(f"/v2/sites/{SITE}").json()["data"]["actions"]
    assert {x["name"]: x["run_on"] for x in full} == {"render_page": "local", "render_two": "local"}
    cloud = acme.get("/v2/sites/teameverest-ngo/actions/fetch_events").json()["data"]
    assert cloud["run_on"] == "cloud"
    assert acme.get("/v2/sites/teameverest-ngo/actions/fetch_events/contract").json()["data"]["run_on"] == "cloud"
    assert "run_as" not in acme.get("/v2/sites/teameverest-ngo/actions/fetch_events/contract").json()["data"]["curl"]


# ------------------------------------------------------------------ a local read

def test_read_is_rendered_by_the_named_persons_runner(world):
    key, runner = world["acme_key"], world["runner"]
    runner.serve(ok)
    r = local_read(key, input={"url": URL}, run_as="A@Acme.ORG ", timeout_s=20)       # compared lower-cased
    runner.join()
    assert r.status_code == 200, r.text
    d = r.json()["data"]
    assert set(d) == {"site_id", "action", "version", "output", "job_id", "run_as"}
    assert (d["site_id"], d["action"], d["version"], d["run_as"]) == (SITE, "render_page", 1, "a@acme.org")
    assert d["output"] == RENDER

    # what the runner was handed: the URL and the render options, nothing else
    [job] = runner.jobs
    assert job == {"id": d["job_id"], "kind": "site_lookup", "type": "render", "site_id": SITE, "action": "render_page",
                   "version": 1, "input": {"url": URL}, "options": OPTIONS, "deadline_s": 120}

    with session_scope() as s:
        j = s.get(Job, d["job_id"])
        owner = s.get(Runner, runner.id)
        assert j.input == {"site_id": SITE, "action": "render_page", "version": 1, "data": {"url": URL},
                           "run_as": "a@acme.org", "local": {"type": "render", "options": OPTIONS}}
        assert (j.kind, j.status, j.tenant_id, j.runner_user_id, j.runner_id) == \
            ("site_lookup", "succeeded", owner.tenant_id, owner.user_id, runner.id)
        assert j.claim_deadline_at is not None and j.error_code is None and j.attempts == 1

    # the normal job: visible to the tenant, with the runner block and no AI use
    pub = key.get(f"/v1/jobs/{d['job_id']}").json()["data"]
    assert pub["status"] == "succeeded" and pub["error_code"] is None and pub["action"] == "render_page"
    assert pub["result"]["data"] == RENDER
    assert pub["result"]["runner"] == {"runner_id": runner.id, "agent_version": "0.1.0", "duration_ms": 12}
    assert not (pub["result"].get("ai") or {}).get("calls")                     # zero LLM calls on the run path
    assert job_count() == 1


def test_two_reads_in_a_row_reuse_the_runner(world):
    key, runner = world["acme_key"], world["runner"]
    ids = []
    for _ in range(2):
        runner.serve(ok)
        r = local_read(key, input={"url": URL}, run_as="a@acme.org", timeout_s=20)
        runner.join()
        assert r.status_code == 200, r.text
        ids.append(r.json()["data"]["job_id"])
    assert len(set(ids)) == 2 and job_count() == 2


def test_timeout_answers_202_then_the_job_has_the_result(world):
    key, runner = world["acme_key"], world["runner"]
    gate = threading.Event()
    runner.serve(ok, gate=gate)
    r = local_read(key, input={"url": URL}, run_as="a@acme.org", timeout_s=0.3)
    assert r.status_code == 202, r.text
    job_id = r.json()["data"]["job_id"]
    assert r.json()["data"] == {"job_id": job_id}
    assert key.get(f"/v1/jobs/{job_id}").json()["data"]["status"] in ("queued", "running")
    gate.set()
    runner.join()
    pub = key.get(f"/v1/jobs/{job_id}").json()["data"]
    assert pub["status"] == "succeeded" and pub["result"]["data"]["html"] == RENDER["html"]


def test_run_as_defaults_to_the_signed_in_person_and_is_required_for_an_api_key(world):
    acme, key, runner = world["acme"], world["acme_key"], world["runner"]
    before = job_count()
    r = local_read(key, input={"url": URL})                                    # API key, no run_as
    assert r.status_code == 422 and err(r)["code"] == "invalid_input" and "run_as" in err(r)["message"]
    for bad in (7, ["a@acme.org"], "", "   "):
        r = local_read(key, input={"url": URL}, run_as=bad)
        assert r.status_code == 422 and err(r)["code"] == "invalid_input", bad
    assert job_count() == before

    runner.serve(ok)
    r = local_read(acme, headers=H, input={"url": URL}, timeout_s=20)          # dashboard: the signed-in person
    runner.join()
    assert r.status_code == 200, r.text
    assert r.json()["data"]["run_as"] == "a@acme.org" and r.json()["data"]["output"]["final_url"] == RENDER["final_url"]

    # a signed-in person may name someone else: a member without a runner has none to find
    assert acme.post("/v1/members", json={"email": "b@acme.org", "role": "member"}, headers=H).status_code == 201
    r = local_read(acme, headers=H, input={"url": URL}, run_as="b@acme.org")
    assert r.status_code == 404 and err(r)["code"] == "runner_not_found"


def test_run_as_is_ignored_on_cloud_actions(app, tenants, track, everest):  # noqa: F811
    """Existing lookups and list reads answer exactly as before, with or without run_as."""
    key = tenants["acme_key"]
    want = {"site_id": PORTAL_SITE, "action": "track", "version": 1,
            "output": {"status": "OPEN", "meta_data": {"id": "21025835"}}}
    plain = read(key, site=PORTAL_SITE, action="track", input={"tracking_id": "21025835"})
    assert plain.status_code == 200 and plain.json()["data"] == want
    named = read(key, site=PORTAL_SITE, action="track", input={"tracking_id": "21025835"}, run_as="nobody@nowhere.org")
    assert named.status_code == 200 and named.json()["data"] == want            # no job_id / run_as keys added
    r = read(key, site=PORTAL_SITE, action="track", input={"tracking_id": "21025835"}, run_as=42)
    assert r.status_code == 422 and err(r)["code"] == "invalid_input"           # only its type is checked
    r = read(key, site=PORTAL_SITE, action="track", input={"tracking_id": "0"})
    assert r.status_code == 422 and err(r)["code"] == "action_failed"
    assert "reason" not in err(r) and "job_id" not in err(r)
    with session_scope() as s:
        assert all(j.runner_user_id is None and j.claim_deadline_at is None for j in s.scalars(select(Job)))

    d = read(key).json()["data"]                                                # a list read
    assert [i["data"]["name"] for i in d["items"]] == ["Dawn Walk", "Lake Cleanup", "Tree Planting"]
    assert d["complete"] and everest.calls == 1
    d2 = read(key, run_as="nobody@nowhere.org").json()["data"]
    assert d2["items"] == d["items"] and everest.calls == 1 and set(d2) == set(d)


REJECTED_URLS = [
    # a browser reads "\" as "/": each of these would open evil.org
    "https://evil.org\\@example.com/", "https:\\\\evil.org/", "https://example.com\\.evil.org/",
    "https://example.com/a\\b", "https:\\\\example.com/",
    # userinfo: never accepted, whichever side the real host is on
    "https://user@example.com/x", "https://user:pw@example.com/x", "https://@example.com/",
    "https://example.com@evil.org/", "https://example.com:80@evil.org/", "https://example.com%2f@evil.org/",
    # ports: not a number, out of range, empty, or not the site's
    "https://example.com:abc/", "https://example.com:99999/", "https://example.com:0/", "https://example.com:/",
    "https://example.com:-1/", "https://example.com:+443/", "https://example.com:８０/", "https://example.com:123456/",
    "https://example.com:8443/", "http://example.com:443/", "https://example.com:80/", "http://127.0.0.1:8080/",
    # a scheme downgrade: the site is https, so http would send the profile's non-Secure cookies in clear text
    "http://example.com/", "http://www.example.com/a", "http://example.com:80/x", "HTTP://example.com/pricing?x=1",
    # another host: subdomains, look-alikes, the site_id itself, a trailing dot
    "https://evil.example.org/", "https://example.com.evil.org/", "https://app.example.com/",
    "https://www.www.example.com/", "https://wwwexample.com/", "https://example.com./", "https://example-com/",
    "https://example.org/", "https://exam%70le.com/", "https://[::1]/", "https://[example.com]/",
    "https://ex\u0430mple.com/",                 # Cyrillic а
    # whitespace and control characters, anywhere
    "https://exam\tple.com/", "https://example.com/\n", "https://example.com/a b", " https://example.com/",
    "https://example.com/ ", "\thttps://example.com/", "ht\ntps://example.com/", "https://example.com/\x00",
    "https://example.com/\x7f", "https://example.com/\u00a0x", "https://example.com/\u2028x",
    # a lone surrogate (JSON "\\ud800"): it cannot be encoded, so it must never reach a job
    "https://example.com/\ud800", "https://example.com/a?x=\udfff", "https://example.com/\udc00#f",
    "https://\ud800.example.com/", "https://example.com/#\ud83d",
    # longer than 8192 characters
    "https://example.com/" + "a" * 8173, "https://example.com/?q=" + "a" * 9000, "a" * 100_000,
    # not an http(s) URL with a host
    "javascript:alert(1)", "javascript://example.com/%0aalert(1)", "file:///etc/passwd", "file://example.com/x",
    "ftp://example.com/x", "data:text/html,hi", "//example.com/", "example.com/pricing", "https://", "https:///x",
    "https:/example.com/", "https:example.com", "https://?x=1", "http://#a", "",
    # not a string
    None, 7, True, ["https://example.com/"], {"url": "https://example.com/"},
]

ACCEPTED_URLS = [                       # (sent, queued): the canonical form is what reaches the runner
    ("https://example.com/pricing?x=1", "https://example.com/pricing?x=1"),
    ("https://www.example.com/pricing?x=1&y=a%20b", "https://www.example.com/pricing?x=1&y=a%20b"),
    ("https://EXAMPLE.com", "https://example.com/"),
    ("HTTPS://WWW.Example.COM/Path/Kept?Q=Kept", "https://www.example.com/Path/Kept?Q=Kept"),
    ("https://example.com/a/b#section", "https://example.com/a/b"),
    ("https://example.com/a?x=1#frag?not=query", "https://example.com/a?x=1"),
    ("https://example.com#top", "https://example.com/"),
    ("https://example.com?x=1", "https://example.com/?x=1"),
    ("https://example.com/a?", "https://example.com/a"),
    ("https://example.com:443/x", "https://example.com/x"),
    ("https://example.com/" + "a" * 8172, "https://example.com/" + "a" * 8172),       # 8192 characters: the cap
    ("https://example.com/\U0001f600", "https://example.com/\U0001f600"),            # a full pair is valid text
    ("https://example.com:00443/x", "https://example.com/x"),
    ("https://example.com/redirect?to=https://evil.org/@x", "https://example.com/redirect?to=https://evil.org/@x"),
    ("https://ｅｘａｍｐｌｅ.com/x", "https://example.com/x"),     # full-width letters: a browser reads the same host
]


def test_url_must_be_an_http_page_of_the_actions_site(world):
    key, runner = world["acme_key"], world["runner"]
    before = job_count()
    for bad in REJECTED_URLS:
        r = local_read(key, input={"url": bad}, run_as="a@acme.org")
        assert r.status_code == 422 and err(r)["code"] == "invalid_input", (bad, r.status_code, r.text)
        assert "job_id" not in err(r)
        assert job_count() == before, bad
    for body in ({}, {"input": "https://example.com/"}, {"input": {}}, {"input": {"link": URL}}):
        r = local_read(key, run_as="a@acme.org", **body)
        assert r.status_code == 422 and err(r)["code"] == "invalid_input", body
    r = local_read(key, input={"url": URL}, run_as="a@acme.org", timeout_s=301)
    assert r.status_code == 422 and err(r)["code"] == "invalid_input"
    assert job_count() == before and runner.claim() is None                   # nothing was queued


def test_the_canonical_url_is_what_is_queued(world):
    key, runner = world["acme_key"], world["runner"]
    for sent, queued in ACCEPTED_URLS:
        runner.serve(ok)
        r = local_read(key, input={"url": sent}, run_as="a@acme.org", timeout_s=20)
        runner.join()
        assert r.status_code == 200, (sent, r.text)
        assert runner.jobs[-1]["input"] == {"url": queued}, sent
        with session_scope() as s:
            assert s.get(Job, r.json()["data"]["job_id"]).input["data"] == {"url": queued}, sent
    assert job_count() == len(ACCEPTED_URLS)


def test_a_lone_surrogate_sent_as_a_json_escape_is_refused_with_no_job(world):
    """`{"input": {"url": "https://example.com/\\ud800"}}` once passed, was queued, and then broke the runner's claim
    (500 after the job was marked running: a wedged job and an occupied runner)."""
    key, runner = world["acme_key"], world["runner"]
    before = job_count()
    for raw in (rb'{"input": {"url": "https://example.com/\ud800"}, "run_as": "a@acme.org"}',
                rb'{"input": {"url": "https://example.com/a?x=\udfff"}, "run_as": "a@acme.org"}',
                rb'{"input": {"url": "https://example.com/\ude00\ud83d"}, "run_as": "a@acme.org"}'):
        r = key.post(f"/v2/sites/{SITE}/actions/render_page/read", content=raw,
                     headers={"Content-Type": "application/json"})
        assert r.status_code == 422 and err(r)["code"] == "invalid_input", (raw, r.status_code, r.text)
        assert "job_id" not in err(r) and job_count() == before, raw
    assert runner.claim() is None                                             # the runner is free: nothing was queued
    runner.serve(ok)                                                          # and it still serves the next read
    r = local_read(key, input={"url": URL}, run_as="a@acme.org", timeout_s=20)
    runner.join()
    assert r.status_code == 200 and runner.jobs[-1]["input"] == {"url": URL}


def test_a_run_as_that_is_not_valid_text_or_is_too_long_is_refused_with_no_job(world):
    """`"run_as": "a\\ud800@acme.org"` once reached the user lookup and broke at the database bind (500)."""
    key, runner = world["acme_key"], world["runner"]
    before = job_count()
    for raw in (rb'{"input": {"url": "https://example.com/"}, "run_as": "a\ud800@acme.org"}',
                rb'{"input": {"url": "https://example.com/"}, "run_as": "\udfff"}',
                json.dumps({"input": {"url": URL}, "run_as": "a" * 312 + "@acme.org"}).encode()):      # 321 characters
        r = key.post(f"/v2/sites/{SITE}/actions/render_page/read", content=raw,
                     headers={"Content-Type": "application/json"})
        assert r.status_code == 422 and err(r)["code"] == "invalid_input", (raw[:80], r.status_code, r.text)
        assert "run_as" in err(r)["message"] and "job_id" not in err(r) and job_count() == before, raw[:80]
    # the service function itself never binds such a value: it is simply nobody's email
    with session_scope() as s:
        tenant_id = s.scalar(select(Runner.tenant_id).limit(1))
    for bad in ("a\ud800@acme.org", "a" * 312 + "@acme.org"):
        with pytest.raises(SiteError) as e:
            runners.resolve_account(tenant_id, bad)
        assert (e.value.status, e.value.code) == (404, "runner_not_found")
    assert runner.claim() is None                                             # nothing was queued
    runner.serve(ok)                                                          # and the next valid read is served
    r = local_read(key, input={"url": URL}, run_as="a@acme.org", timeout_s=20)
    runner.join()
    assert r.status_code == 200 and r.json()["data"]["run_as"] == "a@acme.org"


def test_an_http_site_accepts_https_but_an_https_site_never_http(app, tenants):  # noqa: F811
    """Upgrade allowed, downgrade never (default ports)."""
    acme, key = tenants["acme"], tenants["acme_key"]
    assert setup_action(acme, site_url="http://plain.example.org")["site_id"] == "plain-example-org"
    assert setup_action(acme, site_url="https://example.com")["site_id"] == SITE
    runner = FakeRunner(app, acme).online()
    before = job_count()
    for site, bad in ((SITE, "http://example.com/"), (SITE, "http://www.example.com/"),
                      (SITE, "http://example.com:80/"), (SITE, "http://example.com:443/"),
                      ("plain-example-org", "http://plain.example.org:443/"),
                      ("plain-example-org", "https://plain.example.org:80/"),
                      ("plain-example-org", "http://plain.example.org:8080/"),
                      ("plain-example-org", "https://plain.example.org:8443/")):
        r = local_read(key, site=site, input={"url": bad}, run_as="a@acme.org")
        assert r.status_code == 422 and err(r)["code"] == "invalid_input", (bad, r.text)
    assert "must use https" in err(local_read(key, input={"url": "http://example.com/"}, run_as="a@acme.org"))["message"]
    assert job_count() == before and runner.claim() is None
    for sent, queued in (("http://plain.example.org/a", "http://plain.example.org/a"),
                         ("http://www.plain.example.org:80/a", "http://www.plain.example.org/a"),
                         ("https://plain.example.org/a?x=1", "https://plain.example.org/a?x=1"),
                         ("https://www.plain.example.org:443", "https://www.plain.example.org/")):
        runner.serve(ok)
        r = local_read(key, site="plain-example-org", input={"url": sent}, run_as="a@acme.org", timeout_s=20)
        runner.join()
        assert r.status_code == 200, (sent, r.text)
        assert runner.jobs[-1]["input"] == {"url": queued}, sent


def test_a_site_with_a_written_port_needs_its_scheme_and_port(app, tenants):  # noqa: F811
    """No upgrade when the base_url names a port: scheme and port must both be the site's."""
    acme, key = tenants["acme"], tenants["acme_key"]
    site = setup_action(acme, site_url="http://plain.example.org:8080")["site_id"]
    runner = FakeRunner(app, acme).online()
    before = job_count()
    for bad in ("https://plain.example.org:8080/", "https://plain.example.org/", "http://plain.example.org/",
                "http://plain.example.org:8081/"):
        r = local_read(key, site=site, input={"url": bad}, run_as="a@acme.org")
        assert r.status_code == 422 and err(r)["code"] == "invalid_input", (bad, r.text)
    assert job_count() == before and runner.claim() is None
    runner.serve(ok)
    r = local_read(key, site=site, input={"url": "http://www.plain.example.org:8080/x"}, run_as="a@acme.org",
                   timeout_s=20)
    runner.join()
    assert r.status_code == 200 and runner.jobs[-1]["input"] == {"url": "http://www.plain.example.org:8080/x"}


def test_www_is_dropped_only_when_a_dotted_host_remains(app, tenants):  # noqa: F811
    """https://www.com is its own site: it must not also be `com`."""
    from scraper0.services.sites import parse_base_url, same_site_url
    assert parse_base_url("https://www.com") == ("www-com", "https://www.com", "www.com")
    assert parse_base_url("https://www.example.com")[0] == SITE               # unchanged for a real host
    for bad in ("https://com/", "https://www/", "https://example.com/"):
        with pytest.raises(ValueError, match="another host"):
            same_site_url(bad, "https://www.com")
    with pytest.raises(ValueError, match="another host"):
        same_site_url("https://www.com/", "https://com")
    with pytest.raises(ValueError, match="another host"):
        same_site_url("https://localhost/", "https://www.localhost")
    assert same_site_url("https://WWW.com/x", "https://www.com") == "https://www.com/x"
    acme, key = tenants["acme"], tenants["acme_key"]
    site = setup_action(acme, site_url="https://www.com")["site_id"]
    assert site == "www-com"
    runner = FakeRunner(app, acme).online()
    before = job_count()
    r = local_read(key, site=site, input={"url": "https://com/"}, run_as="a@acme.org")
    assert r.status_code == 422 and err(r)["code"] == "invalid_input", r.text
    assert job_count() == before and runner.claim() is None
    runner.serve(ok)
    r = local_read(key, site=site, input={"url": "https://www.com/x"}, run_as="a@acme.org", timeout_s=20)
    runner.join()
    assert r.status_code == 200 and runner.jobs[-1]["input"] == {"url": "https://www.com/x"}


def test_the_site_is_its_base_url_not_its_site_id(app, tenants):  # noqa: F811
    """site_id turns dots into dashes, so it cannot tell foo-bar.com from foo.bar.com: the host and port of the
    site's base_url decide."""
    acme, key = tenants["acme"], tenants["acme_key"]
    assert setup_action(acme, site_url="https://foo-bar.com")["site_id"] == "foo-bar-com"
    runner = FakeRunner(app, acme).online()
    before = job_count()
    for bad in ("https://foo.bar.com/", "https://foo-bar-com/", "https://foo.bar-com/", "https://bar.com/",
                "https://foo-bar.com:8765/"):
        r = local_read(key, site="foo-bar-com", input={"url": bad}, run_as="a@acme.org")
        assert r.status_code == 422 and err(r)["code"] == "invalid_input", (bad, r.text)
    assert job_count() == before and runner.claim() is None
    runner.serve(ok)
    r = local_read(key, site="foo-bar-com", input={"url": "https://www.foo-bar.com/x"}, run_as="a@acme.org",
                   timeout_s=20)
    runner.join()
    assert r.status_code == 200 and runner.jobs[-1]["input"] == {"url": "https://www.foo-bar.com/x"}


def test_a_site_on_its_own_port_accepts_only_that_host_and_port(app, tenants):  # noqa: F811
    """The demo page case: http://127.0.0.1:8765."""
    acme, key = tenants["acme"], tenants["acme_key"]
    site = setup_action(acme, site_url="http://127.0.0.1:8765")["site_id"]
    assert site == "127-0-0-1-8765"
    runner = FakeRunner(app, acme).online()
    before = job_count()
    for bad in ("http://127.0.0.1/", "http://127.0.0.1:80/", "http://127.0.0.1:8766/", "https://127.0.0.1/",
                "https://127.0.0.1:8765/",
                "http://127.0.0.2:8765/", "http://localhost:8765/", "http://127.0.0.1:8765@evil.org/",
                "http://evil.org\\@127.0.0.1:8765/", "http://127.1:8765/", "http://2130706433:8765/",
                "http://0x7f.0.0.1:8765/", "http://127.0.0.1:87650/", "http://127-0-0-1-8765/",
                "https://example.com/"):
        r = local_read(key, site=site, input={"url": bad}, run_as="a@acme.org")
        assert r.status_code == 422 and err(r)["code"] == "invalid_input", (bad, r.text)
    assert job_count() == before and runner.claim() is None
    for sent, queued in (("http://127.0.0.1:8765", "http://127.0.0.1:8765/"),
                         ("http://127.0.0.1:8765/page?a=1#x", "http://127.0.0.1:8765/page?a=1"),
                         ("http://127.0.0.1:08765/data.json", "http://127.0.0.1:8765/data.json")):
        runner.serve(ok)
        r = local_read(key, site=site, input={"url": sent}, run_as="a@acme.org", timeout_s=20)
        runner.join()
        assert r.status_code == 200, (sent, r.text)
        assert runner.jobs[-1]["input"] == {"url": queued}


def test_a_base_url_with_a_bad_port_is_refused(app, tenants):  # noqa: F811
    acme = tenants["acme"]
    assert acme.post("/v2/sites", json={"base_url": "https://example.com"}, headers=H).status_code == 201
    with session_scope() as s:
        from scraper0.db.models import Site
        before = s.scalar(select(func.count()).select_from(Site))
    for bad in ("https://example.com:abc", "https://example.com:99999/", "https://example.com:-1",
                "http://[::1", "https://example.com:80:80/"):
        r = acme.post("/v2/sites", json={"base_url": bad}, headers=H)
        assert r.status_code == 422 and err(r)["code"] == "invalid_input", (bad, r.status_code, r.text)
    for raw in (rb'{"base_url": "https://\ud800.com"}', rb'{"base_url": "https://example.net/\udfff"}',
                b'{"base_url": "https://example.net/' + b"a" * 9000 + b'"}'):
        r = acme.post("/v2/sites", content=raw, headers={**H, "Content-Type": "application/json"})
        assert r.status_code == 422 and err(r)["code"] == "invalid_input", (raw[:60], r.status_code, r.text)
    r = post_json(acme, f"/v2/sites/{SITE}/actions", {"name": "learn_it", "seed_urls": ["https://example.com/\ud800"]}, H)
    assert r.status_code == 422 and err(r)["code"] == "invalid_input", r.text  # a seed URL too: never a 500
    with session_scope() as s:
        assert s.scalar(select(func.count()).select_from(Site)) == before
    r = acme.post("/v2/sites", json={"base_url": "http://127.0.0.1:8765/"}, headers=H)     # a valid port still works
    assert r.status_code == 201 and r.json()["data"]["base_url"] == "http://127.0.0.1:8765"


def test_a_locked_version_with_invalid_render_options_fails_loudly(world):
    """Never a silent fall-back to the default options."""
    from scraper0.db.models import ActionVersion
    key, runner = world["acme_key"], world["runner"]
    before = job_count()
    with session_scope() as s:
        a = s.scalar(select(SiteAction).where(SiteAction.site_id == SITE, SiteAction.name == "render_page"))
        v = s.scalar(select(ActionVersion).where(ActionVersion.action_id == a.id, ActionVersion.version == 1))
        v.implementation_snapshot = {"implementation": "render", "render": {"timeout_s": "long"}}
    r = local_read(key, input={"url": URL}, run_as="a@acme.org")
    assert r.status_code == 422, r.text
    assert (err(r)["code"], err(r)["reason"]) == ("action_failed", "invalid_render_options")
    assert "render options" in err(r)["message"] and "timeout_s" in err(r)["message"]
    assert job_count() == before and runner.claim() is None


# ------------------------------------------------------------------ fail fast

def test_runner_not_found(world):
    app, acme, key = world["app"], world["acme"], world["acme_key"]  # noqa: F811
    before = job_count()
    assert acme.post("/v1/members", json={"email": "b@acme.org", "role": "member"}, headers=H).status_code == 201
    b = sign_in(app, "b@acme.org", "editor")
    assert b.post("/v1/runners", json={}, headers=H).status_code == 201           # a pairing code, never used
    for who in ("stranger@nowhere.org",      # not a person here
                "b@acme.org",                # a member whose runner is still pending
                "a@zed.org"):                # another tenant's person
        r = local_read(key, input={"url": URL}, run_as=who)
        assert r.status_code == 404 and err(r)["code"] == "runner_not_found", (who, r.text)
        assert "job_id" not in err(r)
    FakeRunner(app, world["zed"]).online()                                        # zed's person has a runner in zed
    r = local_read(key, input={"url": URL}, run_as="a@zed.org")
    assert r.status_code == 404 and err(r)["code"] == "runner_not_found"
    r = local_read(world["zed_key"], input={"url": URL}, run_as="a@acme.org")     # and acme's has none in zed
    assert r.status_code == 404 and err(r)["code"] == "runner_not_found"
    assert job_count() == before

    assert acme.delete(f"/v1/runners/{world['runner'].id}", headers=H).status_code == 204     # revoked
    r = local_read(key, input={"url": URL}, run_as="a@acme.org")
    assert r.status_code == 404 and err(r)["code"] == "runner_not_found" and job_count() == before


def test_runner_offline_is_refused_at_once_with_no_job(app, tenants):  # noqa: F811
    setup_action(tenants["acme"])
    runner = FakeRunner(app, tenants["acme"])                  # paired, never seen: offline until its first claim
    before = job_count()
    r = local_read(tenants["acme_key"], input={"url": URL}, run_as="a@acme.org")
    assert r.status_code == 503 and err(r)["code"] == "runner_offline", r.text
    assert "scraper0 agent run" in err(r)["message"] and "job_id" not in err(r)

    runner.online()
    with session_scope() as s:                                  # last seen outside the online window
        s.get(Runner, runner.id).last_seen_at = now() - timedelta(minutes=5)
    r = local_read(tenants["acme_key"], input={"url": URL}, run_as="a@acme.org")
    assert r.status_code == 503 and err(r)["code"] == "runner_offline"
    assert job_count() == before and runner.claim() is None


def test_runner_busy_when_it_is_running_another_job(world, settings, monkeypatch):  # noqa: F811
    key, runner = world["acme_key"], world["runner"]
    monkeypatch.setattr(settings, "runner_claim_timeout_s", 1)
    first = local_read(key, input={"url": URL}, run_as="a@acme.org", timeout_s=0)
    assert first.status_code == 202
    held = runner.claim()
    assert held["id"] == first.json()["data"]["job_id"]         # the runner is now running this one

    r = local_read(key, input={"url": "https://example.com/second"}, run_as="a@acme.org", timeout_s=20)
    assert r.status_code == 503 and err(r)["code"] == "runner_busy", r.text
    second = err(r)["job_id"]
    assert second != held["id"] and "busy" in err(r)["message"]
    pub = key.get(f"/v1/jobs/{second}").json()["data"]
    assert (pub["status"], pub["error_code"]) == ("failed", "runner_busy")
    assert runner.complete(held["id"]).status_code == 200       # the first job is unaffected
    assert key.get(f"/v1/jobs/{held['id']}").json()["data"]["status"] == "succeeded"
    assert runner.claim() is None                               # the failed one is never handed out


def test_runner_lost_when_it_stops_reporting(world, settings, monkeypatch):  # noqa: F811
    key, runner = world["acme_key"], world["runner"]
    monkeypatch.setattr(settings, "runner_lost_s", 1)
    runner.serve(lambda rn, job: None)                          # claims, then goes silent
    r = local_read(key, input={"url": URL}, run_as="a@acme.org", timeout_s=20)
    runner.join()
    assert r.status_code == 503 and err(r)["code"] == "runner_lost", r.text
    job_id = err(r)["job_id"]
    assert key.get(f"/v1/jobs/{job_id}").json()["data"]["error_code"] == "runner_lost"
    assert runner.complete(job_id).status_code == 409           # too late: the job already ended


def test_a_runner_failure_is_action_failed_with_its_reason(world):
    key, runner = world["acme_key"], world["runner"]
    runner.serve(lambda rn, job: rn.fail(job["id"], "url_blocked", "the address is not a public one", step="goto",
                                         evidence={"url": URL, "title": ""}))
    r = local_read(key, input={"url": URL}, run_as="a@acme.org", timeout_s=20)
    runner.join()
    assert r.status_code == 422, r.text
    e = err(r)
    assert (e["code"], e["reason"], e["message"]) == ("action_failed", "url_blocked", "the address is not a public one")
    pub = key.get(f"/v1/jobs/{e['job_id']}").json()["data"]
    assert (pub["status"], pub["error_code"]) == ("failed", "url_blocked")
    assert pub["result"]["error"]["step"] == "goto" and pub["result"]["error"]["evidence"] == {"url": URL, "title": ""}

    # a result of the wrong shape is the server's invalid_result, reported the same way
    def wrong(rn, job):
        assert rn.complete(job["id"], {"html": 5}).status_code == 422
    runner.serve(wrong)
    r = local_read(key, input={"url": URL}, run_as="a@acme.org", timeout_s=20)
    runner.join()
    assert r.status_code == 422 and (err(r)["code"], err(r)["reason"]) == ("action_failed", "invalid_result")
    assert key.get(f"/v1/jobs/{err(r)['job_id']}").json()["data"]["status"] == "failed"

    # a job the runner reports as cancelled, after its cancel flag was set
    def cancelled(rn, job):
        assert key.post(f"/v1/jobs/{job['id']}/cancel").status_code == 200
        assert rn.fail(job["id"], "cancelled", "cancelled").json()["data"]["status"] == "cancelled"
    runner.serve(cancelled)
    r = local_read(key, input={"url": URL}, run_as="a@acme.org", timeout_s=20)
    runner.join()
    assert r.status_code == 422 and (err(r)["code"], err(r)["reason"]) == ("action_failed", "cancelled")


def test_another_tenant_cannot_see_or_claim_the_job(world):
    app, key, runner = world["app"], world["acme_key"], world["runner"]  # noqa: F811
    zed_runner = FakeRunner(app, world["zed"]).online()
    r = local_read(key, input={"url": URL}, run_as="a@acme.org", timeout_s=0)
    assert r.status_code == 202
    job_id = r.json()["data"]["job_id"]
    assert zed_runner.claim() is None                           # another tenant's runner gets nothing
    assert world["zed_key"].get(f"/v1/jobs/{job_id}").status_code == 404
    assert world["zed"].get(f"/v1/jobs/{job_id}").status_code == 404
    assert zed_runner.complete(job_id).status_code == 404       # and cannot report on it
    assert job_id not in [j["id"] for j in world["zed_key"].get("/v1/jobs").json()["data"]]
    held = runner.claim()
    assert held["id"] == job_id and runner.complete(job_id).status_code == 200
    assert world["zed_key"].get(f"/v1/jobs/{job_id}").status_code == 404
    assert key.get(f"/v1/jobs/{job_id}").json()["data"]["status"] == "succeeded"

    # zed calls the same shared action (sites and actions are shared across tenants) as its own person: its own runner, its own job
    zed_runner.serve(ok)
    r = local_read(world["zed_key"], input={"url": URL}, run_as="a@zed.org", timeout_s=20)
    zed_runner.join()
    assert r.status_code == 200 and r.json()["data"]["run_as"] == "a@zed.org"
    assert key.get(f"/v1/jobs/{r.json()['data']['job_id']}").status_code == 404
    assert runner.claim() is None


# ------------------------------------------------------------------ recipes

def test_render_action_survives_export_and_import(app, tenants, tmp_path, fresh_db):  # noqa: F811
    setup_action(tenants["acme"])
    doc = tenants["acme"].get(f"/v2/sites/{SITE}/actions/render_page/export").json()["data"]
    assert doc["implementation"] == {"implementation": "render", "render": OPTIONS}
    assert (doc["action"]["kind"], doc["action"]["mode"], doc["action"]["entity"]) == ("read", "lookup", "page")
    assert doc["action"]["input_schema"]["required"] == ["url"] and doc["version"] == 1
    rx.export_dir(tmp_path)
    assert (tmp_path / SITE / "render_page.json").read_text() == rx.dumps(doc)
    before = rx.content_hash(doc)

    Base.metadata.drop_all(fresh_db)                             # the database is gone
    Base.metadata.create_all(fresh_db)
    db_session.set_engine(fresh_db)
    report = rx.import_path(tmp_path, lock=True)
    assert report["errors"] == [] and report["created"] >= 1
    with session_scope() as s:
        a = s.scalar(select(SiteAction).where(SiteAction.site_id == SITE, SiteAction.name == "render_page"))
        assert (a.implementation, a.run_on, a.mode, a.kind, a.status, a.locked_version) == \
            ("render", "local", "lookup", "read", "locked", 1)
    assert rx.content_hash(rx.export_action(SITE, "render_page")) == before
    assert rx.import_path(tmp_path, lock=True)["unchanged"] == report["created"]       # idempotent

    # other recipes stay cloud; a render recipe with bad options or the wrong mode is refused
    with session_scope() as s:
        cloud = s.scalar(select(SiteAction).where(SiteAction.site_id == "teameverest-ngo"))
        assert cloud.run_on == "cloud"
    for change in ({"implementation": {"implementation": "render", "render": {"timeout_s": "long"}}},
                   {"implementation": {"implementation": "render", "render": {"timeout_s": 75, "block_resources": 1}}},
                   {"implementation": {"implementation": "render"}},
                   {"action": {**doc["action"], "mode": "list"}},
                   {"action": {**doc["action"], "kind": "write", "mode": "write"}}):
        with pytest.raises(rx.RecipeError):
            rx.validate_document({**doc, **change})
