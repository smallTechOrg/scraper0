"""Local runners (spec/local-runner.md), slice A: the registry and pairing, token auth, and the runner protocol
(claim, progress, complete, fail, deadlines) over HTTP and through services/runners.py. Offline; no browser."""
import json
import re
import threading
import time
from datetime import timedelta

import pytest
import structlog
from fastapi.testclient import TestClient
from sqlalchemy import select
from zer0_fake import sign_in

from scraper0.config import get_settings
from scraper0.core.crypto import sha256
from scraper0.db.models import Job, JobEvent, Membership, Runner, Site, SiteAction, Tenant, User, now
from scraper0.db.session import session_scope
from scraper0.jobs import runner as job_runner
from scraper0.services import runners
from scraper0.services.sites import SiteError

H = {"X-Requested-With": "scraper0"}
ADMIN = "root@example.com"
CODE_RE = re.compile(r"^[ABCDEFGHJKLMNPQRSTUVWXYZ23456789]{5}-[ABCDEFGHJKLMNPQRSTUVWXYZ23456789]{5}$")
RENDER = {"html": "<html><title>Example Domain</title></html>", "final_url": "https://example.com/",
          "requests": [{"method": "GET", "url": "https://example.com/data.json", "status": 200}], "opened": [],
          "dropped_responses": 0}


# ------------------------------------------------------------------ fixtures / helpers

@pytest.fixture
def app():
    from scraper0.api import routes_public
    from scraper0.api.app import create_app
    from scraper0.bootstrap import seed
    routes_public._rl.clear()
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


def member(app, tenant_admin, email, zer0_role="editor"):
    r = tenant_admin.post("/v1/members", json={"email": email, "role": "member"}, headers=H)
    assert r.status_code == 201, r.text
    return sign_in(app, email, zer0_role)


@pytest.fixture
def world(app):
    admin = sign_in(app, ADMIN, "admin")
    acme, acme_key = onboard(app, admin, "acme")
    zed, zed_key = onboard(app, admin, "zed")
    return {"app": app, "admin": admin, "acme": acme, "acme_key": acme_key, "zed": zed, "zed_key": zed_key}


class Paired:
    """A paired runner: its id, token, owner, and a client that sends the bearer token."""
    def __init__(self, app, owner: TestClient, name: str | None = None):
        r = owner.post("/v1/runners", json={"name": name} if name else {}, headers=H)
        assert r.status_code == 201, r.text
        self.code = r.json()["data"]["pairing_code"]
        p = TestClient(app).post("/v1/runner/pair", json={"code": self.code, "name": name, "platform": "macOS-15.5-arm64",
                                                          "agent_version": "0.1.0", "protocol": 1})
        assert p.status_code == 201, p.text
        self.data = p.json()["data"]
        self.id, self.token = self.data["runner_id"], self.data["token"]
        self.http = TestClient(app, headers={"Authorization": f"Bearer {self.token}"})
        with session_scope() as s:
            row = s.get(Runner, self.id)
            self.tenant_id, self.user_id = row.tenant_id, row.user_id

    def claim(self, **body):
        r = self.http.post("/v1/runner/claim", json={"agent_version": "0.1.0", "protocol": 1, **body})
        assert r.status_code == 200, r.text
        return r.json()["data"]["job"]

    def submit(self, url="https://example.com/"):
        return runners.submit_local(self.tenant_id, self.user_id, "site_lookup", local_input(url))


def local_input(url="https://example.com/"):
    return {"site_id": "example-com", "action": "render_page", "version": 1, "data": {"url": url},
            "run_as": "a@acme.org", "local": {"type": "render", "options": {"timeout_s": 75, "block_resources": True}}}


def job_row(job_id) -> Job:
    with session_scope() as s:
        return s.get(Job, job_id)


def set_job(job_id, **values):
    with session_scope() as s:
        j = s.get(Job, job_id)
        for k, v in values.items():
            setattr(j, k, v)


def set_runner(runner_id, **values):
    with session_scope() as s:
        r = s.get(Runner, runner_id)
        for k, v in values.items():
            setattr(r, k, v)


def events(job_id, type_=None):
    with session_scope() as s:
        rows = s.scalars(select(JobEvent).where(JobEvent.job_id == job_id).order_by(JobEvent.id)).all()
        return [e.data for e in rows if type_ is None or e.type == type_]


def err(r):
    return r.json()["error"]["code"]


# ------------------------------------------------------------------ pairing

def test_pairing_code_is_traded_once_for_a_token(world):
    app, acme = world["app"], world["acme"]
    assert acme.get("/v1/runners").json()["data"] == []
    r = acme.post("/v1/runners", json={"name": "Asha's MacBook"}, headers=H)
    assert r.status_code == 201, r.text
    d = r.json()["data"]
    code = d["pairing_code"]
    assert CODE_RE.match(code)
    assert d["runner"]["status"] == "pending" and d["runner"]["mine"] is True and d["runner"]["busy"] is False
    assert d["runner"]["name"] == "Asha's MacBook" and d["runner"]["account"]["email"] == "a@acme.org"
    assert d["runner"]["sessions"] == {} and d["runner"]["token_prefix"] is None
    assert d["expires_at"] > now().isoformat()

    # compared upper-cased with the dash removed
    p = TestClient(app).post("/v1/runner/pair", json={"code": code.lower().replace("-", ""), "name": "Asha's Mac",
                                                      "platform": "macOS-15.5-arm64", "agent_version": "0.1.0",
                                                      "protocol": 1})
    assert p.status_code == 201, p.text
    data = p.json()["data"]
    assert data["token"].startswith("s0r_") and data["runner_id"] == d["runner"]["id"] and data["name"] == "Asha's Mac"
    assert data["tenant"]["slug"] == "acme" and data["account"]["email"] == "a@acme.org"
    assert data["settings"] == {"poll_interval_s": 3, "heartbeat_interval_s": 10, "online_window_s": 45, "protocol": 1}

    # single use: the same code again is just "invalid"
    again = TestClient(app).post("/v1/runner/pair", json={"code": code, "protocol": 1})
    assert again.status_code == 404 and err(again) == "pairing_code_invalid"

    # only hashes are stored; the runner is paired and offline until its first claim
    with session_scope() as s:
        row = s.get(Runner, data["runner_id"])
        assert row.token_hash == sha256(data["token"]) and row.pairing_code_hash is None
        assert row.platform == "macOS-15.5-arm64" and row.agent_version == "0.1.0" and row.paired_at is not None
    listed = acme.get("/v1/runners").json()["data"]
    assert len(listed) == 1 and listed[0]["status"] == "offline" and listed[0]["token_prefix"] == data["token"][:10]
    assert data["token"] not in json.dumps(listed)

    # one live runner per person per tenant
    dup = acme.post("/v1/runners", json={}, headers=H)
    assert dup.status_code == 409 and err(dup) == "runner_exists"


def test_pairing_wrong_expired_and_reused_code(world):
    app, acme = world["app"], world["acme"]
    anon = TestClient(app)
    for bad in ("AAAAA-AAAAA", "nope", "K7M2Q-9XPTD-EXTRA"):
        r = anon.post("/v1/runner/pair", json={"code": bad, "protocol": 1})
        assert r.status_code == 404 and err(r) == "pairing_code_invalid"
    assert anon.post("/v1/runner/pair", json={"protocol": 1}).status_code == 422
    assert anon.post("/v1/runner/pair", json={"code": "", "protocol": 1}).status_code == 422

    d = acme.post("/v1/runners", json={}, headers=H).json()["data"]
    assert d["runner"]["name"] == "Local runner"
    set_runner(d["runner"]["id"], pairing_expires_at=now() - timedelta(seconds=1))
    r = anon.post("/v1/runner/pair", json={"code": d["pairing_code"], "protocol": 1})
    assert r.status_code == 404 and err(r) == "pairing_code_invalid"
    assert acme.get("/v1/runners").json()["data"][0]["status"] == "expired"

    # an expired (or pending) runner is reused with a new code; the old code stays dead
    d2 = acme.post("/v1/runners", json={"name": "Second try"}, headers=H).json()["data"]
    assert d2["runner"]["id"] == d["runner"]["id"] and d2["pairing_code"] != d["pairing_code"]
    assert d2["runner"]["status"] == "pending" and d2["runner"]["name"] == "Second try"
    assert anon.post("/v1/runner/pair", json={"code": d["pairing_code"], "protocol": 1}).status_code == 404
    assert anon.post("/v1/runner/pair", json={"code": d2["pairing_code"], "protocol": 1}).status_code == 201
    assert len(acme.get("/v1/runners").json()["data"]) == 1

    # an agent older than the server's minimum protocol is told to upgrade
    old = anon.post("/v1/runner/pair", json={"code": "AAAAA-AAAAA", "protocol": 0})
    assert old.status_code == 426 and err(old) == "agent_upgrade_required"


