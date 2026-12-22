"""Migrations keep data: on SQLite a batch rebuild of `sites` must not cascade deletes into its children
(spec/local-runner.md P2.6). Runs alembic in a subprocess against a scratch SQLite file (never data/scraper0.db)."""
import os
import sqlite3
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def alembic(db: Path, *args: str) -> None:
    env = {**os.environ, "SCRAPER0_ENV": "test", "SCRAPER0_DATABASE_URL": f"sqlite:///{db}",
           "SCRAPER0_AUTO_MIGRATE": "false"}
    done = subprocess.run([sys.executable, "-m", "alembic", *args], cwd=ROOT, env=env, capture_output=True,
                          text=True, timeout=120)
    assert done.returncode == 0, done.stdout + done.stderr


def insert(con: sqlite3.Connection, table: str, values: dict) -> None:
    """Insert a row, filling every other NOT NULL column without a default with a placeholder of its type."""
    row = dict(values)
    for _, name, type_, notnull, default, pk in con.execute(f"PRAGMA table_info({table})"):
        if name in row or not notnull or default is not None or pk:
            continue
        t = (type_ or "").upper()
        row[name] = 0 if "INT" in t else "2026-12-22 06:00:00" if "DATE" in t or "TIME" in t else \
            "{}" if "JSON" in t else "x"
    cols = ", ".join(row)
    con.execute(f"INSERT INTO {table} ({cols}) VALUES ({', '.join('?' * len(row))})", list(row.values()))


def counts(db: Path) -> tuple[int, int, int]:
    con = sqlite3.connect(db)
    try:
        return tuple(con.execute(f"SELECT count(*) FROM {t}").fetchone()[0]
                     for t in ("sites", "site_actions", "action_versions"))
    finally:
        con.close()


def test_downgrade_0006_and_upgrade_again_keep_sites_actions_and_versions(tmp_path):
    db = tmp_path / "scratch.db"
    alembic(db, "upgrade", "0005")
    before = counts(db)
    con = sqlite3.connect(db)
    insert(con, "sites", {"site_id": "keep-example-com", "base_url": "https://keep.example.com", "name": "keep"})
    insert(con, "site_actions", {"id": 9001, "site_id": "keep-example-com", "name": "events", "kind": "read"})
    insert(con, "action_versions", {"id": 9001, "action_id": 9001, "version": 1})
    con.commit()
    con.close()
    seeded = counts(db)
    assert seeded == tuple(n + 1 for n in before)

    alembic(db, "upgrade", "head")
    assert counts(db) == seeded
    alembic(db, "downgrade", "0005")
    assert counts(db) == seeded
    con = sqlite3.connect(db)
    try:
        assert con.execute("SELECT name FROM site_actions WHERE id = 9001").fetchone() == ("events",)
        assert con.execute("SELECT version FROM action_versions WHERE action_id = 9001").fetchone() == (1,)
        assert "run_on" not in [r[1] for r in con.execute("PRAGMA table_info(sites)")]
        assert con.execute("PRAGMA foreign_key_check").fetchall() == []
    finally:
        con.close()
    alembic(db, "upgrade", "head")
    assert counts(db) == seeded
