"""Re-encrypt every stored secret under the current SCRAPER0_SECRET_KEY (rotation; see docs/deploy.md).

Encrypted at rest:
  ai_providers.api_key_enc       provider API keys (services/ai.py)
  connector_state.value_enc      connector / site sessions (services/connector_state.py)
  jobs.input["auth_enc"]         portal credentials of queued / past jobs (jobs/runner.py)

Idempotent: a value the current key already decrypts is left alone, so re-running is a no-op. One transaction per
table; rows are re-read under a row lock (Postgres) before they are rewritten, so a concurrent write is never lost.
A value neither key decrypts is left untouched and counted. Only counts are logged — never values or row keys.
"""
from __future__ import annotations

from typing import Callable

import structlog
from sqlalchemy import select

from scraper0.core.crypto import CryptoError, reencrypt
from scraper0.db.models import AIProvider, ConnectorState, Job
from scraper0.db.session import session_scope

log = structlog.get_logger(__name__)


Accessor = Callable[[object], tuple["str | None", Callable[[object, str], None]]]   # row → (token, writer)


def _text_column(attr: str) -> Accessor:
    def write(row, token: str) -> None:
        setattr(row, attr, token)
    return lambda row: (getattr(row, attr) or None, write)


def _job_auth(row: Job):
    def write(r: Job, token: str) -> None:
        r.input = {**(r.input or {}), "auth_enc": token}   # new dict: JSON columns don't track in-place edits
    inp = row.input if isinstance(row.input, dict) else {}
    return inp.get("auth_enc") or None, write


# (label, model, primary-key columns, accessor)
TARGETS = [
    ("ai_providers.api_key_enc", AIProvider, (AIProvider.id,), _text_column("api_key_enc")),
    ("connector_state.value_enc", ConnectorState,
     (ConnectorState.tenant_id, ConnectorState.connector, ConnectorState.key), _text_column("value_enc")),
    ('jobs.input["auth_enc"]', Job, (Job.id,), _job_auth),
]


def _rotate_table(model, pk_cols, access) -> dict:
    counts = {"total": 0, "current": 0, "reencrypted": 0, "undecryptable": 0}
    with session_scope() as s:
        stale = []                                          # primary keys whose value needs re-encrypting
        for row in s.scalars(select(model).execution_options(yield_per=500)):
            token, _ = access(row)
            if not token:
                continue
            counts["total"] += 1
            try:
                if reencrypt(token) is None:
                    counts["current"] += 1
                else:
                    stale.append(tuple(getattr(row, c.key) for c in pk_cols))
            except CryptoError:
                counts["undecryptable"] += 1
        s.expunge_all()
        for pk in stale:
            row = s.get(model, pk if len(pk) > 1 else pk[0], with_for_update=True)
            token, write = access(row) if row is not None else (None, None)
            if not token:                                   # deleted / cleared meanwhile
                counts["total"] -= 1
                continue
            try:
                fresh = reencrypt(token)
            except CryptoError:
                counts["undecryptable"] += 1
                continue
            if fresh is None:                               # rewritten with the current key meanwhile
                counts["current"] += 1
            else:
                write(row, fresh)
                counts["reencrypted"] += 1
    return counts


def reencrypt_all() -> dict[str, dict]:
    """Re-encrypt every encrypted column under the current key. Returns counts per column.
    A table that fails is rolled back on its own (counted as `failed`) and the others still run."""
    out: dict[str, dict] = {}
    for label, model, pk_cols, access in TARGETS:
        try:
            out[label] = _rotate_table(model, pk_cols, access)
        except Exception as e:                              # keep going; log the type only, never values
            out[label] = {"failed": type(e).__name__}
            log.error("secret_key_reencrypt_failed", column=label, error=type(e).__name__)
            continue
        log.info("secret_key_reencrypt", column=label, **out[label])
    return out