def test_pairing_is_rate_limited_per_client(world):
    anon = TestClient(world["app"])
    for _ in range(10):
        assert anon.post("/v1/runner/pair", json={"code": "AAAAA-AAAAA", "protocol": 1}).status_code == 404
    r = anon.post("/v1/runner/pair", json={"code": "AAAAA-AAAAA", "protocol": 1})
    assert r.status_code == 429 and err(r) == "rate_limited"
    # another client address is not affected
    other = anon.post("/v1/runner/pair", json={"code": "AAAAA-AAAAA", "protocol": 1},
                      headers={"X-Forwarded-For": "203.0.113.9"})
    assert other.status_code == 404


def test_api_keys_and_viewers_cannot_pair(world):
    app, acme, acme_key = world["app"], world["acme"], world["acme_key"]
    r = acme_key.post("/v1/runners", json={})
    assert r.status_code == 403 and err(r) == "forbidden"
    viewer = member(app, acme, "viewer@acme.org", "viewer")
    r = viewer.post("/v1/runners", json={}, headers=H)
    assert r.status_code == 403 and err(r) == "read_only"
    assert viewer.get("/v1/runners").status_code == 200      # every member sees the tenant's runners
    assert TestClient(app).get("/v1/runners").status_code == 401
    with session_scope() as s:
        assert s.scalars(select(Runner)).all() == []


def test_create_pairing_service_and_runner_exists(world):
    acme = world["acme"]
    me = acme.get("/v1/members").json()["data"][0]
    with session_scope() as s:
        tenant_id = s.scalar(select(Tenant.id).where(Tenant.slug == "acme"))
        r, code, expires = runners.create_pairing(s, tenant_id, me["user_id"], "CLI made")
        assert CODE_RE.match(code) and r.name == "CLI made" and runners.status_of(r) == "pending"
        assert r.pairing_code_hash == sha256(code.replace("-", ""))
        left = (expires - now()).total_seconds()
        assert 590 < left <= 600
    data = runners.pair(code, None, "linux", "0.1.0")
    assert data["name"] == "CLI made" and data["account"]["email"] == "a@acme.org"
    with session_scope() as s, pytest.raises(SiteError) as e:
        runners.create_pairing(s, tenant_id, me["user_id"])
    assert (e.value.status, e.value.code) == (409, "runner_exists")
    with pytest.raises(SiteError) as e:
        runners.pair(code, None, "linux", "0.1.0")
    assert (e.value.status, e.value.code) == (404, "pairing_code_invalid")


