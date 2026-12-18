"""POST /mcp (SMA-128): bearer token, X-Zer0-Identity (contract A) and the read-only tools, against the fake issuer."""
import time
import uuid
from datetime import datetime, timedelta, timezone

import pytest
from cryptography.hazmat.primitives.asymmetric import rsa
from fastapi.testclient import TestClient
from pydantic import SecretStr
from zer0_fake import ISSUER, TENANT, sign

from scraper0.config import get_settings
from scraper0.db.models import Item, Job, Membership, Site, SiteAction, Tenant, User
from scraper0.db.session import session_scope

TOKEN = "mcp-test-token-0123456789abcdef"
AUTH = {"Authorization": f"Bearer {TOKEN}"}
APP_URL = "https://scraper0.example"


@pytest.fixture
def client(monkeypatch):
    from scraper0.api.app import create_app
    st = get_settings()
    monkeypatch.setattr(st, "mcp_token", SecretStr(TOKEN))
    monkeypatch.setattr(st, "public_url", APP_URL)
    return TestClient(create_app(run_startup=False))


def identity(role="viewer", sub="u_vi", email="vi@smalltech.in", **override) -> str:
    now = int(time.time())
    claims = {"iss": ISSUER, "aud": "scraper0", "sub": sub, "email": email, "name": "Vi", "tenant": TENANT,
              "roles": [role] if role else [], "typ": "zer0-identity", "iat": now, "exp": now + 300,
              "jti": uuid.uuid4().hex}
    claims.update(override)
    return sign(claims)


def rpc(c, method, params=None, headers=None, id_=1):
    body = {"jsonrpc": "2.0", "id": id_, "method": method, "params": params or {}}
    return c.post("/mcp", json=body, headers={**AUTH, **(headers or {})})


def call(c, name, args=None, token=None):
    r = rpc(c, "tools/call", {"name": name, "arguments": args or {}},
            {"X-Zer0-Identity": token} if token else None)
    assert r.status_code == 200, r.text
    return r.json()["result"]


def ok(result) -> dict:
    assert result["isError"] is False, result
    return result["structuredContent"]


def err(result) -> str:
    assert result["isError"] is True, result
    import json
    return json.loads(result["content"][0]["text"])["error"]


@pytest.fixture
def data():
    """Two tenants; vi (viewer) is in acme only. A shared site with items, jobs in both tenants."""
    t0 = datetime(2026, 12, 1, tzinfo=timezone.utc)
    with session_scope() as s:
        acme = Tenant(id="t_acme", slug="acme", name="Acme")
        other = Tenant(id="t_other", slug="other", name="Other")
        s.add_all([acme, other])
        s.add(User(id="u1", email="vi@smalltech.in", name="Vi"))
        s.flush()
        s.add(Membership(user_id="u1", tenant_id="t_acme", role="member"))
        s.add(Site(site_id="karmana-in", base_url="https://karmana.in", name="Karmana"))
        s.add(Site(site_id="smartoneblr-com", base_url="https://smartoneblr.com", name="SmartOne BLR"))
        s.flush()
        s.add(SiteAction(site_id="karmana-in", name="fetch_events", kind="read", mode="list", status="locked",
                         locked_version=2, last_item_count=2, consecutive_failures=0))
        s.add(SiteAction(site_id="smartoneblr-com", name="report_issue", kind="write", mode="write", status="draft",
                         implementation="learned",
                         input_schema={"type": "object", "properties": {"input": {}, "auth": {
                             "type": "object", "properties": {"username": {}, "password": {}}}}}))
        for n in range(3):
            s.add(Item(id=f"itm_{n}", site_id="karmana-in", action="fetch_events", entity_key="event",
                       item_key=f"https://karmana.in/e/{n}", content_hash=str(n),
                       data={"title": f"Event {n}", "link": f"https://karmana.in/e/{n}", "_meta": {"x": 1},
                             "description": "x" * 1000},
                       first_seen_at=t0 + timedelta(days=n), last_seen_at=t0 + timedelta(days=n),
                       updated_at=t0 + timedelta(days=n)))
        s.add(Item(id="itm_private", site_id="karmana-in", action="fetch_events", entity_key="t_other:ngo",
                   item_key="k", content_hash="h", data={"name": "secret ngo"}, first_seen_at=t0,
                   last_seen_at=t0, updated_at=t0))
        s.add(Job(id="j_acme", tenant_id="t_acme", kind="site_refresh", status="succeeded",
                  input={"site_id": "karmana-in", "action": "fetch_events"},
                  result={"count": 3, "stored": {"created": 3, "updated": 0, "unchanged": 0}}, created_at=t0))
        s.add(Job(id="j_write", tenant_id="t_acme", kind="site_write", status="failed",
                  input={"site_id": "smartoneblr-com", "action": "report_issue", "auth_enc": "gAAAA-ciphertext",
                         "input": {"phone": "9999999999"}}, error="login failed", created_at=t0 + timedelta(days=1)))
        s.add(Job(id="j_other", tenant_id="t_other", kind="site_refresh", status="succeeded",
                  input={"site_id": "karmana-in", "action": "fetch_events"}, created_at=t0))


