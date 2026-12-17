"""iVolunteer events without an image of their own get the site's logo again, as the connector gave them.

The old iVolunteer connector set `image = ImageURL or <the site's logo>`. (That logo file has since been deleted from
iVolunteer's CDN, and their own home page still points at it: it answers 404. The default is iVolunteer's current logo.) The learned recipe that replaced it leaves the
image empty for an event the site has no image for (43 of 50 opportunities), and #local saves such an event without a
picture, hidden on the site, and never updates it. The recipe now carries `"defaults": {"image": <the logo>}`, applied
after the engine has dropped stand-in images.

A database that already converted (staging and production) holds the recipe without it. Importing a recipe needs a
command line on that database, so this migration adds the next locked version: a copy of the locked recipe plus the
default. It touches only an action that is learned, whose locked version is still the system's own (locked_by
"system": nobody has repaired or re-locked it), and which has no default image yet, so it is safe to run again. A
database that has not converted yet (or is new) is left to the startup seeding, which ships the recipe with the default.
The same version also drops a bad mapping that staging holds (it converted before the fix): the learner read the one
`"lat,lon"` string into both `latitude` and `longitude`, and stored a wrong number in each. Only that exact mapping is
removed; the connector stored no coordinates. Production converted after the fix and does not have it.
Nothing else changes: the action keeps its id and its stored items; its counters reset so the next read refreshes.

Revision ID: 0007
Revises: 0006
"""
import json
from datetime import datetime, timezone

import sqlalchemy as sa
from alembic import op

revision = '0007'
down_revision = '0006'
branch_labels = None
depends_on = None

SITE, ACTION = "ivolunteer-in", "fetch_events"
LOGO = ("https://cdn0.handsonconnect.org/00006c/images/Logos%2BIcons-%20iVolunteer/iVolunteer%20Logo.png")

versions = sa.table(
    "action_versions", sa.column("action_id"), sa.column("version"), sa.column("status"),
    sa.column("preview", sa.JSON(none_as_null=True)), sa.column("implementation_snapshot", sa.JSON),
    sa.column("created_at", sa.DateTime(timezone=True)), sa.column("locked_at", sa.DateTime(timezone=True)),
    sa.column("locked_by"))


def _as_dict(value):
    return json.loads(value) if isinstance(value, (str, bytes)) else value


def _bad_coordinates(plan: dict) -> bool:
    m = plan.get("mapping") or {}
    return m.get("latitude") == "LatitudeLongitude" and m.get("longitude") == "LatitudeLongitude"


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
    if not entries or all(((e.get("plan") or {}).get("defaults") or {}).get("image") and not _bad_coordinates(e.get("plan") or {})
                          for e in entries):
        return                                      # nothing to add or remove: already there
    new = json.loads(json.dumps(snapshot))
    for e in new["plans"]:
        e["plan"]["defaults"] = {**(e["plan"].get("defaults") or {}), "image": LOGO}
        if _bad_coordinates(e["plan"]):
            del e["plan"]["mapping"]["latitude"], e["plan"]["mapping"]["longitude"]
    last = c.execute(sa.text("SELECT max(version) FROM action_versions WHERE action_id = :a"), {"a": act.id}).scalar()
    now = datetime.now(timezone.utc)
    c.execute(sa.insert(versions).values(action_id=act.id, version=last + 1, status="locked", preview=None,
                                         implementation_snapshot=new, created_at=now, locked_at=now, locked_by="system"))
    c.execute(sa.text("UPDATE action_versions SET status = 'retired' WHERE id = :id"), {"id": cur.id})
    c.execute(sa.text("UPDATE site_actions SET locked_version = :v, status = 'locked', consecutive_failures = 0, "
                      "last_error = NULL, last_failure_at = NULL, last_scraped_at = NULL, last_item_count = NULL "
                      "WHERE id = :id"), {"v": last + 1, "id": act.id})


def downgrade() -> None:
    # Nothing to undo that is safe: the added version is a normal locked version. Re-lock the earlier one from the
    # dashboard if the default image is not wanted.
    pass
