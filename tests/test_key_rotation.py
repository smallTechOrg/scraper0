"""SCRAPER0_SECRET_KEY rotation: fallback decryption with the previous key, and the re-encryption pass."""
import json

import pytest
from cryptography.fernet import Fernet, InvalidToken
from structlog.testing import capture_logs

from scraper0 import config
from scraper0.core import crypto
from scraper0.db.models import AIProvider, ConnectorState, Job, Tenant
from scraper0.db.session import session_scope

OLD, NEW, OTHER = (Fernet.generate_key().decode() for _ in range(3))


@pytest.fixture
def use_keys(monkeypatch):
    """use_keys(current, previous=None): point the settings (and crypto's cached keys) at these keys."""
    def apply(current: str, previous: str | None = None) -> None:
        monkeypatch.setenv("SCRAPER0_SECRET_KEY", current)
        if previous is None:
            monkeypatch.delenv("SCRAPER0_SECRET_KEY_PREVIOUS", raising=False)
        else:
            monkeypatch.setenv("SCRAPER0_SECRET_KEY_PREVIOUS", previous)
        config.get_settings.cache_clear()
        crypto.reset_keys()
    yield apply
    monkeypatch.undo()
    config.get_settings.cache_clear()
    crypto.reset_keys()


# ------------------------------------------------------------------ fallback decryption

def test_decrypts_with_previous_key_and_encrypts_with_current(use_keys):
    use_keys(OLD)
    old_token = crypto.encrypt("sk-live-123")
    use_keys(NEW, previous=OLD)
    assert crypto.decrypt(old_token) == "sk-live-123"
    new_token = crypto.encrypt("sk-live-456")
    assert Fernet(NEW.encode()).decrypt(new_token.encode()) == b"sk-live-456"
    with pytest.raises(InvalidToken):
        Fernet(OLD.encode()).decrypt(new_token.encode())


def test_without_previous_key_old_values_do_not_decrypt(use_keys):
    use_keys(OLD)
    old_token = crypto.encrypt("pw")
    use_keys(NEW)
    assert not crypto.has_previous_key()
    with pytest.raises(crypto.CryptoError):
        crypto.decrypt(old_token)


def test_reencrypt_token(use_keys):
    use_keys(OLD)
    old_token = crypto.encrypt("pw")
    use_keys(NEW, previous=OLD)
    fresh = crypto.reencrypt(old_token)
    assert fresh and Fernet(NEW.encode()).decrypt(fresh.encode()) == b"pw"
    assert crypto.reencrypt(fresh) is None                       # already current: nothing to write
    with pytest.raises(crypto.CryptoError):
        crypto.reencrypt(Fernet(OTHER.encode()).encrypt(b"x").decode())


def test_invalid_previous_key_is_reported_without_its_value(use_keys):
    use_keys(NEW, previous="not-a-fernet-key-but-a-secret")
    with pytest.raises(crypto.CryptoError) as e:
        crypto.encrypt("x")
    assert "SCRAPER0_SECRET_KEY_PREVIOUS" in str(e.value) and "not-a-fernet-key" not in str(e.value)


# ------------------------------------------------------------------ re-encryption pass

def _seed():
    """Rows under OLD (to rotate), under NEW (already current), under an unknown key (undecryptable), and none."""
    old, new, other = (Fernet(k.encode()) for k in (OLD, NEW, OTHER))
    enc = lambda f, v: f.encrypt(v.encode()).decode()          # noqa: E731
    with session_scope() as s:
        t = Tenant(slug="t", name="T")
        s.add(t)
        s.flush()
        s.add_all([
            AIProvider(id="p-old", tenant_id=None, name="a", kind="router0", model="m", api_key_enc=enc(old, "r0-old")),
            AIProvider(id="p-new", tenant_id=t.id, name="b", kind="router0", model="m", api_key_enc=enc(new, "r0-new")),
            AIProvider(id="p-bad", tenant_id=t.id, name="c", kind="router0", model="m", api_key_enc=enc(other, "r0-x")),
            ConnectorState(tenant_id=t.id, connector="bbmp", key="session", value_enc=enc(old, '{"cookies": 1}')),
            ConnectorState(tenant_id=t.id, connector="site:x", key="session", value_enc=enc(new, "s2")),
            Job(id="j-old", tenant_id=t.id, kind="site_write",
                input={"site_id": "x", "auth_enc": enc(old, json.dumps({"username": "u", "password": "hunter2"}))}),
            Job(id="j-bad", tenant_id=t.id, kind="site_write", input={"auth_enc": enc(other, "{}")}),
            Job(id="j-none", tenant_id=t.id, kind="site_refresh", input={"site_id": "x"}),
        ])
        return t.id


