"""iVolunteer's default image: replace the logo URL that iVolunteer deleted with its current logo.

0007 first shipped the default with the logo URL the old connector used. That file is gone from iVolunteer's CDN (it
answers 404, and the site's own home page still points at it), so an event given that default could not be copied by
#local and was saved without a picture. 0007 now carries the current logo, so a database that has not run it
(production) gets the right one in a single step and finds nothing to do here. A database that already ran the first
version of 0007 (staging) holds the dead URL; this adds the next locked version with the current one.

Same limits as 0007: only a learned iVolunteer action whose locked version is still the system's own, and only where
the default image is exactly the dead URL. Safe to run again. No schema change.

Revision ID: 0008
Revises: 0007
"""
import json
from datetime import datetime, timezone

import sqlalchemy as sa
from alembic import op

revision = '0008'
down_revision = '0007'
branch_labels = None
depends_on = None

SITE, ACTION = "ivolunteer-in", "fetch_events"
DEAD = ("https://cdn0.handsonconnect.org/00006c/images/__thumbs/"
        "Square%20logo_green.png/Square%20logo_green__300x300.png")
LOGO = "https://cdn0.handsonconnect.org/00006c/images/Logos%2BIcons-%20iVolunteer/iVolunteer%20Logo.png"

versions = sa.table(
    "action_versions", sa.column("action_id"), sa.column("version"), sa.column("status"),
    sa.column("preview", sa.JSON(none_as_null=True)), sa.column("implementation_snapshot", sa.JSON),
    sa.column("created_at", sa.DateTime(timezone=True)), sa.column("locked_at", sa.DateTime(timezone=True)),
    sa.column("locked_by"))


def _as_dict(value):
    return json.loads(value) if isinstance(value, (str, bytes)) else value


def upgrade() -> None:
    c = op.get_bind()
    act = c.execute(sa.text("SELECT id, locked_version FROM site_actions WHERE site_id = :s AND name = :n "
                            "AND implementation = 'learned'"), {"s": SITE, "n": ACTION}).first()
    if act is None or act.locked_version is None:
        return
    cur = c.execute(sa.text("SELECT id, locked_by, implementation_snapshot FROM action_versions "
                            "WHERE action_id = :a AND version = :v"), {"a": act.id, "v": act.locked_version}).first()
    if cur is None or cur.locked_by != "system":
        return                                      # a person locked it: it is theirs
    snapshot = _as_dict(cur.implementation_snapshot) or {}
    entries = snapshot.get("plans") or []
    if not any(((e.get("plan") or {}).get("defaults") or {}).get("image") == DEAD for e in entries):
        return                                      # not the dead URL (or none): nothing to replace
    new = json.loads(json.dumps(snapshot))
    for e in new["plans"]:
        defaults = e["plan"].get("defaults") or {}
        if defaults.get("image") == DEAD:
            e["plan"]["defaults"] = {**defaults, "image": LOGO}
    last = c.execute(sa.text("SELECT max(version) FROM action_versions WHERE action_id = :a"), {"a": act.id}).scalar()
    now = datetime.now(timezone.utc)
    c.execute(sa.insert(versions).values(action_id=act.id, version=last + 1, status="locked", preview=None,
                                         implementation_snapshot=new, created_at=now, locked_at=now, locked_by="system"))
    c.execute(sa.text("UPDATE action_versions SET status = 'retired' WHERE id = :id"), {"id": cur.id})
    c.execute(sa.text("UPDATE site_actions SET locked_version = :v, status = 'locked', consecutive_failures = 0, "
                      "last_error = NULL, last_failure_at = NULL, last_scraped_at = NULL, last_item_count = NULL "
                      "WHERE id = :id"), {"v": last + 1, "id": act.id})


def downgrade() -> None:
    # The added version is a normal locked version; re-lock the earlier one from the dashboard if it is not wanted.
    pass
