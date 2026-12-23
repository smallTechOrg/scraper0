from alembic import context

from scraper0.db.models import Base
from scraper0.db.session import get_engine

target_metadata = Base.metadata


def _sqlite_foreign_keys(conn, on: bool) -> None:
    """SQLite: switch foreign key enforcement on this connection. Must run outside a transaction (SQLite ignores it
    inside one), so it is committed on its own. Off during migrations: a batch rebuild of a parent table (DROP TABLE
    + rename) would otherwise cascade ON DELETE into its children (db/session.py turns enforcement on)."""
    conn.exec_driver_sql(f"PRAGMA foreign_keys={'ON' if on else 'OFF'}")
    conn.commit()


def run() -> None:
    engine = context.config.attributes.get("connection_engine") or get_engine()
    with engine.connect() as conn:
        sqlite = conn.dialect.name == "sqlite"
        if sqlite:
            _sqlite_foreign_keys(conn, False)
        try:
            context.configure(connection=conn, target_metadata=target_metadata, render_as_batch=sqlite,
                              compare_type=True)
            with context.begin_transaction():
                context.run_migrations()
            conn.commit()
        finally:
            if sqlite:
                conn.rollback()
                _sqlite_foreign_keys(conn, True)


run()
