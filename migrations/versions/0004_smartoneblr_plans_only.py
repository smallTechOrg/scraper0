"""SmartOne BLR runs on action plans only: the plans take the names callers use.

The code connector (SMARTONEBLR) is gone. On site smartoneblr-com:
- the code actions track_issue and report_issue are deleted, with their versions;
- the plan actions track_issue_plan and report_issue_plan are renamed to track_issue and report_issue, keeping
  every version and which one is locked, so #local's calls reach the plans unchanged;
- idempotency records move with the plan to the plain name. Where the same tenant used the same key on both, the
  record that knows more wins (succeeded > outcome_unknown > running > failed, then the newer one), so a key that
  already filed a complaint still replays instead of filing again.

A database where the plans were never seeded only loses the code actions: the startup seed then creates the plans
under the plain names, as drafts.

Revision ID: 0004
Revises: 0003
"""
import sqlalchemy as sa
from alembic import op

revision = '0004'
down_revision = '0003'
branch_labels = None
depends_on = None

SITE = "smartoneblr-com"
NAMES = (("track_issue", "track_issue_plan"), ("report_issue", "report_issue_plan"))
RANK = {"failed": 0, "running": 1, "outcome_unknown": 2, "succeeded": 3}


def _action_id(c, name: str, implementation: str):
    return c.execute(sa.text("SELECT id FROM site_actions WHERE site_id = :s AND name = :n AND implementation = :i"),
                     {"s": SITE, "n": name, "i": implementation}).scalar()


def _move_write_records(c, old: str, new: str) -> None:
    rows = c.execute(sa.text("SELECT id, tenant_id, idem_key, status, updated_at FROM write_records "
                             "WHERE site_id = :s AND action = :a"), {"s": SITE, "a": old}).all()
    for r in rows:
        other = c.execute(sa.text("SELECT id, status, updated_at FROM write_records WHERE tenant_id = :t "
                                  "AND site_id = :s AND action = :a AND idem_key = :k"),
                          {"t": r.tenant_id, "s": SITE, "a": new, "k": r.idem_key}).first()
        if other is not None:
            if (RANK.get(r.status, 0), str(r.updated_at)) <= (RANK.get(other.status, 0), str(other.updated_at)):
                c.execute(sa.text("DELETE FROM write_records WHERE id = :id"), {"id": r.id})
                continue
            c.execute(sa.text("DELETE FROM write_records WHERE id = :id"), {"id": other.id})
        c.execute(sa.text("UPDATE write_records SET action = :a WHERE id = :id"), {"a": new, "id": r.id})


def upgrade() -> None:
    c = op.get_bind()
    for name, plan_name in NAMES:
        code = _action_id(c, name, "code")
        if code is not None:
            c.execute(sa.text("DELETE FROM action_versions WHERE action_id = :id"), {"id": code})
            c.execute(sa.text("DELETE FROM site_actions WHERE id = :id"), {"id": code})
        plan = _action_id(c, plan_name, "plan")
        if plan is not None:
            c.execute(sa.text("UPDATE site_actions SET name = :n WHERE id = :id"), {"n": name, "id": plan})
        _move_write_records(c, plan_name, name)


def downgrade() -> None:
    # The plans go back to their _plan names (the old release's seed recreates the code actions). Idempotency records
    # stay under the plain names, which the code actions used.
    c = op.get_bind()
    for name, plan_name in NAMES:
        plan = _action_id(c, name, "plan")
        if plan is not None:
            c.execute(sa.text("UPDATE site_actions SET name = :n WHERE id = :id"), {"n": plan_name, "id": plan})
