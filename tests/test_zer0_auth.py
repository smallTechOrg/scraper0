"""Sign in with Google via Zer0 (contract v1 part B) against the fake issuer in tests/zer0_fake.py."""
import base64
import hashlib
import time
from urllib.parse import parse_qs, urlparse

import pytest
from cryptography.hazmat.primitives.asymmetric import rsa
from fastapi.testclient import TestClient
from sqlalchemy import select
from zer0_fake import CLIENT_ID, ISSUER, TENANT, sign, sign_in, start_and_callback

from scraper0.config import get_settings
from scraper0.db.models import Membership, Tenant, User
from scraper0.db.session import session_scope

H = {"X-Requested-With": "scraper0"}


@pytest.fixture
def app():
    from scraper0.api.app import create_app
    return create_app(run_startup=False)


def error_of(r) -> str:
    assert r.status_code == 303 and r.headers["location"].startswith("/login?"), (r.status_code, r.headers)
    return parse_qs(urlparse(r.headers["location"]).query)["error"][0]


def test_start_redirects_to_zer0_with_pkce(app):
    c = TestClient(app)
    r = c.get("/auth/zer0/start", params={"next": "/app/jobs"}, follow_redirects=False)
    assert r.status_code == 303 and r.headers["cache-control"] == "no-store"
    url = urlparse(r.headers["location"])
    assert f"{url.scheme}://{url.netloc}{url.path}" == f"{ISSUER}/oauth2/authorize"
    q = {k: v[0] for k, v in parse_qs(url.query).items()}
    assert q["response_type"] == "code" and q["client_id"] == CLIENT_ID and q["tenant"] == TENANT
    assert q["redirect_uri"] == "http://testserver/auth/zer0/callback"
    assert q["scope"] == "openid email profile" and q["code_challenge_method"] == "S256"
    assert len(q["code_challenge"]) == 43 and q["state"] and q["nonce"]
    cookie = r.headers["set-cookie"]
    assert "s0_zer0_auth=" in cookie and "HttpOnly" in cookie and "Path=/auth/zer0" in cookie
    assert q["state"] not in cookie and q["nonce"] not in cookie          # sealed, not readable


def test_config_and_disabled(app, monkeypatch):
    assert TestClient(app).get("/v1/auth/config").json()["data"] == {"google_sign_in": True}
    monkeypatch.setattr(get_settings(), "zer0_issuer", None)
    c = TestClient(app)
    assert c.get("/v1/auth/config").json()["data"] == {"google_sign_in": False}
    assert c.get("/auth/zer0/start", follow_redirects=False).json()["error"]["code"] == "zer0_disabled"


def test_refuses_to_start_without_zer0_outside_local(monkeypatch):
    from scraper0.api.app import create_app
    st = get_settings()
    monkeypatch.setattr(st, "env", "production")
    monkeypatch.setattr(st, "zer0_client_secret", None)
    with pytest.raises(RuntimeError, match="SCRAPER0_ZER0_CLIENT_SECRET"):
        create_app(run_startup=False)


def test_admin_role_is_platform_admin_and_session_works(app, zer0):
    c = sign_in(app, "Admin@SmallTech.in", "admin", name="Admin", next_path="/admin")
    me = c.get("/v1/auth/me").json()["data"]
    assert me["user"]["email"] == "admin@smalltech.in" and me["user"]["is_platform_admin"] and me["zer0_role"] == "admin"
    assert c.post("/v1/admin/tenants", json={"slug": "acme"}, headers=H).status_code == 201
    assert "s0_zer0_auth" not in c.cookies                    # the pending cookie is gone
    assert c.post("/v1/auth/logout", headers=H).status_code == 204
    assert c.get("/v1/auth/me").status_code == 401


def test_roles_follow_zer0_at_every_sign_in(app):
    c = sign_in(app, "sai@smalltech.in", "admin", sub="u_sai")
    assert c.get("/v1/auth/me").json()["data"]["user"]["is_platform_admin"]
    c = sign_in(app, "sai@smalltech.in", "editor", sub="u_sai")
    me = c.get("/v1/auth/me").json()["data"]
    assert not me["user"]["is_platform_admin"] and me["tenants"] == []
    assert c.get("/v1/admin/tenants").status_code == 403