# ---------------------------------------------------------------------- transport + bearer

def test_no_token_configured_is_always_401(monkeypatch):
    from scraper0.api.app import create_app
    monkeypatch.setattr(get_settings(), "mcp_token", None)
    c = TestClient(create_app(run_startup=False))
    assert c.post("/mcp", json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"}).status_code == 401
    assert c.post("/mcp", json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"},
                  headers={"Authorization": "Bearer "}).status_code == 401


def test_wrong_or_missing_bearer_is_401(client):
    body = {"jsonrpc": "2.0", "id": 1, "method": "tools/list"}
    assert client.post("/mcp", json=body).status_code == 401
    r = client.post("/mcp", json=body, headers={"Authorization": "Bearer nope"})
    assert r.status_code == 401 and r.headers["www-authenticate"] == "Bearer"
    assert client.post("/mcp", json=body, headers={"Authorization": f"Basic {TOKEN}"}).status_code == 401


def test_several_tokens_allowed(client, monkeypatch):
    monkeypatch.setattr(get_settings(), "mcp_token", SecretStr(f"other-token, {TOKEN}"))
    assert rpc(client, "ping").json()["result"] == {}


def test_initialize_list_and_protocol(client):
    r = rpc(client, "initialize", {"protocolVersion": "2025-03-26"})
    res = r.json()["result"]
    assert res["protocolVersion"] == "2025-03-26" and res["serverInfo"]["name"] == "scraper0"
    assert res["capabilities"] == {"tools": {}}
    tools = rpc(client, "tools/list").json()["result"]["tools"]
    assert {t["name"] for t in tools} == {"list_sites", "list_actions", "list_jobs", "list_items", "monitoring"}
    assert all(t["annotations"] == {"readOnlyHint": True} for t in tools)
    assert all(t["inputSchema"]["properties"]["limit"]["maximum"] == 50 for t in tools if t["name"] != "monitoring")
    r = client.post("/mcp", json={"jsonrpc": "2.0", "method": "notifications/initialized"}, headers=AUTH)
    assert r.status_code == 202
    assert rpc(client, "nope").json()["error"]["code"] == -32601
    assert client.post("/mcp", content=b"{", headers=AUTH).status_code == 400
    assert client.post("/mcp", json=[{"jsonrpc": "2.0"}], headers=AUTH).status_code == 400
    assert client.get("/mcp").status_code == 405


# ---------------------------------------------------------------------- identity (contract A)

def test_call_without_identity_is_refused(client, data):
    assert "no Zer0 identity" in err(call(client, "list_sites"))


@pytest.mark.parametrize("override, words", [
    ({"aud": "sales0"}, "another application"),
    ({"iss": "https://evil.test"}, "not issued"),
    ({"exp": int(time.time()) - 600, "iat": int(time.time()) - 700}, "expired"),
    ({"typ": "id"}, "not a zer0 identity"),
    ({"iat": int(time.time()), "exp": int(time.time()) + 3600}, "lives longer"),
])
def test_invalid_identity_is_refused(client, data, override, words):
    assert words in err(call(client, "list_sites", token=identity(**override))).lower()


def test_wrong_tenant_and_no_role_and_bad_signature(client, data):
    assert "for this organisation" in err(call(client, "list_sites", token=identity(tenant="other-co")))
    assert "don't have access to scraper0" in err(call(client, "list_sites", token=identity(role=None)))
    other_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    now = int(time.time())
    forged = sign({"iss": ISSUER, "aud": "scraper0", "sub": "x", "tenant": TENANT, "roles": ["admin"],
                   "typ": "zer0-identity", "iat": now, "exp": now + 60}, key=other_key)
    assert "signature" in err(call(client, "list_sites", token=forged))


def test_unknown_kid_refetches_once(client, data, zer0):
    before = zer0.jwks_fetches
    ok(call(client, "list_sites", token=identity()))
    zer0.kid = "k2"                                  # Zer0 rotated its key
    assert ok(call(client, "list_sites", token=sign(
        {"iss": ISSUER, "aud": "scraper0", "sub": "u_vi", "email": "vi@smalltech.in", "tenant": TENANT,
         "roles": ["viewer"], "typ": "zer0-identity", "iat": int(time.time()), "exp": int(time.time()) + 60},
        kid="k2")))["total"] == 2
    assert zer0.jwks_fetches == before + 2


def test_viewer_without_tenant_is_told_so(client, data):
    tok = identity(sub="u_new", email="new@smalltech.in")
    assert "not a member of any scraper0 tenant" in err(call(client, "list_sites", token=tok))


def test_identity_not_configured(client, data, monkeypatch):
    monkeypatch.setattr(get_settings(), "zer0_issuer", None)
    assert "cannot verify" in err(call(client, "list_sites", token=identity()))


# ---------------------------------------------------------------------- tools

def test_list_sites(client, data):
    res = ok(call(client, "list_sites", {"limit": 1}, identity()))
    assert res["total"] == 2 and res["truncated"] is True and len(res["sites"]) == 1
    site = res["sites"][0]
    assert site["site_id"] == "karmana-in" and site["url"] == f"{APP_URL}/app/sites/karmana-in"
    assert site["actions"] == [{"name": "fetch_events", "kind": "read", "status": "locked"}]
    res = ok(call(client, "list_sites", {"q": "smartone"}, identity()))
    assert [x["site_id"] for x in res["sites"]] == ["smartoneblr-com"] and res["truncated"] is False


def test_list_actions_never_shows_credentials(client, data):
    res = ok(call(client, "list_actions", {"kind": "write"}, identity()))
    a = res["actions"][0]
    assert a["name"] == "report_issue" and a["needs_login"] is True and res["total"] == 1
    assert "input_schema" not in a and a["url"] == f"{APP_URL}/app/sites/smartoneblr-com"
    assert ok(call(client, "list_actions", {"status": "locked"}, identity()))["actions"][0]["locked_version"] == 2
    assert "status must be one of" in err(call(client, "list_actions", {"status": "nope"}, identity()))


def test_list_jobs_is_tenant_scoped_and_hides_inputs(client, data):
    res = ok(call(client, "list_jobs", {}, identity()))
    assert {j["id"] for j in res["jobs"]} == {"j_acme", "j_write"} and res["total"] == 2
    assert res["jobs"][0]["id"] == "j_write"                   # newest first
    text = str(res)
    assert "gAAAA" not in text and "9999999999" not in text and "auth" not in text
    j = next(x for x in res["jobs"] if x["id"] == "j_acme")
    assert j["tenant"] == "acme" and j["items"] == 3 and j["stored"]["created"] == 3
    assert j["url"] == f"{APP_URL}/app/jobs/j_acme" and j["site_id"] == "karmana-in" and j["action"] == "fetch_events"
    # an admin sees every tenant
    assert ok(call(client, "list_jobs", {}, identity(role="admin", sub="u_admin", email="a@smalltech.in")))["total"] == 3
    # filters
    assert ok(call(client, "list_jobs", {"status": "failed"}, identity()))["total"] == 1
    assert ok(call(client, "list_jobs", {"site_id": "karmana-in"}, identity()))["total"] == 1
    assert ok(call(client, "list_jobs", {"from": "2026-12-02"}, identity()))["total"] == 1
    assert ok(call(client, "list_jobs", {"to": "2026-12-02"}, identity()))["total"] == 1
    assert "before" in err(call(client, "list_jobs", {"from": "2026-12-02", "to": "2026-12-01"}, identity()))
    assert "ISO date" in err(call(client, "list_jobs", {"from": "yesterday"}, identity()))


def test_list_items(client, data):
    res = ok(call(client, "list_items", {"limit": 2}, identity()))
    assert res["total"] == 3 and res["truncated"] is True and res["dates"] == "first_seen"
    first = res["items"][0]
    assert first["title"] == "Event 2" and first["link"] == "https://karmana.in/e/2"
    assert first["url"] == f"{APP_URL}/app/items?site=karmana-in&entity=event"
    assert "_meta" not in first["data"] and len(first["data"]["description"]) == 300
    assert ok(call(client, "list_items", {"from": "2026-12-02", "to": "2026-12-03T00:00:00Z"}, identity()))["total"] == 1
    assert ok(call(client, "list_items", {"q": "event 1"}, identity()))["total"] == 1
    # another tenant's own-entity items stay private; an admin sees them
    assert "secret ngo" not in str(ok(call(client, "list_items", {"limit": 50}, identity())))
    admin = identity(role="admin", sub="u_admin", email="a@smalltech.in")
    assert ok(call(client, "list_items", {}, admin))["total"] == 4


def test_limit_rules_and_stray_arguments(client, data):
    assert "limit must be" in err(call(client, "list_sites", {"limit": 0}, identity()))
    assert "limit must be" in err(call(client, "list_sites", {"limit": True}, identity()))
    assert len(ok(call(client, "list_items", {"limit": 500}, identity()))["items"]) == 3
    assert ok(call(client, "list_sites", {"audience": "x", "conversation": "y"}, identity()))["total"] == 2
    assert "Unknown tool" in err(call(client, "drop_tables", {}, identity()))


# ---------------------------------------------------------------------- /health

def test_health(client, monkeypatch):
    r = client.get("/health")
    assert r.status_code == 200 and r.json() == {"status": "ok", "version": "dev"}
    monkeypatch.setattr(get_settings(), "version", "3f2c1a9")
    assert client.get("/health").json() == {"status": "ok", "version": "3f2c1a9"}
    assert client.get("/api/health").json()["db"] == "ok"           # the old path stays for the deploy smoke test


def test_health_503_when_db_down(client, monkeypatch):
    from scraper0.api import routes_public

    def broken():
        raise RuntimeError("db down")
    monkeypatch.setattr(routes_public, "session_scope", broken)
    r = client.get("/health")
    assert r.status_code == 503 and r.json()["status"] == "error"


def test_monitoring_tool_is_platform_wide_and_never_shows_inputs(client, data):
    from scraper0.db.models import ActionVersion
    with session_scope() as s:
        a = s.query(SiteAction).filter_by(site_id="karmana-in").one()
        s.add(ActionVersion(action_id=a.id, version=2, status="locked", implementation_snapshot={"implementation": "learned"}))
        s.add(Job(id="j_v2", tenant_id="t_other", kind="site_refresh", status="succeeded",
                  input={"site_id": "karmana-in", "action": "fetch_events", "version": 2,
                         "trigger": {"by": "read", "via": "api_key", "key": "ci-key", "key_prefix": "s0_ab"}},
                  result={"version": 2, "count": 3, "stored": {"created": 2, "updated": 1, "unchanged": 0}},
                  created_at=datetime.now(timezone.utc)))
    res = ok(call(client, "monitoring", {"days": 30}, identity()))              # vi is only in acme: still sees other's run
    row = next(r for r in res["versions"] if r["version"] == 2)
    assert row["implementation"] == "recipe" and row["events_created"] == 2 and row["runs"] == 1
    assert row["started_by"] == [{"by": "read", "via": "api_key", "key": "ci-key", "runs": 1}]
    assert res["events_created_by_implementation"]["recipe"] == 2 and res["url"].startswith(APP_URL + "/app/monitoring")
    assert "s0_ab" not in str(res) and "9999999999" not in str(res)
    only = ok(call(client, "monitoring", {"site_id": "smartoneblr-com", "days": 0}, identity()))
    assert only["total"] == 1 and only["versions"][0]["other_runs"] == {"write": 1}      # the write job: counted, no input
    assert "days must be" in err(call(client, "monitoring", {"days": 9999}, identity()))