def test_reencrypt_all_rotates_every_column_idempotently(use_keys):
    from scraper0.services.key_rotation import reencrypt_all
    tenant_id = _seed()
    with session_scope() as s:
        bad_provider, bad_job = s.get(AIProvider, "p-bad").api_key_enc, s.get(Job, "j-bad").input["auth_enc"]
    use_keys(NEW, previous=OLD)

    with capture_logs() as logs:
        counts = reencrypt_all()
    assert counts == {
        "ai_providers.api_key_enc": {"total": 3, "current": 1, "reencrypted": 1, "undecryptable": 1},
        "connector_state.value_enc": {"total": 2, "current": 1, "reencrypted": 1, "undecryptable": 0},
        'jobs.input["auth_enc"]': {"total": 2, "current": 0, "reencrypted": 1, "undecryptable": 1},
    }
    logged = json.dumps(logs)
    assert len(logs) == 3 and all(e["event"] == "secret_key_reencrypt" for e in logs)
    for secret in ("r0-old", "hunter2", "cookies", OLD, NEW, "p-old", "j-old", tenant_id):
        assert secret not in logged                                  # counts only

    new = Fernet(NEW.encode())                                       # readable with the new key alone
    with session_scope() as s:
        assert new.decrypt(s.get(AIProvider, "p-old").api_key_enc.encode()) == b"r0-old"
        state = s.get(ConnectorState, (tenant_id, "bbmp", "session")).value_enc
        assert new.decrypt(state.encode()) == b'{"cookies": 1}'
        job = s.get(Job, "j-old")
        assert job.input["site_id"] == "x"                           # the rest of the input is kept
        assert json.loads(new.decrypt(job.input["auth_enc"].encode()))["password"] == "hunter2"
        assert s.get(AIProvider, "p-bad").api_key_enc == bad_provider  # undecryptable: untouched
        assert s.get(Job, "j-bad").input["auth_enc"] == bad_job
        assert s.get(Job, "j-none").input == {"site_id": "x"}

    again = reencrypt_all()                                          # idempotent
    assert all(c["reencrypted"] == 0 for c in again.values())
    assert again["ai_providers.api_key_enc"] == {"total": 3, "current": 2, "reencrypted": 0, "undecryptable": 1}

    use_keys(NEW)                                                    # previous key retired: still readable
    from scraper0.services.connector_state import DBStateStore
    assert DBStateStore(tenant_id, "bbmp").get("session") == '{"cookies": 1}'


def test_failed_table_rolls_back_alone(use_keys, monkeypatch):
    from scraper0.services import key_rotation
    _seed()
    use_keys(NEW, previous=OLD)
    real = key_rotation._rotate_table

    def flaky(model, pk_cols, access):
        if model is ConnectorState:
            raise RuntimeError("boom")
        return real(model, pk_cols, access)
    monkeypatch.setattr(key_rotation, "_rotate_table", flaky)
    counts = key_rotation.reencrypt_all()
    assert counts["connector_state.value_enc"] == {"failed": "RuntimeError"}
    assert counts["ai_providers.api_key_enc"]["reencrypted"] == 1
    assert counts['jobs.input["auth_enc"]']["reencrypted"] == 1


def test_startup_rotates_only_when_previous_key_is_set(use_keys, monkeypatch):
    from scraper0 import bootstrap
    from scraper0.services import key_rotation
    calls = []
    monkeypatch.setattr(key_rotation, "reencrypt_all", lambda: calls.append(1) or {})
    use_keys(NEW)
    bootstrap.rotate_secret_key()
    assert calls == []
    use_keys(NEW, previous=OLD)
    bootstrap.rotate_secret_key()
    assert calls == [1]


def test_cli_reencrypt_secrets(use_keys, monkeypatch, capsys):
    from scraper0 import bootstrap, cli
    from scraper0 import logging as s0_logging
    monkeypatch.setattr(bootstrap, "migrate", lambda: None)          # tests build the schema without alembic
    monkeypatch.setattr(s0_logging, "configure_logging", lambda *a, **k: None)
    _seed()
    use_keys(NEW, previous=OLD)
    with pytest.raises(SystemExit) as e:                             # two values no key decrypts → exit 1
        cli.main(["reencrypt-secrets"])
    assert e.value.code == 1
    out = capsys.readouterr().out
    assert "ai_providers.api_key_enc: 3 encrypted, 1 already current, 1 re-encrypted, 1 undecryptable" in out
    assert "r0-old" not in out and "hunter2" not in out and NEW not in out