def test_viewer_is_read_only(app):
    admin = sign_in(app, "admin@smalltech.in", "admin")
    t = admin.post("/v1/admin/tenants", json={"slug": "acme", "admin_email": "vi@smalltech.in"}, headers=H).json()
    assert t["data"]["admin"]["email"] == "vi@smalltech.in"
    v = sign_in(app, "vi@smalltech.in", "viewer")
    assert v.get("/v1/members").status_code == 200
    r = v.post("/v1/api-keys", json={"name": "k"}, headers=H)
    assert r.status_code == 403 and r.json()["error"]["code"] == "read_only"
    assert v.post("/v1/auth/logout", headers=H).status_code == 204       # signing out still works


def test_no_role_is_refused(app):
    _, r = start_and_callback(TestClient(app), _fake(), "nobody@smalltech.in", None)
    assert error_of(r) == "no_access"
    with session_scope() as s:
        assert s.scalar(select(User).where(User.email == "nobody@smalltech.in")) is None


def test_zer0_access_denied(app):
    c = TestClient(app)
    r = c.get("/auth/zer0/start", follow_redirects=False)
    state = parse_qs(urlparse(r.headers["location"]).query)["state"][0]
    assert error_of(c.get("/auth/zer0/callback", params={"error": "access_denied", "state": state},
                          follow_redirects=False)) == "no_access"


def test_existing_user_is_linked_by_email_and_keeps_memberships(app):
    with session_scope() as s:
        t = Tenant(slug="hashtaglocal", name="hashtaglocal")
        u = User(email="vivek@smalltech.in", name="")
        s.add_all([t, u])
        s.flush()
        s.add(Membership(user_id=u.id, tenant_id=t.id, role="admin"))
        uid = u.id
    c = sign_in(app, "vivek@smalltech.in", "editor", sub="u_vivek", name="Vivek")
    me = c.get("/v1/auth/me").json()["data"]
    assert me["user"]["id"] == uid and me["user"]["name"] == "Vivek"
    assert [(x["slug"], x["role"]) for x in me["tenants"]] == [("hashtaglocal", "admin")]
    assert c.post("/v1/api-keys", json={"name": "k"}, headers=H).status_code == 201     # still a tenant admin
    with session_scope() as s:
        u = s.get(User, uid)
        assert (u.zer0_tenant, u.zer0_sub) == (TENANT, "u_vivek")
    # a different Zer0 account with the same email is refused
    _, r = start_and_callback(TestClient(app), _fake(), "vivek@smalltech.in", "editor", sub="u_other")
    assert error_of(r) == "conflict"


@pytest.fixture
def auto_join(monkeypatch):
    st = get_settings()
    monkeypatch.setattr(st, "zer0_auto_join_tenant", "smalltech")
    monkeypatch.setattr(st, "zer0_auto_join_domain", "smalltech.in")
    with session_scope() as s:
        s.add(Tenant(slug="smalltech", name="smallTech"))


def _tenants(c):
    return [(x["slug"], x["role"]) for x in c.get("/v1/auth/me").json()["data"]["tenants"]]


def test_auto_join_new_editor_becomes_member(app, auto_join):
    c = sign_in(app, "New@SmallTech.in", "editor", sub="u_new")
    assert _tenants(c) == [("smalltech", "member")]
    assert c.post("/v1/api-keys", json={"name": "k"}, headers=H).status_code == 403      # member, not tenant admin
    assert c.get("/v1/members").status_code == 200


def test_auto_join_only_editors_in_the_domain(app, auto_join):
    assert _tenants(sign_in(app, "v@smalltech.in", "viewer", sub="u_v")) == []
    assert _tenants(sign_in(app, "x@other.com", "editor", sub="u_x")) == []
    with session_scope() as s:
        assert s.scalar(select(Membership).join(Tenant).where(Tenant.slug == "smalltech")) is None