def test_two_concurrent_pairs_with_one_code_yield_one_token(world):
    d = world["acme"].post("/v1/runners", json={}, headers=H).json()["data"]
    code = d["pairing_code"]
    barrier, won, lost, errors = threading.Barrier(2), [], [], []

    def go(i):
        try:
            barrier.wait(5)
            won.append(runners.pair(code, f"machine {i}", "linux", "0.1.0"))
        except SiteError as e:
            lost.append((e.status, e.code))
        except Exception as e:      # noqa: BLE001
            errors.append(e)
    threads = [threading.Thread(target=go, args=(i,)) for i in range(2)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(20)
    assert not errors, errors
    assert len(won) == 1 and lost == [(404, "pairing_code_invalid")], (won, lost)
    # the stored token is the winner's, and it is the one that works
    with session_scope() as s:
        row = s.get(Runner, d["runner"]["id"])
        assert row.token_hash == sha256(won[0]["token"]) and row.pairing_code_hash is None
        assert row.name == won[0]["name"]
        assert len(s.scalars(select(Runner)).all()) == 1
    http = TestClient(world["app"], headers={"Authorization": f"Bearer {won[0]['token']}"})
    assert http.get("/v1/runner/me").json()["data"]["runner_id"] == d["runner"]["id"]


# ------------------------------------------------------------------ token auth

def test_token_auth_unknown_revoked_removed_member_suspended(world):
    app, admin, acme = world["app"], world["admin"], world["acme"]
    anon = TestClient(app)
    for headers in ({}, {"Authorization": "Bearer s0r_not-a-real-token"}, {"Authorization": "Bearer s0_wrongkind"},
                    {"Authorization": "s0r_missing-scheme"}):
        for call in (lambda h: anon.get("/v1/runner/me", headers=h),
                     lambda h: anon.post("/v1/runner/claim", json={"protocol": 1}, headers=h),
                     lambda h: anon.post("/v1/runner/jobs/x/progress", json={}, headers=h),
                     lambda h: anon.post("/v1/runner/jobs/x/complete", json={"result": {}}, headers=h),
                     lambda h: anon.post("/v1/runner/jobs/x/fail", json={"error": {}}, headers=h)):
            r = call(headers)
            assert r.status_code == 401 and err(r) == "invalid_runner_token", r.text

    # a session cookie is not a runner credential
    assert acme.get("/v1/runner/me").status_code == 401

    bob = member(app, acme, "bob@acme.org")
    rb = Paired(app, bob)
    me = rb.http.get("/v1/runner/me")
    assert me.status_code == 200 and me.json()["data"]["account"]["email"] == "bob@acme.org"
    assert me.json()["data"]["tenant"]["slug"] == "acme" and me.json()["data"]["runner_id"] == rb.id

    # too old an agent
    r = rb.http.post("/v1/runner/claim", json={"protocol": 0})
    assert r.status_code == 426 and err(r) == "agent_upgrade_required"

    # suspended tenant
    with session_scope() as s:
        s.get(Tenant, rb.tenant_id).status = "suspended"
    r = rb.http.post("/v1/runner/claim", json={"protocol": 1})
    assert r.status_code == 403 and err(r) == "tenant_suspended"
    with session_scope() as s:
        s.get(Tenant, rb.tenant_id).status = "active"
    assert rb.claim() is None

    # removed from the tenant: the token stops working, and run_as no longer finds the runner
    assert acme.delete(f"/v1/members/{rb.user_id}", headers=H).status_code == 204
    for r in (rb.http.get("/v1/runner/me"), rb.http.post("/v1/runner/claim", json={"protocol": 1})):
        assert r.status_code == 401 and err(r) == "runner_revoked"
    with pytest.raises(SiteError) as e:
        runners.resolve_account(rb.tenant_id, "bob@acme.org")
    assert e.value.code == "runner_not_found"

    # revoked
    ra = Paired(app, acme)
    assert ra.claim() is None
    assert acme.delete(f"/v1/runners/{ra.id}", headers=H).status_code == 204
    for r in (ra.http.get("/v1/runner/me"), ra.http.post("/v1/runner/claim", json={"protocol": 1})):
        assert r.status_code == 401 and err(r) == "runner_revoked"
    # both are gone from the list: the revoked one, and the removed member's (A49: removing a member revokes it)
    assert acme.get("/v1/runners").json()["data"] == []
    assert admin.get("/v1/runners", headers={"X-Tenant": "acme"}).json()["data"] == []
    with session_scope() as s:
        assert s.get(Runner, rb.id).revoked_at is not None


def test_token_still_works_after_a_restart(world):
    from scraper0.api.app import create_app
    r1 = Paired(world["app"], world["acme"])
    fresh = TestClient(create_app(run_startup=False), headers={"Authorization": f"Bearer {r1.token}"})
    assert fresh.get("/v1/runner/me").json()["data"]["runner_id"] == r1.id
    assert fresh.post("/v1/runner/claim", json={"protocol": 1}).json()["data"]["job"] is None
    assert world["acme"].get("/v1/runners").json()["data"][0]["status"] == "online"


# ------------------------------------------------------------------ online window, resolve_account

def test_online_window_and_resolve_account(world):
    app, acme = world["app"], world["acme"]
    with pytest.raises(SiteError) as e:
        runners.resolve_account("no-such-tenant", "a@acme.org")
    assert (e.value.status, e.value.code) == (404, "runner_not_found")

    pending = acme.post("/v1/runners", json={}, headers=H).json()["data"]
    with session_scope() as s:
        tenant_id = s.get(Runner, pending["runner"]["id"]).tenant_id
    with pytest.raises(SiteError) as e:       # a pending runner is not a paired one
        runners.resolve_account(tenant_id, "a@acme.org")
    assert e.value.code == "runner_not_found"
    p = TestClient(app).post("/v1/runner/pair", json={"code": pending["pairing_code"], "protocol": 1}).json()["data"]
    http = TestClient(app, headers={"Authorization": f"Bearer {p['token']}"})

    # paired, never seen: offline. GET /me does not count as seen.
    assert http.get("/v1/runner/me").json()["data"]["status"] == "offline"
    assert acme.get("/v1/runners").json()["data"][0]["status"] == "offline"
    with pytest.raises(SiteError) as e:
        runners.resolve_account(tenant_id, "a@acme.org")
    assert (e.value.status, e.value.code) == (503, "runner_offline")

    # a claim marks it seen
    assert http.post("/v1/runner/claim", json={"protocol": 1}).json()["data"]["job"] is None
    assert acme.get("/v1/runners").json()["data"][0]["status"] == "online"
    assert http.get("/v1/runner/me").json()["data"]["status"] == "online"
    got = runners.resolve_account(tenant_id, "  A@Acme.ORG ")
    assert got == {"runner_id": p["runner_id"], "user_id": got["user_id"], "email": "a@acme.org"}

    # 45 s after its last call it is offline again
    set_runner(p["runner_id"], last_seen_at=now() - timedelta(seconds=44))
    assert acme.get("/v1/runners").json()["data"][0]["status"] == "online"
    set_runner(p["runner_id"], last_seen_at=now() - timedelta(seconds=46))
    assert acme.get("/v1/runners").json()["data"][0]["status"] == "offline"
    with pytest.raises(SiteError) as e:
        runners.resolve_account(tenant_id, "a@acme.org")
    assert e.value.code == "runner_offline"

    # unknown people, and the same person asked for from another tenant
    with session_scope() as s:
        zed_id = s.scalar(select(Tenant.id).where(Tenant.slug == "zed"))
    for tenant, email in ((tenant_id, "nobody@acme.org"), (tenant_id, ""), (zed_id, "a@acme.org")):
        with pytest.raises(SiteError) as e:
            runners.resolve_account(tenant, email)
        assert (e.value.status, e.value.code) == (404, "runner_not_found")
    with session_scope() as s:
        assert s.scalars(select(Job)).all() == []     # refusing never queues anything


def test_last_seen_is_written_at_most_once_per_interval(world):
    r1 = Paired(world["app"], world["acme"])
    r1.claim()
    first = job_seen = None
    with session_scope() as s:
        first = s.get(Runner, r1.id).last_seen_at
    r1.claim()
    with session_scope() as s:
        job_seen = s.get(Runner, r1.id).last_seen_at
    assert first is not None and job_seen == first            # within 10 s: no second write
    set_runner(r1.id, last_seen_at=now() - timedelta(seconds=11))
    r1.claim()
    with session_scope() as s:
        assert (now() - runners._aware(s.get(Runner, r1.id).last_seen_at)).total_seconds() < 5


# ------------------------------------------------------------------ claim

def test_claim_hands_the_job_only_to_the_named_persons_runner(world):
    app, acme, zed = world["app"], world["acme"], world["zed"]
    asha = Paired(app, acme)
    bob = Paired(app, member(app, acme, "bob@acme.org"))
    other_tenant = Paired(app, zed)
    job_id = asha.submit("https://example.com/page")
    j = job_row(job_id)
    assert j.status == "queued" and j.runner_user_id == asha.user_id and j.runner_id is None
    assert 15 < (runners._aware(j.claim_deadline_at) - now()).total_seconds() <= 20

    assert bob.claim() is None                 # another person's runner, same tenant
    assert other_tenant.claim() is None        # another tenant's runner
    assert job_row(job_id).status == "queued"

    got = asha.claim()
    assert got == {"id": job_id, "kind": "site_lookup", "type": "render", "site_id": "example-com",
                   "action": "render_page", "version": 1, "input": {"url": "https://example.com/page"},
                   "options": {"timeout_s": 75, "block_resources": True}, "deadline_s": 120}
    j = job_row(job_id)
    assert j.status == "running" and j.runner_id == asha.id and j.attempts == 1
    assert j.started_at is not None and j.heartbeat_at is not None
    assert acme.get("/v1/runners").json()["data"][0]["busy"] is True

    # neither of the others can report on it either
    for other in (bob, other_tenant):
        for path, body in (("progress", {}), ("complete", {"result": RENDER}), ("fail", {"error": {"code": "x"}})):
            r = other.http.post(f"/v1/runner/jobs/{job_id}/{path}", json=body)
            assert r.status_code == 404 and err(r) == "not_found"
    assert job_row(job_id).status == "running"
    # and the other tenant cannot see the job at all
    assert zed.get(f"/v1/jobs/{job_id}").status_code == 404
    assert acme.get(f"/v1/jobs/{job_id}").json()["data"]["status"] == "running"


def test_a_person_in_two_tenants_claims_only_the_paired_tenants_jobs(world):
    app, acme, zed = world["app"], world["acme"], world["zed"]
    assert zed.post("/v1/members", json={"email": "a@acme.org", "role": "member"}, headers=H).status_code == 201
    asha = Paired(app, acme)                     # paired in acme only
    with session_scope() as s:
        zed_id = s.scalar(select(Tenant.id).where(Tenant.slug == "zed"))
    zed_job = runners.submit_local(zed_id, asha.user_id, "site_lookup", local_input())
    assert asha.claim() is None
    assert job_row(zed_job).status == "queued"


def test_one_job_at_a_time(world):
    asha = Paired(world["app"], world["acme"])
    first, second = asha.submit("https://example.com/1"), asha.submit("https://example.com/2")
    assert asha.claim()["id"] == first           # the oldest first
    assert asha.claim() is None                  # busy: nothing more until it finishes
    assert job_row(second).status == "queued"
    r = asha.http.post(f"/v1/runner/jobs/{first}/complete", json={"result": RENDER, "duration_ms": 10})
    assert r.status_code == 200
    assert asha.claim()["id"] == second


def test_two_concurrent_claims_get_one_job(world):
    asha = Paired(world["app"], world["acme"])
    asha.claim()                                 # mark seen, so the racing claims do not both write the runner row
    for jobs in (1, 2):                          # one job: one winner. Two jobs: still one (one job at a time).
        ids = [asha.submit(f"https://example.com/{i}") for i in range(jobs)]
        barrier, got, errors = threading.Barrier(2), [], []

        def go():
            try:
                barrier.wait(5)
                got.append(runners.claim(asha.id))
            except Exception as e:      # noqa: BLE001
                errors.append(e)
        threads = [threading.Thread(target=go) for _ in range(2)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(20)
        assert not errors, errors
        won = [g for g in got if g is not None]
        assert len(got) == 2 and len(won) == 1, got
        assert job_row(won[0]["id"]).attempts == 1
        with session_scope() as s:
            running = s.scalars(select(Job.id).where(Job.status == "running", Job.runner_id == asha.id)).all()
        assert running == [won[0]["id"]]
        for job_id in ids:                       # clear the board for the next round
            if job_row(job_id).status == "running":
                runners.complete(asha.id, job_id, RENDER, 1)
            else:
                set_job(job_id, status="cancelled")


def test_long_poll_returns_a_job_submitted_while_it_waits(world, monkeypatch):
    monkeypatch.setattr(runners, "CLAIM_RECHECK_S", 0.05)
    asha = Paired(world["app"], world["acme"])
    box = {}

    def poll():
        box["t0"] = time.monotonic()
        box["job"] = asha.claim(wait_s=10)
        box["took"] = time.monotonic() - box["t0"]
    t = threading.Thread(target=poll)
    t.start()
    time.sleep(0.4)
    assert "job" not in box                      # still waiting: nothing to claim yet
    job_id = asha.submit()
    t.join(10)
    assert box["job"]["id"] == job_id and 0.3 < box["took"] < 5

    # with nothing to claim it returns null after wait_s, and wait_s is bounded
    t0 = time.monotonic()
    assert asha.claim(wait_s=0.3) is None
    assert 0.25 < time.monotonic() - t0 < 3
    for bad in (26, -1, "5", True):
        assert asha.http.post("/v1/runner/claim", json={"wait_s": bad, "protocol": 1}).status_code == 422


# ------------------------------------------------------------------ deadlines

def test_unclaimed_job_fails_runner_offline_or_runner_busy(world):
    app, acme = world["app"], world["acme"]
    asha = Paired(app, acme)

    # offline: never claimed, deadline passed
    job_id = asha.submit()
    assert runners.wait_local(job_id, 0.2) is None                     # inside its window: still queued
    assert job_row(job_id).status == "queued"
    set_job(job_id, claim_deadline_at=now() - timedelta(seconds=1))
    assert runners.wait_local(job_id, 5) == "failed"
    j = job_row(job_id)
    assert j.error_code == "runner_offline" and "scraper0 agent run" in j.error and j.finished_at is not None
    assert j.progress["message"] == "failed" and j.runner_id is None
    assert events(job_id, "done") == [{"status": "failed", "error": j.error, "error_code": "runner_offline"}]
    got = acme.get(f"/v1/jobs/{job_id}").json()["data"]
    assert got["status"] == "failed" and got["error_code"] == "runner_offline"

    # the claim query never hands out a job past its deadline
    late = asha.submit()
    set_job(late, claim_deadline_at=now() - timedelta(seconds=1))
    assert asha.claim() is None and job_row(late).status == "queued"

    # busy: the runner is online, running another job, when the second one's deadline passes
    set_job(late, status="cancelled")
    running = asha.submit("https://example.com/slow")
    assert asha.claim()["id"] == running
    waiting = asha.submit("https://example.com/next")
    set_job(waiting, claim_deadline_at=now() - timedelta(seconds=1))
    assert runners.wait_local(waiting, 5) == "failed"
    assert job_row(waiting).error_code == "runner_busy"
    assert job_row(running).status == "running"                        # the running one is untouched


def test_sweep_fails_jobs_whose_caller_went_away(world):
    from scraper0.jobs import scheduler
    asha = Paired(world["app"], world["acme"])
    assert runners.sweep() == {"unclaimed_failed": 0, "lost_failed": 0}
    lost = asha.submit("https://example.com/1")
    assert asha.claim()["id"] == lost
    unclaimed = asha.submit("https://example.com/2")
    fresh = asha.submit("https://example.com/3")
    cloud = job_runner.submit(asha.tenant_id, "connector", {"connector": "X", "action": "Y"})    # not a local job
    set_job(cloud, claim_deadline_at=now() - timedelta(seconds=5))
    assert runners.sweep() == {"unclaimed_failed": 0, "lost_failed": 0}
    set_job(lost, heartbeat_at=now() - timedelta(seconds=61))
    set_job(unclaimed, claim_deadline_at=now() - timedelta(seconds=1))
    out = scheduler.tick()                                             # the tick runs the sweep
    assert out["runners"] == {"unclaimed_failed": 1, "lost_failed": 1}
    assert job_row(lost).error_code == "runner_lost" and job_row(lost).status == "failed"
    assert job_row(unclaimed).status == "failed" and job_row(unclaimed).error_code in ("runner_offline", "runner_busy")
    assert job_row(fresh).status == "queued" and job_row(cloud).status == "queued"
    assert runners.sweep() == {"unclaimed_failed": 0, "lost_failed": 0}      # each job fails exactly once
    assert len(events(lost, "done")) == 1 and len(events(unclaimed, "done")) == 1


def test_heartbeat_loss_is_runner_lost(world):
    asha = Paired(world["app"], world["acme"])
    job_id = asha.submit()
    assert asha.claim()["id"] == job_id
    set_job(job_id, heartbeat_at=now() - timedelta(seconds=59))
    assert runners.wait_local(job_id, 0.2) is None                     # 59 s of silence: still running
    # a heartbeat resets the clock
    set_job(job_id, heartbeat_at=now() - timedelta(seconds=61))
    assert asha.http.post(f"/v1/runner/jobs/{job_id}/progress", json={}).json()["data"] == {"cancel": False}
    assert runners.wait_local(job_id, 0.2) is None
    set_job(job_id, heartbeat_at=now() - timedelta(seconds=61))
    assert runners.wait_local(job_id, 5) == "failed"
    j = job_row(job_id)
    assert j.error_code == "runner_lost" and j.runner_id == asha.id
    # the runner comes back with its result: too late, it drops it
    for path, body in (("complete", {"result": RENDER}), ("fail", {"error": {"code": "render_failed"}}),
                       ("progress", {"message": "still here"})):
        r = asha.http.post(f"/v1/runner/jobs/{job_id}/{path}", json=body)
        assert r.status_code == 409 and err(r) == "job_not_running"
    assert job_row(job_id).error_code == "runner_lost" and job_row(job_id).result is None
    assert asha.claim() is None                                        # and it is free for the next job


def test_wait_local_returns_the_final_status_when_the_runner_finishes(world):
    asha = Paired(world["app"], world["acme"])
    job_id = asha.submit()

    def play():
        time.sleep(0.2)
        job = asha.claim()
        asha.http.post(f"/v1/runner/jobs/{job['id']}/complete", json={"result": RENDER, "duration_ms": 5})
    t = threading.Thread(target=play)
    t.start()
    assert runners.wait_local(job_id, 10) == "succeeded"
    t.join(5)
    assert runners.wait_local("no-such-job", 1) == "failed"


# ------------------------------------------------------------------ progress, complete, fail

def test_progress_events_and_cancel_flag(world):
    acme = world["acme"]
    asha = Paired(world["app"], acme)
    job_id = asha.submit()
    asha.claim()
    set_job(job_id, heartbeat_at=now() - timedelta(seconds=30))
    before = len(events(job_id, "progress"))

    r = asha.http.post(f"/v1/runner/jobs/{job_id}/progress", json={})          # heartbeat only
    assert r.status_code == 200 and r.json()["data"] == {"cancel": False}
    assert (now() - runners._aware(job_row(job_id).heartbeat_at)).total_seconds() < 5
    assert len(events(job_id, "progress")) == before

    r = asha.http.post(f"/v1/runner/jobs/{job_id}/progress",
                       json={"message": "rendering https://example.com/", "data": {"pages": 1, "nested": {"x": 1}}})
    assert r.json()["data"] == {"cancel": False}
    progress = job_row(job_id).progress
    assert progress["message"] == "rendering https://example.com/" and progress["pages"] == 1 and "nested" not in progress
    assert events(job_id, "progress")[-1] == progress
    assert acme.get(f"/v1/jobs/{job_id}").json()["data"]["progress"]["pages"] == 1
    for bad in ({"message": 5}, {"data": "x"}):
        assert asha.http.post(f"/v1/runner/jobs/{job_id}/progress", json=bad).status_code == 422

    # the person cancels in the dashboard: the runner reads the flag and reports `cancelled`
    assert acme.post(f"/v1/jobs/{job_id}/cancel", headers=H).status_code in (200, 202)
    assert job_row(job_id).status == "running"
    assert asha.http.post(f"/v1/runner/jobs/{job_id}/progress", json={}).json()["data"] == {"cancel": True}
    r = asha.http.post(f"/v1/runner/jobs/{job_id}/fail",
                       json={"error": {"code": "cancelled", "message": "stopped"}, "duration_ms": 900})
    assert r.status_code == 200 and r.json()["data"] == {"status": "cancelled"}
    j = job_row(job_id)
    assert j.status == "cancelled" and j.error_code == "cancelled" and j.progress["message"] == "cancelled"

    # `cancelled` without the flag is an ordinary failure
    other = asha.submit()
    asha.claim()
    r = asha.http.post(f"/v1/runner/jobs/{other}/fail", json={"error": {"code": "cancelled", "message": "?"}})
    assert r.json()["data"] == {"status": "failed"} and job_row(other).status == "failed"


def test_complete_stores_the_result_and_finishes_once(world):
    acme = world["acme"]
    asha = Paired(world["app"], acme)
    job_id = asha.submit()
    assert asha.http.post(f"/v1/runner/jobs/{job_id}/complete", json={"result": RENDER}).status_code == 404   # not claimed
    assert job_row(job_id).status == "queued"
    asha.claim()
    r = asha.http.post(f"/v1/runner/jobs/{job_id}/complete", json={"result": RENDER, "duration_ms": 4210})
    assert r.status_code == 200 and r.json()["data"] == {"status": "succeeded"}
    j = job_row(job_id)
    assert j.status == "succeeded" and j.error is None and j.error_code is None and j.finished_at is not None
    assert j.result == {"data": RENDER, "runner": {"runner_id": asha.id, "agent_version": "0.1.0", "duration_ms": 4210}}
    assert j.progress["message"] == "done"
    assert events(job_id, "done") == [{"status": "succeeded", "error": None, "error_code": None}]
    got = acme.get(f"/v1/jobs/{job_id}").json()["data"]
    assert got["status"] == "succeeded" and got["error_code"] is None
    assert got["result"]["data"]["html"] == RENDER["html"] and "ai" not in got["result"]
    assert acme.get("/v1/runners").json()["data"][0]["busy"] is False

    # a second report on a finished job is refused and changes nothing
    for path, body in (("complete", {"result": {"html": "other", "final_url": "x", "requests": []}}),
                       ("fail", {"error": {"code": "render_failed"}})):
        r = asha.http.post(f"/v1/runner/jobs/{job_id}/{path}", json=body)
        assert r.status_code == 409 and err(r) == "job_not_running"
    assert job_row(job_id).result["data"] == RENDER and len(events(job_id, "done")) == 1
    r = asha.http.post("/v1/runner/jobs/no-such-job/complete", json={"result": RENDER})
    assert r.status_code == 404 and err(r) == "not_found"


def test_fail_stores_the_reason_and_cuts_long_values(world):
    acme = world["acme"]
    asha = Paired(world["app"], acme)
    job_id = asha.submit()
    asha.claim()
    r = asha.http.post(f"/v1/runner/jobs/{job_id}/fail", json={
        "error": {"code": "render_failed", "message": "net::ERR_NAME_NOT_RESOLVED", "step": "goto",
                  "evidence": {"url": "https://example.com/", "title": ""}}, "duration_ms": 30100})
    assert r.status_code == 200 and r.json()["data"] == {"status": "failed"}
    j = job_row(job_id)
    assert j.status == "failed" and j.error_code == "render_failed" and j.error == "net::ERR_NAME_NOT_RESOLVED"
    assert j.result == {"error": {"code": "render_failed", "message": "net::ERR_NAME_NOT_RESOLVED", "step": "goto",
                                  "evidence": {"url": "https://example.com/", "title": ""}},
                        "runner": {"runner_id": asha.id, "agent_version": "0.1.0", "duration_ms": 30100}}
    got = acme.get(f"/v1/jobs/{job_id}").json()["data"]
    assert got["error_code"] == "render_failed" and got["error"] == "net::ERR_NAME_NOT_RESOLVED"
    assert events(job_id, "done")[-1]["error_code"] == "render_failed"

    # over-long or malformed reports are cut, never rejected: a failure report must always land
    second = asha.submit()
    asha.claim()
    r = asha.http.post(f"/v1/runner/jobs/{second}/fail", json={
        "error": {"code": "Bad Code! " + "x" * 100, "message": "m" * 2000, "step": 7,
                  "evidence": {"dom": "d" * (300 * 1024)}}, "duration_ms": "soon"})
    assert r.status_code == 200 and r.json()["data"] == {"status": "failed"}
    j = job_row(second)
    assert re.fullmatch(r"[a-z0-9_]{1,64}", j.error_code) and j.error_code.startswith("badcode")
    assert len(j.error) == 500 and j.result["error"]["step"] is None
    assert j.result["error"]["evidence"]["truncated"] is True
    assert len(json.dumps(j.result["error"]["evidence"])) <= 256 * 1024
    assert j.result["runner"]["duration_ms"] == 0

    third = asha.submit()
    asha.claim()
    r = asha.http.post(f"/v1/runner/jobs/{third}/fail")                         # no body at all
    assert r.status_code == 200 and job_row(third).error_code == "runner_error"


def raw_post(c, path, raw: bytes, headers=None):
    """POST raw ASCII JSON, so a lone surrogate travels as its "\\ud800" escape (the client's `json=` cannot)."""
    return c.post(path, content=raw, headers={"Content-Type": "application/json", **(headers or {})})


def test_text_that_cannot_be_stored_is_refused_when_pairing(world):
    """A lone surrogate in a name, code, platform or agent version once reached the database bind: a 500."""
    app, acme = world["app"], world["acme"]
    anon = TestClient(app)
    r = raw_post(acme, "/v1/runners", rb'{"name": "Asha\ud800"}', H)
    assert r.status_code == 422 and err(r) == "invalid_input" and "name" in r.json()["error"]["message"], r.text
    with session_scope() as s:
        assert s.scalars(select(Runner)).all() == []                          # no runner row was made
    code = acme.post("/v1/runners", json={}, headers=H).json()["data"]["pairing_code"]
    for raw in (rb'{"code": "ABCDE\ud800FGHJ"}', rb'{"code": "ABCDE-FGHJ\udfff"}',
                b'{"code": "%s", "name": "Mac\\ud800"}' % code.encode(),
                b'{"code": "%s", "platform": "macOS\\ud800"}' % code.encode(),
                b'{"code": "%s", "agent_version": "0.1\\ud800"}' % code.encode()):
        r = raw_post(anon, "/v1/runner/pair", raw)
        assert r.status_code == 422 and err(r) == "invalid_input", (raw, r.status_code, r.text)
        assert "token" not in r.text
    # nothing was spent: the same code still pairs
    r = anon.post("/v1/runner/pair", json={"code": code, "name": "Mac", "platform": "macOS", "agent_version": "0.1.0"})
    assert r.status_code == 201 and r.json()["data"]["name"] == "Mac", r.text
    with pytest.raises(SiteError) as e:                                       # the service functions themselves
        runners.pair("ABCDE\ud800FGHJ", None, "", "")
    assert (e.value.status, e.value.code) == (422, "invalid_input")


def test_claim_refuses_an_agent_version_that_cannot_be_stored_and_then_claims_normally(world):
    """A lone surrogate in claim's agent_version once reached the database bind at commit: a 500."""
    asha = Paired(world["app"], world["acme"])
    job_id = asha.submit()
    for raw in (rb'{"agent_version": "a\ud800"}', rb'{"agent_version": "0.2.0\udfff", "protocol": 1, "wait_s": 0}'):
        r = raw_post(asha.http, "/v1/runner/claim", raw)
        assert r.status_code == 422 and err(r) == "invalid_input", (raw, r.status_code, r.text)
        assert "agent_version" in r.json()["error"]["message"]
    with session_scope() as s:
        assert s.get(Runner, asha.id).agent_version == "0.1.0"                # nothing of it was stored
    assert job_row(job_id).status == "queued"                                 # and the job was not handed out
    r = raw_post(TestClient(world["app"]), "/v1/runner/claim", rb'{"agent_version": "a\ud800"}')
    assert r.status_code == 401, r.text                                       # the token is still checked first
    # the runner goes on: a valid version is stored and the job is claimed
    r = asha.http.post("/v1/runner/claim", json={"agent_version": "0.2.0", "protocol": 1})
    assert r.status_code == 200 and r.json()["data"]["job"]["id"] == job_id, r.text
    with session_scope() as s:
        assert s.get(Runner, asha.id).agent_version == "0.2.0"
    assert job_row(job_id).status == "running"


def test_progress_refuses_text_that_cannot_be_stored_and_the_job_goes_on(world):
    asha = Paired(world["app"], world["acme"])
    job_id = asha.submit()
    asha.claim()
    before = len(events(job_id, "progress"))
    for raw in (rb'{"message": "rendering \ud800"}', rb'{"data": {"step": "a\udc00"}}', rb'{"data": {"k\ud800": 1}}'):
        r = raw_post(asha.http, f"/v1/runner/jobs/{job_id}/progress", raw)
        assert r.status_code == 422 and err(r) == "invalid_input", (raw, r.status_code, r.text)
    assert job_row(job_id).status == "running" and len(events(job_id, "progress")) == before
    r = asha.http.post(f"/v1/runner/jobs/{job_id}/progress", json={"message": "rendering"})
    assert r.status_code == 200 and job_row(job_id).progress["message"] == "rendering"


def test_a_failure_report_with_text_that_cannot_be_stored_still_lands(world):
    """spec/local-runner.md: a failure report is cut, never rejected. A lone surrogate becomes U+FFFD."""
    asha = Paired(world["app"], world["acme"])
    job_id = asha.submit()
    asha.claim()
    r = raw_post(asha.http, f"/v1/runner/jobs/{job_id}/fail",
                 rb'{"error": {"code": "render\ud800_failed", "message": "bad \ud800 page", "step": "open\udfff", '
                 rb'"evidence": {"title\ud800": ["x\ud800y", {"deep": "\udc00"}], "n": 1}}, "duration_ms": 5}')
    assert r.status_code == 200 and r.json()["data"] == {"status": "failed"}, r.text
    j = job_row(job_id)
    assert j.status == "failed" and j.error_code == "render_failed" and j.error == "bad \ufffd page"
    assert j.result["error"] == {"code": "render_failed", "message": "bad \ufffd page", "step": "open\ufffd",
                                 "evidence": {"title\ufffd": ["x\ufffdy", {"deep": "\ufffd"}], "n": 1}}
    json.dumps(j.result, ensure_ascii=False).encode()                         # all of it is storable text
    assert asha.claim() is None                                               # the runner is free again


def test_a_result_holding_a_lone_surrogate_is_stored_with_it_replaced(world):
    """A page's HTML can hold one. `complete` once broke after the job was marked (500, the job left running)."""
    asha = Paired(world["app"], world["acme"])
    job_id = asha.submit()
    asha.claim()
    r = raw_post(asha.http, f"/v1/runner/jobs/{job_id}/complete",
                 rb'{"result": {"html": "<html>caf\u00e9 \ud800 \ud83d\ude00</html>", "final_url": "https://example.com/", '
                 rb'"requests": [{"method": "GET", "url": "https://example.com/\udfff", "status": 200}], "opened": [], '
                 rb'"dropped_responses": 0}, "duration_ms": 7}')
    assert r.status_code == 200 and r.json()["data"] == {"status": "succeeded"}, r.text
    j = job_row(job_id)
    assert j.status == "succeeded" and j.result["data"]["html"] == "<html>caf\u00e9 \ufffd \U0001f600</html>"
    assert j.result["data"]["requests"][0]["url"] == "https://example.com/\ufffd"


def test_scrub_and_check_text():
    assert runners.scrub({"a": ["x", 1, None, {"b\ud800": "\ud800\udc00z\udfff"}]}) == \
        {"a": ["x", 1, None, {"b\ufffd": "\ufffd\ufffdz\ufffd"}]}
    same = {"a": "caf\u00e9 \U0001f600"}
    assert runners.scrub(same) == same and runners.storable("ok") and not runners.storable("\ud800")
    assert not runners.storable(5)
    runners.check_text(name=None, code=5, platform="ok")
    with pytest.raises(SiteError) as e:
        runners.check_text(name="ok", platform="\udc00")
    assert e.value.status == 422 and e.value.code == "invalid_input" and "platform" in e.value.message


@pytest.mark.parametrize("result,why", [
    (None, "object"), ([1], "object"), ({"final_url": "x", "requests": []}, "html"),
    ({"html": "<p>", "final_url": 3, "requests": []}, "final_url"),
    ({"html": "<p>", "final_url": "x"}, "requests"), ({"html": "<p>", "final_url": "x", "requests": ["a"]}, "requests"),
    ({"html": "<p>", "final_url": "x", "requests": [{}] * 61}, "60"),
])
def test_invalid_result_fails_the_job(world, result, why):
    asha = Paired(world["app"], world["acme"])
    job_id = asha.submit()
    asha.claim()
    r = asha.http.post(f"/v1/runner/jobs/{job_id}/complete", json={"result": result, "duration_ms": 5})
    assert r.status_code == 422 and err(r) == "invalid_result" and why in r.json()["error"]["message"]
    j = job_row(job_id)
    assert j.status == "failed" and j.error_code == "invalid_result" and why in j.error
    assert "data" not in j.result and j.result["error"]["code"] == "invalid_result"
    assert events(job_id, "done") == [{"status": "failed", "error": j.error, "error_code": "invalid_result"}]


def test_sixty_requests_are_accepted_and_an_oversized_body_is_refused(world):
    asha = Paired(world["app"], world["acme"])
    job_id = asha.submit()
    asha.claim()
    huge = json.dumps({"result": {"html": "x" * (10 * 1024 * 1024 + 10), "final_url": "x", "requests": []}})
    r = asha.http.post(f"/v1/runner/jobs/{job_id}/complete", content=huge, headers={"Content-Type": "application/json"})
    assert r.status_code == 413 and err(r) == "payload_too_large"
    assert job_row(job_id).status == "running"                                # refused, not failed: the agent can fail it
    r = asha.http.post(f"/v1/runner/jobs/{job_id}/complete", content=b"{not json",
                       headers={"Content-Type": "application/json"})
    assert r.status_code == 422 and err(r) == "invalid_input"
    ok = {"html": "<p>", "final_url": "https://example.com/", "requests": [{"method": "GET"}] * 60}
    r = asha.http.post(f"/v1/runner/jobs/{job_id}/complete", json={"result": ok, "duration_ms": 1})
    assert r.status_code == 200 and len(job_row(job_id).result["data"]["requests"]) == 60


def test_complete_authenticates_the_token_before_it_reads_the_body(world, monkeypatch):
    from scraper0.api import routes_runner
    app = world["app"]
    asha = Paired(app, world["acme"])
    job_id = asha.submit()
    asha.claim()
    reads = []
    real = routes_runner._read_capped

    async def spy(request):
        reads.append(request.headers.get("content-length"))
        return await real(request)
    monkeypatch.setattr(routes_runner, "_read_capped", spy)

    json_headers = {"Content-Type": "application/json"}
    huge = b'{"result": {"html": "' + b"x" * (10 * 1024 * 1024 + 10) + b'"}}'      # over the cap
    large_junk = b"{not json" + b"x" * (2 * 1024 * 1024)                           # under the cap, not JSON
    unknown = {"Authorization": "Bearer s0r_" + "A" * 40, **json_headers}          # well formed, belongs to no runner
    anon = TestClient(app)
    for body in (huge, large_junk, b"[]", b""):
        r = anon.post(f"/v1/runner/jobs/{job_id}/complete", content=body, headers=unknown)
        assert r.status_code == 401 and err(r) == "invalid_runner_token", r.text      # never 413 or 422
    for headers in (json_headers, {"Authorization": "Bearer s0_wrongkind", **json_headers}):
        r = anon.post(f"/v1/runner/jobs/{job_id}/complete", content=large_junk, headers=headers)
        assert r.status_code == 401 and err(r) == "invalid_runner_token"
    assert reads == []                                                            # no body was read for any of them

    # a revoked runner's body is not read either
    bob = Paired(app, member(app, world["acme"], "bob@acme.org"))
    assert world["acme"].delete(f"/v1/runners/{bob.id}", headers=H).status_code == 204
    r = bob.http.post(f"/v1/runner/jobs/{job_id}/complete", content=large_junk, headers=json_headers)
    assert r.status_code == 401 and err(r) == "runner_revoked" and reads == []

    # the real runner's body is read (once per call) and checked as before
    r = asha.http.post(f"/v1/runner/jobs/{job_id}/complete", content=huge, headers=json_headers)
    assert r.status_code == 413 and err(r) == "payload_too_large"
    r = asha.http.post(f"/v1/runner/jobs/{job_id}/complete", content=large_junk, headers=json_headers)
    assert r.status_code == 422 and err(r) == "invalid_input"
    assert job_row(job_id).status == "running"
    set_runner(asha.id, last_seen_at=now() - timedelta(seconds=30))
    r = asha.http.post(f"/v1/runner/jobs/{job_id}/complete", json={"result": RENDER, "duration_ms": 3})
    assert r.status_code == 200 and r.json()["data"] == {"status": "succeeded"}
    assert len(reads) == 3 and job_row(job_id).result["data"] == RENDER
    with session_scope() as s:                                                    # `complete` still marks it seen
        assert (now() - runners._aware(s.get(Runner, asha.id).last_seen_at)).total_seconds() < 5


# ------------------------------------------------------------------ cloud workers never run a local job

def test_run_job_refuses_a_local_job(world, monkeypatch):
    from scraper0.jobs import execute
    ran = []
    monkeypatch.setattr(execute, "run", lambda *a, **kw: ran.append(a) or {"ok": True})
    asha = Paired(world["app"], world["acme"])
    job_id = asha.submit()
    job_runner.run_job(job_id)
    job_runner.dispatch(job_id)                       # inline mode: would run it at once
    internal = TestClient(world["app"])
    monkeypatch.setattr(get_settings(), "internal_token", __import__("pydantic").SecretStr("tick-secret"))
    r = internal.post(f"/internal/jobs/{job_id}/run", headers={"Authorization": "Bearer tick-secret"})
    assert r.status_code == 200
    j = job_row(job_id)
    assert ran == [] and j.status == "queued" and j.attempts == 0 and j.started_at is None

    # a cloud job is still claimed and run as before, and reports error_code null
    cloud = job_runner.submit(asha.tenant_id, "connector", {"connector": "X", "action": "Y"})
    job_runner.run_job(cloud)
    assert len(ran) == 1 and job_row(cloud).status == "succeeded"
    assert job_runner.job_public(job_row(cloud))["error_code"] is None
    assert asha.claim()["id"] == job_id               # the local one is still there for its runner


def test_submit_local_checks_the_kind_and_never_dispatches(world, monkeypatch):
    asha = Paired(world["app"], world["acme"])
    monkeypatch.setattr(job_runner, "dispatch", lambda job_id: pytest.fail("a local job must not be dispatched"))
    with pytest.raises(job_runner.JobInputError):
        runners.submit_local(asha.tenant_id, asha.user_id, "crawl", {})
    job_id = asha.submit()
    j = job_row(job_id)
    assert j.kind == "site_lookup" and j.input == local_input() and j.status == "queued"
    assert asha.token not in json.dumps(j.input)


# ------------------------------------------------------------------ revoke

def test_revoke_rules_and_a_running_job_fails_as_runner_lost(world):
    app, admin, acme, zed, acme_key = world["app"], world["admin"], world["acme"], world["zed"], world["acme_key"]
    bob_http = member(app, acme, "bob@acme.org")
    carol_http = member(app, acme, "carol@acme.org")
    bob, carol = Paired(app, bob_http), Paired(app, carol_http)
    listed = bob_http.get("/v1/runners").json()["data"]
    assert sorted((x["account"]["email"], x["mine"]) for x in listed) == [("bob@acme.org", True), ("carol@acme.org", False)]

    r = carol_http.delete(f"/v1/runners/{bob.id}", headers=H)                # another member: no
    assert r.status_code == 403 and err(r) == "forbidden"
    r = acme_key.delete(f"/v1/runners/{bob.id}")                             # an API key: no
    assert r.status_code == 403 and err(r) == "forbidden"
    r = zed.delete(f"/v1/runners/{bob.id}", headers=H)                       # another tenant: it does not exist
    assert r.status_code == 404 and err(r) == "not_found"
    assert acme.delete("/v1/runners/nope", headers=H).status_code == 404
    assert bob.claim() is None

    job_id = bob.submit()
    assert bob.claim()["id"] == job_id
    assert bob_http.delete(f"/v1/runners/{bob.id}", headers=H).status_code == 204      # the owner
    assert job_row(job_id).status == "failed" and job_row(job_id).error_code == "runner_lost"
    r = bob.http.post(f"/v1/runner/jobs/{job_id}/complete", json={"result": RENDER})
    assert r.status_code == 401 and err(r) == "runner_revoked"
    assert bob_http.delete(f"/v1/runners/{bob.id}", headers=H).status_code == 404      # already revoked
    assert [x["account"]["email"] for x in acme.get("/v1/runners").json()["data"]] == ["carol@acme.org"]

    assert acme.delete(f"/v1/runners/{carol.id}", headers=H).status_code == 204        # a tenant admin
    # after a revoke the person can pair again
    again = Paired(app, bob_http)
    assert again.id != bob.id and again.claim() is None
    assert admin.delete(f"/v1/runners/{again.id}", headers={**H, "X-Tenant": "acme"}).status_code == 204   # platform admin

    # the runner revokes itself (scraper0 agent unpair)
    mine = Paired(app, acme)
    assert mine.http.delete("/v1/runner/me").status_code == 204
    r = mine.http.get("/v1/runner/me")
    assert r.status_code == 401 and err(r) == "runner_revoked"

    # a revoked pending code cannot be used
    pending = carol_http.post("/v1/runners", json={}, headers=H).json()["data"]
    assert acme.delete(f"/v1/runners/{pending['runner']['id']}", headers=H).status_code == 204
    r = TestClient(app).post("/v1/runner/pair", json={"code": pending["pairing_code"], "protocol": 1})
    assert r.status_code == 404 and err(r) == "pairing_code_invalid"


# ------------------------------------------------------------------ logging

def fresh_loggers(monkeypatch):
    """Give the runner modules new logger proxies. A test that ran `scraper0.cli.main` earlier in the process
    configured structlog with cache_logger_on_first_use=True, and a logger cached then keeps its old processors:
    `capture_logs()` would see nothing from it. A new proxy binds again, inside the capture."""
    from scraper0.api import app as api_app
    monkeypatch.setattr(api_app, "log", structlog.get_logger("scraper0.http"))
    monkeypatch.setattr(runners, "log", structlog.get_logger(runners.__name__))


def test_token_and_code_never_reach_the_logs(world, capsys, caplog, monkeypatch):
    app, acme = world["app"], world["acme"]
    fresh_loggers(monkeypatch)
    with structlog.testing.capture_logs() as logs:
        asha = Paired(app, acme, "Asha's MacBook")
        TestClient(app).post("/v1/runner/pair", json={"code": asha.code, "protocol": 1})      # a used code
        TestClient(app).get("/v1/runner/me", headers={"Authorization": "Bearer s0r_wrong-token-value"})
        asha.http.get("/v1/runner/me")
        ok = asha.submit()
        asha.claim()
        asha.http.post(f"/v1/runner/jobs/{ok}/progress", json={"message": "rendering"})
        asha.http.post(f"/v1/runner/jobs/{ok}/complete", json={"result": RENDER, "duration_ms": 12})
        bad = asha.submit()
        asha.claim()
        asha.http.post(f"/v1/runner/jobs/{bad}/fail", json={"error": {"code": "url_blocked", "message": "no"}})
        set_runner(asha.id, last_seen_at=now() - timedelta(minutes=5))
        with pytest.raises(SiteError):
            runners.resolve_account(asha.tenant_id, "a@acme.org")
        acme.delete(f"/v1/runners/{asha.id}", headers=H)
    out = capsys.readouterr()
    text = json.dumps(logs, default=str) + out.out + out.err + caplog.text
    names = [e["event"] for e in logs]
    for expected in ("runner_paired", "runner_claimed", "runner_job_done", "local_call_refused", "runner_revoked"):
        assert expected in names, names
    for secret in (asha.token, asha.token[4:], asha.code, asha.code.replace("-", ""), sha256(asha.token),
                   "s0r_wrong-token-value", RENDER["html"]):
        assert secret not in text
    done = [e for e in logs if e["event"] == "runner_job_done"]
    assert [(e["job_id"], e["status"], e["error_code"]) for e in done] == [(ok, "succeeded", None),
                                                                           (bad, "failed", "url_blocked")]
    assert done[0]["duration_ms"] == 12 and done[0]["result_bytes"] == len(json.dumps(RENDER).encode())
    claimed = [e for e in logs if e["event"] == "runner_claimed"]
    assert claimed[0]["job_id"] == ok and claimed[0]["runner_id"] == asha.id and claimed[0]["queued_ms"] >= 0
    refused = [e for e in logs if e["event"] == "local_call_refused"]
    assert refused[0]["code"] == "runner_offline"

    # the access log skips the claim poll (one line every 3 s per runner otherwise), and only that
    paths = [(e["method"], e["path"]) for e in logs if e["event"] == "http"]
    assert ("POST", "/v1/runner/claim") not in paths
    assert ("GET", "/v1/runner/me") in paths and ("POST", "/v1/runner/pair") in paths


def test_access_log_skips_only_the_claims_that_answer_200(world, monkeypatch):
    app = world["app"]
    fresh_loggers(monkeypatch)
    asha = Paired(app, world["acme"])

    def claim_lines(logs):
        return [e["status"] for e in logs if e["event"] == "http" and e["path"] == "/v1/runner/claim"]

    with structlog.testing.capture_logs() as logs:
        assert asha.claim() is None                                   # 200, nothing to claim
        job_id = asha.submit()
        assert asha.claim()["id"] == job_id                           # 200, a job: the handler logs runner_claimed
    assert claim_lines(logs) == [] and [e["event"] for e in logs].count("runner_claimed") == 1

    with structlog.testing.capture_logs() as logs:
        anon = TestClient(app)
        assert anon.post("/v1/runner/claim", json={"protocol": 1}).status_code == 401
        assert anon.post("/v1/runner/claim", json={"protocol": 1},
                         headers={"Authorization": "Bearer s0r_wrong-token-value"}).status_code == 401
        assert asha.http.post("/v1/runner/claim", json={"protocol": 0}).status_code == 426
        assert asha.http.post("/v1/runner/claim", json={"wait_s": 99, "protocol": 1}).status_code == 422
        with session_scope() as s:
            s.get(Tenant, asha.tenant_id).status = "suspended"
        assert asha.http.post("/v1/runner/claim", json={"protocol": 1}).status_code == 403
        with session_scope() as s:
            s.get(Tenant, asha.tenant_id).status = "active"
        monkeypatch.setattr(runners, "claim", lambda *a, **kw: 1 / 0)
        crash = TestClient(app, headers={"Authorization": f"Bearer {asha.token}"}, raise_server_exceptions=False)
        assert crash.post("/v1/runner/claim", json={"protocol": 1}).status_code == 500
        monkeypatch.setattr(runners, "claim", lambda *a, **kw: (_ for _ in ()).throw(SiteError(503, "busy", "later")))
        assert asha.http.post("/v1/runner/claim", json={"protocol": 1}).status_code == 503
        assert anon.get("/v1/runner/claim").status_code == 405        # not the poll: logged like any request
    assert claim_lines(logs) == [401, 401, 426, 422, 403, 503, 405]
    # a crash never reaches the access-log line (for any route): the app logs it as `unhandled`, with the path
    assert [e["path"] for e in logs if e["event"] == "unhandled"] == ["/v1/runner/claim"]
    text = json.dumps(logs, default=str)
    assert asha.token not in text and "s0r_wrong-token-value" not in text


# ------------------------------------------------------------------ data model

def test_new_columns_default_to_cloud_and_null(world):
    with session_scope() as s:
        s.add(Site(site_id="example-com", base_url="https://example.com", name="example.com"))
        s.flush()
        a = SiteAction(site_id="example-com", name="x", kind="read")
        s.add(a)
        s.flush()
        action_id = a.id
        s.expire_all()
        assert s.get(SiteAction, action_id).run_on == "cloud"
        seeded = s.scalars(select(SiteAction)).all()      # the seeded actions too: LinkedIn plan actions are local
        assert any(x.site_id == "linkedin-com" for x in seeded)
        assert all(x.run_on == ("local" if x.site_id == "linkedin-com" else "cloud") for x in seeded)
    tenant_id = job_row(job_runner.submit("t1", "connector", {"connector": "X", "action": "Y"})).tenant_id
    with session_scope() as s:
        j = s.scalars(select(Job).where(Job.tenant_id == tenant_id)).one()
        assert (j.runner_user_id, j.runner_id, j.claim_deadline_at, j.error_code) == (None, None, None, None)


def test_runner_goes_with_its_person_and_settings_exist(world):
    st = get_settings()
    assert (st.runner_online_window_s, st.runner_claim_timeout_s, st.runner_lost_s, st.runner_pairing_ttl_s) == (
        45, 20, 60, 600)
    assert runners.TOKEN_PREFIX == "s0r_" and runners.PROTOCOL == 1
    assert runners.RUNNER_UNAVAILABLE == {"runner_offline", "runner_busy", "runner_lost", "runner_needs_login"}
    asha = Paired(world["app"], world["acme"])
    with session_scope() as s:           # ON DELETE CASCADE from users (and tenants)
        s.query(Membership).filter(Membership.user_id == asha.user_id).delete()
        s.delete(s.get(User, asha.user_id))
    with session_scope() as s:
        assert s.get(Runner, asha.id) is None


# ------------------------------------------------------------------ a waiting claim whose caller went away

def test_waiting_claim_of_a_gone_caller_takes_nothing_and_the_next_live_claim_gets_the_job(world, monkeypatch):
    monkeypatch.setattr(runners, "CLAIM_RECHECK_S", 0.05)
    asha = Paired(world["app"], world["acme"])
    gone, box = threading.Event(), {}

    def old_agent():                              # the long-poll claim of an agent that is then stopped
        t0 = time.monotonic()
        box["job"] = runners.claim(asha.id, 10, 1, gone.is_set)
        box["took"] = time.monotonic() - t0
    t = threading.Thread(target=old_agent)
    t.start()
    time.sleep(0.2)
    gone.set()                                    # Ctrl-C: its connection closed
    time.sleep(0.2)
    job_id = asha.submit()                        # submitted at once, before the old claim's 10 s ran out
    t.join(5)
    assert box["job"] is None and box["took"] < 2
    assert job_row(job_id).status == "queued" and job_row(job_id).runner_id is None
    got = asha.claim(wait_s=2)                    # the restarted agent's claim
    assert got["id"] == job_id
    j = job_row(job_id)
    assert (j.status, j.runner_id, j.attempts) == ("running", asha.id, 1)


def test_a_job_claimed_for_a_caller_found_gone_goes_back_to_the_queue(world):
    asha = Paired(world["app"], world["acme"])
    job_id = asha.submit()
    before = job_row(job_id)
    checks = []

    def gone():                                   # alive at the check, gone by the time the job would be sent
        checks.append(1)
        return len(checks) > 1
    assert runners.claim(asha.id, 0, 1, gone) is None
    j = job_row(job_id)
    assert (j.status, j.runner_id, j.attempts, j.started_at, j.heartbeat_at) == ("queued", None, 0, None, None)
    assert j.input == before.input and j.progress == before.progress
    assert any("went away" in (e.get("message") or "") for e in events(job_id, "progress"))
    got = asha.claim()
    assert got["id"] == job_id and job_row(job_id).attempts == 1
    assert runners.complete(asha.id, job_id, RENDER, 1) == "succeeded"


def test_a_newer_claim_of_the_same_runner_supersedes_an_older_waiting_one(world, monkeypatch):
    monkeypatch.setattr(runners, "CLAIM_RECHECK_S", 0.05)
    asha = Paired(world["app"], world["acme"])
    box = {}

    def poll(name):
        t0 = time.monotonic()
        box[name] = runners.claim(asha.id, 10)
        box[name + "_took"] = time.monotonic() - t0
    old = threading.Thread(target=poll, args=("old",))
    old.start()
    time.sleep(0.2)
    new = threading.Thread(target=poll, args=("new",))
    new.start()
    old.join(3)
    assert not old.is_alive() and box["old"] is None and box["old_took"] < 2   # gave way, took nothing
    job_id = asha.submit()
    new.join(5)
    assert box["new"]["id"] == job_id


def test_claim_route_gives_up_when_the_connection_closes(world, monkeypatch):
    """Over ASGI: a long-poll claim whose client disconnects returns without taking the job queued afterwards."""
    import asyncio

    import anyio
    monkeypatch.setattr(runners, "CLAIM_RECHECK_S", 0.05)
    app = world["app"]
    asha = Paired(app, world["acme"])
    body = json.dumps({"wait_s": 10, "protocol": 1, "agent_version": "0.1.0"}).encode()
    scope = {"type": "http", "asgi": {"version": "3.0"}, "http_version": "1.1", "method": "POST", "scheme": "http",
             "path": "/v1/runner/claim", "raw_path": b"/v1/runner/claim", "query_string": b"", "root_path": "",
             "headers": [(b"host", b"testserver"), (b"content-type", b"application/json"),
                         (b"content-length", str(len(body)).encode()),
                         (b"authorization", f"Bearer {asha.token}".encode())],
             "client": ("127.0.0.1", 50000), "server": ("testserver", 80)}
    sent, out = [], {}

    async def run():
        closed = asyncio.Event()
        state = {"body_sent": False}

        async def receive():                                      # as uvicorn's: a set event returns at once
            if not state["body_sent"]:
                state["body_sent"] = True
                return {"type": "http.request", "body": body, "more_body": False}
            await closed.wait()
            return {"type": "http.disconnect"}

        async def send(message):
            sent.append(message)

        async def disconnect_soon():
            await anyio.sleep(0.3)
            closed.set()
            out["job_id"] = await anyio.to_thread.run_sync(asha.submit)
        t0 = time.monotonic()
        async with anyio.create_task_group() as tg:
            tg.start_soon(disconnect_soon)
            await app(scope, receive, send)
        out["took"] = time.monotonic() - t0
    anyio.run(run)
    assert out["took"] < 5                                        # not the full 10 s
    j = job_row(out["job_id"])
    assert j.status == "queued" and j.runner_id is None           # the dead claim did not take it
    assert asha.claim()["id"] == out["job_id"]                    # the next live claim does
