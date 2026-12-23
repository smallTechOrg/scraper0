"""The event sites run on learned recipes only: the experimental `fetch_events_learned` actions go.

The code connectors (TEAMEVEREST, MYBHARATGOVIN, IVOLUNTEERIN) are gone. Each site's `fetch_events` becomes a
learned action at startup (recipe_export.seed_shipped_recipes imports the shipped recipe as the next locked version
and retires the connector version, in place, so stored items keep their ids and callers change nothing).

This migration only clears the way. Admins had created a separate `fetch_events_learned` action on these sites to
try the learned path; it is deleted with its versions, its stored items (and their change-log rows and AI verdicts)
and any schedule pointing at it, so nothing is left under a name that no longer exists. Only actions that are
learned are touched.

Revision ID: 0006
Revises: 0005
"""
import sqlalchemy as sa
from alembic import op

revision = '0006'
down_revision = '0005'
branch_labels = None
depends_on = None

SITES = ("teameverest-ngo", "mybharat-gov-in", "ivolunteer-in")
NAME = "fetch_events_learned"


def upgrade() -> None:
    c = op.get_bind()
    for site in SITES:
        p = {"s": site, "n": NAME}
        act = c.execute(sa.text("SELECT id FROM site_actions WHERE site_id = :s AND name = :n "
                                "AND implementation = 'learned'"), p).scalar()
        if act is None:
            continue
        ids = "SELECT id FROM items WHERE site_id = :s AND action = :n"
        c.execute(sa.text(f"DELETE FROM item_changes WHERE item_id IN ({ids})"), p)
        c.execute(sa.text(f"DELETE FROM ai_verdicts WHERE item_id IN ({ids})"), p)
        c.execute(sa.text("DELETE FROM items WHERE site_id = :s AND action = :n"), p)
        c.execute(sa.text("DELETE FROM sources WHERE site_id = :s AND action = :n"), p)
        c.execute(sa.text("DELETE FROM action_versions WHERE action_id = :id"), {"id": act})
        c.execute(sa.text("DELETE FROM site_actions WHERE id = :id"), {"id": act})


def downgrade() -> None:
    # Nothing to restore: the deleted actions were experiments, and their items are rebuilt by any refresh.
    pass