def test_auto_join_keeps_existing_roles_and_runs_once(app, auto_join):
    with session_scope() as s:
        t = s.scalar(select(Tenant).where(Tenant.slug == "smalltech"))
        h = Tenant(slug="hashtaglocal", name="hashtaglocal")
        a = User(email="boss@smalltech.in", name="")
        b = User(email="vivek@smalltech.in", name="")
        s.add_all([h, a, b])
        s.flush()
        s.add_all([Membership(user_id=a.id, tenant_id=t.id, role="admin"),
                   Membership(user_id=b.id, tenant_id=h.id, role="admin")])
    assert _tenants(sign_in(app, "boss@smalltech.in", "editor", sub="u_boss")) == [("smalltech", "admin")]
    c = sign_in(app, "vivek@smalltech.in", "editor", sub="u_vivek")
    assert sorted(_tenants(c)) == [("hashtaglocal", "admin"), ("smalltech", "member")]
    # a tenant admin removes them; the next sign-in does not add them back
    with session_scope() as s:
        u = s.scalar(select(User).where(User.email == "vivek@smalltech.in"))
        t = s.scalar(select(Tenant).where(Tenant.slug == "smalltech"))
        s.delete(s.get(Membership, (u.id, t.id)))
    assert _tenants(sign_in(app, "vivek@smalltech.in", "editor", sub="u_vivek")) == [("hashtaglocal", "admin")]


def test_auto_join_missing_tenant_or_unset_is_harmless(app, monkeypatch):
    monkeypatch.setattr(get_settings(), "zer0_auto_join_tenant", "nope")
    assert _tenants(sign_in(app, "a1@smalltech.in", "editor", sub="u_a1")) == []
    monkeypatch.setattr(get_settings(), "zer0_auto_join_tenant", None)
    assert _tenants(sign_in(app, "a2@smalltech.in", "editor", sub="u_a2")) == []


def test_state_mismatch_and_missing_pending(app):
    c = TestClient(app)
    r = c.get("/auth/zer0/start", follow_redirects=False)
    code, _ = _fake().issue_code(r.headers["location"], email="a@smalltech.in", role="admin")
    assert error_of(c.get("/auth/zer0/callback", params={"code": code, "state": "wrong"},
                          follow_redirects=False)) == "start_again"
    assert error_of(TestClient(app).get("/auth/zer0/callback", params={"code": code, "state": "x"},
                                        follow_redirects=False)) == "start_again"


def test_bogus_code_is_refused(app):
    c = TestClient(app)
    r = c.get("/auth/zer0/start", follow_redirects=False)
    state = parse_qs(urlparse(r.headers["location"]).query)["state"][0]
    assert error_of(c.get("/auth/zer0/callback", params={"code": "bogus", "state": state},
                          follow_redirects=False)) == "exchange_failed"
    assert "s0_session" not in c.cookies


def test_pkce_verifier_is_sent(app, zer0):
    """The fake token endpoint checks BASE64URL(SHA256(verifier)) == challenge: a wrong challenge fails."""
    c = TestClient(app)
    r = c.get("/auth/zer0/start", follow_redirects=False)
    code, state = zer0.issue_code(r.headers["location"], email="a@smalltech.in", role="admin")
    zer0.codes[code]["challenge"] = base64.urlsafe_b64encode(hashlib.sha256(b"other").digest()).decode().rstrip("=")
    assert error_of(c.get("/auth/zer0/callback", params={"code": code, "state": state},
                          follow_redirects=False)) == "exchange_failed"


@pytest.mark.parametrize("claims,expected", [
    ({"aud": "sales0"}, "invalid_token"),
    ({"iss": "https://evil.test"}, "invalid_token"),
    ({"exp": int(time.time()) - 300, "iat": int(time.time()) - 600}, "invalid_token"),
    ({"exp": int(time.time()) + 3000}, "invalid_token"),             # lifetime > 10 min
    ({"nonce": "other"}, "invalid_token"),
    ({"tenant": "acme"}, "tenant"),
    ({"email_verified": False}, "email"),
])
def test_id_token_checks(app, zer0, claims, expected):
    zer0.override = claims
    _, r = start_and_callback(TestClient(app), zer0, "a@smalltech.in", "admin")
    assert error_of(r) == expected


