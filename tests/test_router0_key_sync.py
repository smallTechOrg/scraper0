"""SCRAPER0_ROUTER0_API_KEY is the source of truth for every router0 AI-provider row (bootstrap.sync_router0_key)."""
import pytest
from pydantic import SecretStr

from scraper0 import bootstrap
from scraper0.config import get_settings
from scraper0.core.crypto import decrypt, encrypt
from scraper0.db.models import AIProvider, Tenant
from scraper0.db.session import session_scope

OLD, NEW = "r0-sk-old-personal-token-1234", "r0-sk-new-scraper0-token-5678"


@pytest.fixture
def rows():
    with session_scope() as s:
        t = Tenant(slug="hashtaglocal", name="hashtaglocal")
        s.add(t)
        s.flush()
        ids = {}
        for name, tenant_id, kind, value in [
            ("shared", None, "router0", encrypt(OLD)),
            ("tenant", t.id, "router0", encrypt(OLD)),
            ("current", t.id, "router0", encrypt(NEW)),
            ("garbled", t.id, "router0", "not-a-fernet-token"),
            ("legacy", t.id, "openai_compat", encrypt(OLD)),
        ]:
            p = AIProvider(tenant_id=tenant_id, name=name, kind=kind, model="m", api_key_enc=value,
                           enabled=kind == "router0")
            s.add(p)
            s.flush()
            ids[name] = p.id
    return ids


def keys(ids):
    with session_scope() as s:
        out = {}
        for name, pid in ids.items():
            try:
                out[name] = decrypt(s.get(AIProvider, pid).api_key_enc)
            except Exception:
                out[name] = None
        return out


def test_sync_writes_the_env_key_into_every_router0_row(rows, monkeypatch):
    logged = []
    monkeypatch.setattr(bootstrap.log, "info", lambda event, **kw: logged.append((event, kw)))
    monkeypatch.setattr(get_settings(), "router0_api_key", SecretStr(NEW))
    assert bootstrap.sync_router0_key() == {"total": 4, "updated": 3}
    k = keys(rows)
    assert k["shared"] == k["tenant"] == k["current"] == k["garbled"] == NEW
    assert k["legacy"] == OLD                                    # other kinds are never used and stay as they were
    assert bootstrap.sync_router0_key() == {"total": 4, "updated": 0}       # idempotent
    event, kw = logged[0]
    assert event == "router0_key_synced" and sorted(kw["updated_ids"]) == sorted(
        [rows["shared"], rows["tenant"], rows["garbled"]])
    assert NEW not in repr(logged) and OLD not in repr(logged)  # ids and counts only


def test_rotation_is_a_new_value_and_a_restart(rows, monkeypatch):
    st = get_settings()
    monkeypatch.setattr(st, "router0_api_key", SecretStr(NEW))
    bootstrap.sync_router0_key()
    monkeypatch.setattr(st, "router0_api_key", SecretStr("r0-sk-rotated-9999"))
    assert bootstrap.sync_router0_key()["updated"] == 4
    assert keys(rows)["tenant"] == "r0-sk-rotated-9999"


def test_unset_leaves_rows_alone(rows, monkeypatch):
    monkeypatch.setattr(get_settings(), "router0_api_key", None)
    assert bootstrap.sync_router0_key() == {"total": 0, "updated": 0}
    assert keys(rows)["tenant"] == OLD


def test_startup_runs_the_sync(rows, monkeypatch):
    st = get_settings()
    monkeypatch.setattr(st, "auto_migrate", False)
    monkeypatch.setattr(st, "router0_api_key", SecretStr(NEW))
    bootstrap.startup()
    assert keys(rows)["shared"] == NEW
