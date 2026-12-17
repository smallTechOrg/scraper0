"""Startup: migrate, then seed what an empty install needs (shared router0 provider, code actions). Platform admins
are the people with the Zer0 role admin for scraper0 (services/zer0_login.py); there is no bootstrap admin.
Every step is idempotent."""
from __future__ import annotations

from contextlib import contextmanager

import structlog
from sqlalchemy import select

from scraper0.config import REPO_ROOT, get_settings
from scraper0.db.models import AIProvider
from scraper0.db.session import get_engine, session_scope

log = structlog.get_logger(__name__)

def migrate() -> None:
    from alembic import command
    from alembic.config import Config
    cfg = Config(str(REPO_ROOT / "alembic.ini"))
    cfg.set_main_option("script_location", str(REPO_ROOT / "migrations"))
    cfg.attributes["connection_engine"] = get_engine()
    if get_engine().dialect.name == "postgresql":
        with get_engine().connect() as c:   # one migrator at a time across instances
            c.exec_driver_sql("SELECT pg_advisory_lock(735001)")
            try:
                command.upgrade(cfg, "head")
            finally:
                c.exec_driver_sql("SELECT pg_advisory_unlock(735001)")
                c.commit()
    else:
        command.upgrade(cfg, "head")


SHIPPED_RECIPES_LOCK = 735002        # migrate() holds 735001


@contextmanager
def one_instance_at_a_time(key: int):
    """On PostgreSQL hold an advisory lock, so that instances which start together run the step one after the other:
    the second then finds the work done. (Without it, both read "still a code action" and each locks a version.)"""
    engine = get_engine()
    if engine.dialect.name != "postgresql":
        yield
        return
    with engine.connect() as c:
        c.exec_driver_sql(f"SELECT pg_advisory_lock({key})")
        try:
            yield
        finally:
            c.exec_driver_sql(f"SELECT pg_advisory_unlock({key})")
            c.commit()


def seed() -> None:
    from scraper0.services import ai as ai_svc
    st = get_settings()
    with session_scope() as s:
        key = st.bootstrap_router0_api_key.get_secret_value() if st.bootstrap_router0_api_key else None
        if key and s.scalar(select(AIProvider).where(AIProvider.tenant_id.is_(None))) is None:
            ai_svc.create_provider(s, None, {"name": "router0 (shared)", "model": st.bootstrap_router0_model,
                                             "vision_model": st.bootstrap_router0_model, "api_key": key,
                                             "is_default": True})
            log.info("bootstrap_router0_provider_created")
    from scraper0.services.recipe_export import seed_shipped_recipes
    with one_instance_at_a_time(SHIPPED_RECIPES_LOCK):
        seed_shipped_recipes()   # the event sites as locked learned recipes (a leftover code connector is converted)
    from scraper0.services.sites import seed_plan_actions
    seed_plan_actions()          # shipped action plans as draft actions (an admin locks them)


def rotate_secret_key() -> None:
    """While SCRAPER0_SECRET_KEY_PREVIOUS is set, re-encrypt stored secrets under the current key (idempotent).
    Never blocks startup: values the old key still decrypts keep working until the next boot retries."""
    from scraper0.core.crypto import has_previous_key
    if not has_previous_key():
        return
    from scraper0.services.key_rotation import reencrypt_all
    reencrypt_all()


def sync_router0_key() -> dict:
    """While SCRAPER0_ROUTER0_API_KEY is set it is the key of every router0 AI-provider row (shared and per tenant):
    a row whose stored key differs, or cannot be decrypted, is re-encrypted with it. Idempotent; runs at every start,
    so rotating is a new secret version plus a redeploy. Logs row ids and counts only, never a key."""
    st = get_settings()
    key = st.router0_api_key.get_secret_value().strip() if st.router0_api_key else ""
    if not key:
        return {"total": 0, "updated": 0}
    from scraper0.core.crypto import CryptoError, decrypt, encrypt
    from scraper0.core.llm import ROUTER0
    updated: list[str] = []
    with session_scope() as s:
        rows = list(s.scalars(select(AIProvider).where(AIProvider.kind == ROUTER0).order_by(AIProvider.id)))
        for p in rows:
            try:
                same = decrypt(p.api_key_enc) == key
            except CryptoError:
                same = False
            if not same:
                p.api_key_enc = encrypt(key)
                updated.append(p.id)
    log.info("router0_key_synced", total=len(rows), updated=len(updated), updated_ids=updated)
    return {"total": len(rows), "updated": len(updated)}


def startup() -> None:
    if get_settings().auto_migrate:
        migrate()
    rotate_secret_key()
    seed()
    sync_router0_key()