def test_bad_signature_and_unknown_kid(app, zer0):
    other = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    now = int(time.time())
    zer0.raw_token = sign({"iss": ISSUER, "aud": CLIENT_ID, "sub": "u1", "tenant": TENANT, "nonce": "n",
                           "roles": ["admin"], "iat": now, "exp": now + 300}, key=other)
    _, r = start_and_callback(TestClient(app), zer0, "a@smalltech.in", "admin")
    assert error_of(r) == "invalid_token"
    zer0.raw_token = None
    fetches = zer0.jwks_fetches
    zer0.kid = "k2"                                       # Zer0 rotated its key: one refetch, then it verifies
    sign_in(app, "a@smalltech.in", "admin")
    assert zer0.jwks_fetches == fetches + 1


def test_open_redirect_is_not_possible(app, zer0):
    for bad in ("https://evil.test/", "//evil.test", "/\\evil.test"):
        c, r = start_and_callback(TestClient(app), zer0, "a@smalltech.in", "admin", next_path=bad)
        assert r.headers["location"] == "/app"


def test_password_endpoints_are_gone(app):
    c = TestClient(app)
    for path in ("/v1/auth/login", "/v1/auth/accept-invite", "/v1/auth/password"):
        assert c.post(path, json={}).status_code == 404


def test_migration_0003_keeps_data_and_turns_invites_into_members(tmp_path, monkeypatch):
    """Upgrade a 0002 database: passwords and sessions go, users / tenants / providers / jobs stay, a pending invite
    becomes a membership."""
    from alembic import command
    from alembic.config import Config
    from sqlalchemy import create_engine, text

    from scraper0.config import REPO_ROOT
    eng = create_engine(f"sqlite:///{tmp_path}/m.db")
    cfg = Config(str(REPO_ROOT / "alembic.ini"))
    cfg.set_main_option("script_location", str(REPO_ROOT / "migrations"))
    cfg.attributes["connection_engine"] = eng
    command.upgrade(cfg, "0002")
    with eng.begin() as c:
        c.execute(text("INSERT INTO tenants (id, slug, name, status, monthly_ai_budget_usd, created_at) "
                       "VALUES ('t1', 'hashtaglocal', 'hashtaglocal', 'active', 20, '2026-11-26 00:00:00')"))
        c.execute(text("INSERT INTO users (id, email, name, password_hash, is_platform_admin, created_at) "
                       "VALUES ('u1', 'admin@smalltech.in', 'Admin', '$argon2id$x', 1, '2026-11-26 00:00:00')"))
        c.execute(text("INSERT INTO sessions (id, user_id, expires_at, created_at) "
                       "VALUES ('s1', 'u1', '2099-01-01 00:00:00', '2026-11-26 00:00:00')"))
        c.execute(text("INSERT INTO invites (id, email, tenant_id, role, token_hash, expires_at, created_at) VALUES "
                       "('i1', 'vivek@smalltech.in', 't1', 'admin', 'h1', '2099-01-01 00:00:00', '2026-11-26 00:00:00'),"
                       "('i2', 'old@smalltech.in', 't1', 'admin', 'h2', '2020-01-01 00:00:00', '2019-12-26 00:00:00')"))
    command.upgrade(cfg, "0004")
    with eng.begin() as c:
        users = {r.email: r for r in c.execute(text("SELECT * FROM users"))}
        assert set(users) == {"admin@smalltech.in", "vivek@smalltech.in"}            # expired invite ignored
        assert users["admin@smalltech.in"].password_hash is None and users["admin@smalltech.in"].is_platform_admin
        assert c.execute(text("SELECT count(*) FROM sessions")).scalar() == 0
        assert c.execute(text("SELECT role FROM memberships WHERE user_id = :u"),
                         {"u": users["vivek@smalltech.in"].id}).scalar() == "admin"
        assert c.execute(text("SELECT count(*) FROM tenants")).scalar() == 1
    command.upgrade(cfg, "head")                     # 0005: the password_hash column is gone, the rows stay
    with eng.begin() as c:
        cols = {r[1] for r in c.execute(text("PRAGMA table_info(users)"))}
        assert "password_hash" not in cols and "zer0_sub" in cols
        assert c.execute(text("SELECT count(*) FROM users")).scalar() == 2
    command.downgrade(cfg, "0002")
    command.upgrade(cfg, "head")


def _fake():
    import zer0_fake
    return zer0_fake.CURRENT
