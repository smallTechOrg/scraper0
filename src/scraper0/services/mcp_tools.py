"""The read-only MCP tools Zer0 calls (api/mcp.py). Each returns a small, bounded, plain dict.

Conventions (zer0 spec/agent-standard.md section 3): ``limit`` default 20, max 50; every list has ``total`` (all
matches) and ``truncated``; ``from`` / ``to`` are ISO dates or date-times (``to`` exclusive, UTC); every site, action,
job and item carries ``url``, a full link into the scraper0 dashboard (``SCRAPER0_PUBLIC_URL``).

What a person sees follows their dashboard access:

* sites, actions and stored items of the built-in entities are shared by every tenant: any Zer0 viewer+ who is a
  member of a scraper0 tenant (or a platform admin) sees them;
* jobs and items of a tenant's own entities belong to that tenant: platform admins (Zer0 ``admin``) see every tenant,
  everyone else only the tenants they are a member of.

Never returned: job inputs (they can carry encrypted portal logins and write payloads), plans / version snapshots,
AI provider keys, API keys, connector state, encrypted values of any kind.
"""
from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from datetime import date, datetime, time, timezone
from typing import Any
from urllib.parse import quote, urlencode

from sqlalchemy import String, cast, func, or_, select

from scraper0.config import get_settings
from scraper0.core.zer0 import Identity
from scraper0.db.models import Item, Job, Membership, Site, SiteAction, Tenant, User
from scraper0.services.auth import normalise_email

DEFAULT_LIMIT = 20
MAX_LIMIT = 50
TEXT_MAX = 300
DATA_FIELDS_MAX = 25
_ITEM_HIDDEN = {"_meta", "extraction", "sources", "warnings", "confidence"}
_ITEM_DATES = {"first_seen": Item.first_seen_at, "updated": Item.updated_at, "last_seen": Item.last_seen_at}


class ToolError(Exception):
    """Bad arguments or no access: becomes an ``isError: true`` tool result with this plain message."""


@dataclass(frozen=True)
class Scope:
    """Which tenants' private data the person may read: None = every tenant (platform admin)."""
    tenant_ids: frozenset[str] | None
    tenants: dict[str, str]           # tenant id -> slug, for the tenants the person can see (all for admins)

    def sees(self, tenant_id: str | None) -> bool:
        return self.tenant_ids is None or (tenant_id is not None and tenant_id in self.tenant_ids)


NO_TENANT = ("You are not a member of any scraper0 tenant, so there is nothing to show yet. Ask a scraper0 admin to "
             "add you to a tenant.")


def scope_for(s, identity: Identity) -> Scope:
    """The person's scraper0 reach, like the dashboard (api/deps.py): Zer0 admin = platform admin (every tenant);
    otherwise their active scraper0 tenant memberships, found by their Zer0 identity or verified email."""
    tenants = {t.id: t.slug for t in s.scalars(select(Tenant))}
    if identity.role == "admin":
        return Scope(None, tenants)
    user = s.scalar(select(User).where(User.zer0_tenant == identity.tenant, User.zer0_sub == identity.sub))
    if user is None and identity.email:
        user = s.scalar(select(User).where(User.email == normalise_email(identity.email)))
        if user is not None and user.zer0_sub and (user.zer0_tenant, user.zer0_sub) != (identity.tenant, identity.sub):
            user = None                       # that email belongs to another Zer0 account
    ids: set[str] = set()
    if user is not None:
        ids = set(s.scalars(select(Membership.tenant_id).join(Tenant, Tenant.id == Membership.tenant_id)
                            .where(Membership.user_id == user.id, Tenant.status == "active")))
    if not ids:
        raise ToolError(NO_TENANT)
    return Scope(frozenset(ids), {k: v for k, v in tenants.items() if k in ids})


# ---------------------------------------------------------------------- arguments

def _limit(args: dict) -> int:
    raw = args.get("limit", DEFAULT_LIMIT)
    if isinstance(raw, bool) or not isinstance(raw, int) or raw < 1:
        raise ToolError(f"limit must be an integer from 1 to {MAX_LIMIT}")
    return min(raw, MAX_LIMIT)


def _str(args: dict, key: str, max_len: int = 200) -> str | None:
    value = args.get(key)
    if value is None or value == "":
        return None
    if not isinstance(value, str):
        raise ToolError(f"{key} must be a string")
    return value.strip()[:max_len] or None


def _choice(args: dict, key: str, valid: tuple[str, ...]) -> str | None:
    value = _str(args, key)
    if value is not None and value not in valid:
        raise ToolError(f"{key} must be one of: {', '.join(valid)}")
    return value


def _instant(args: dict, key: str) -> datetime | None:
    value = _str(args, key, 40)
    if value is None:
        return None
    try:
        if len(value) == 10:
            d = datetime.combine(date.fromisoformat(value), time.min, tzinfo=timezone.utc)
        else:
            d = datetime.fromisoformat(value.replace("Z", "+00:00"))
            d = d.replace(tzinfo=timezone.utc) if d.tzinfo is None else d.astimezone(timezone.utc)
    except ValueError:
        raise ToolError(f"{key} must be an ISO date or date-time, like 2026-12-01 or 2026-12-01T09:00:00Z") from None
    # SQLite keeps naive UTC; Postgres compares aware values
    return d.replace(tzinfo=None) if get_settings().is_sqlite else d


def _range(args: dict) -> tuple[datetime | None, datetime | None]:
    start, end = _instant(args, "from"), _instant(args, "to")
    if start and end and start >= end:
        raise ToolError("from must be before to (to is exclusive)")
    return start, end


def _iso(d: datetime | None) -> str | None:
    if d is None:
        return None
    if d.tzinfo is None:
        d = d.replace(tzinfo=timezone.utc)
    return d.isoformat()


def _clip(value: Any, n: int = TEXT_MAX) -> Any:
    if isinstance(value, str) and len(value) > n:
        return value[: n - 1] + "…"
    return value


def _url(path: str, **query: str | None) -> str:
    q = {k: v for k, v in query.items() if v}
    return get_settings().app_url + path + (("?" + urlencode(q)) if q else "")


def _site_url(site_id: str) -> str:
    return _url(f"/app/sites/{quote(site_id, safe='')}")


def _page(rows: list, total: int, key: str, **extra: Any) -> dict:
    return {key: rows, "total": total, "truncated": total > len(rows), **extra}


def _count(s, q) -> int:
    return int(s.scalar(select(func.count()).select_from(q.order_by(None).subquery())) or 0)


# ---------------------------------------------------------------------- tools

def list_sites(s, scope: Scope, args: dict) -> dict:
    limit, text = _limit(args), _str(args, "q")
    q = select(Site)
    if text:
        like = f"%{text.lower()}%"
        q = q.where(or_(func.lower(Site.site_id).like(like), func.lower(Site.name).like(like),
                        func.lower(Site.base_url).like(like)))
    total = _count(s, q)
    sites = list(s.scalars(q.order_by(Site.name, Site.site_id).limit(limit)))
    actions: dict[str, list[SiteAction]] = {}
    if sites:
        for a in s.scalars(select(SiteAction).where(SiteAction.site_id.in_([x.site_id for x in sites]))
                           .order_by(SiteAction.name)):
            actions.setdefault(a.site_id, []).append(a)
    rows = [{"site_id": x.site_id, "name": x.name, "base_url": x.base_url, "created_at": _iso(x.created_at),
             "actions": [{"name": a.name, "kind": a.kind, "status": a.status} for a in actions.get(x.site_id, [])],
             "url": _site_url(x.site_id)} for x in sites]
    return _page(rows, total, "sites")


def list_actions(s, scope: Scope, args: dict) -> dict:
    limit = _limit(args)
    site_id = _str(args, "site_id")
    status = _choice(args, "status", ("draft", "locked", "broken"))
    kind = _choice(args, "kind", ("read", "write"))
    q = select(SiteAction)
    if site_id:
        q = q.where(SiteAction.site_id == site_id)
    if status:
        q = q.where(SiteAction.status == status)
    if kind:
        q = q.where(SiteAction.kind == kind)
    total = _count(s, q)
    rows = []
    for a in s.scalars(q.order_by(SiteAction.site_id, SiteAction.name).limit(limit)):
        props = (a.input_schema or {}).get("properties")
        needs_login = isinstance(props, dict) and "auth" in props      # field names only, never values
        rows.append({
            "site_id": a.site_id, "name": a.name, "kind": a.kind, "mode": a.mode, "entity": a.entity,
            "implementation": a.implementation, "status": a.status, "locked_version": a.locked_version,
            "needs_login": needs_login, "last_success_at": _iso(a.last_success_at),
            "last_failure_at": _iso(a.last_failure_at), "last_error": _clip(a.last_error),
            "consecutive_failures": a.consecutive_failures or 0, "last_item_count": a.last_item_count,
            "last_scraped_at": _iso(a.last_scraped_at), "url": _site_url(a.site_id)})
    return _page(rows, total, "actions")


JOB_KINDS = ("site_refresh", "site_learn", "site_write", "site_lookup", "connector")
JOB_STATUSES = ("queued", "running", "succeeded", "failed", "cancelled")


def list_jobs(s, scope: Scope, args: dict) -> dict:
    from scraper0.jobs.runner import job_items
    limit = _limit(args)
    status = _choice(args, "status", JOB_STATUSES)
    kind = _choice(args, "kind", JOB_KINDS)
    site_id = _str(args, "site_id")
    start, end = _range(args)
    q = select(Job)
    if scope.tenant_ids is not None:
        q = q.where(Job.tenant_id.in_(sorted(scope.tenant_ids)))
    if status:
        q = q.where(Job.status == status)
    if kind:
        q = q.where(Job.kind == kind)
    if start:
        q = q.where(Job.created_at >= start)
    if end:
        q = q.where(Job.created_at < end)
    if site_id:
        q = q.where(Job.input["site_id"].as_string() == site_id)
    total = _count(s, q)
    rows = []
    for j in s.scalars(q.order_by(Job.created_at.desc(), Job.id).limit(limit)):
        inp = j.input or {}
        site_action = inp.get("site_action") or (inp.get("action") if j.kind.startswith("site_") else None)
        items, stored = job_items(j.result)
        rows.append({
            "id": j.id, "kind": j.kind, "status": j.status, "tenant": scope.tenants.get(j.tenant_id),
            "site_id": inp.get("site_id") if isinstance(inp.get("site_id"), str) else None,
            "action": site_action if isinstance(site_action, str) else None,
            "scheduled": j.source_id is not None, "items": items, "stored": stored, "error": _clip(j.error),
            "created_at": _iso(j.created_at), "started_at": _iso(j.started_at), "finished_at": _iso(j.finished_at),
            "url": _url(f"/app/jobs/{quote(j.id, safe='')}")})
    return _page(rows, total, "jobs", dates="created_at")


def _item_data(data: Any) -> dict:
    if not isinstance(data, dict):
        return {}
    out: dict[str, Any] = {}
    for k, v in data.items():
        if k in _ITEM_HIDDEN or k.startswith("_") or len(out) >= DATA_FIELDS_MAX:
            continue
        if isinstance(v, (list, dict)):
            v = _clip(str(v)) if len(str(v)) > TEXT_MAX else v
        out[k] = _clip(v)
    return out


def list_items(s, scope: Scope, args: dict) -> dict:
    limit = _limit(args)
    site_id, action, entity, text = _str(args, "site_id"), _str(args, "action"), _str(args, "entity", 64), _str(args, "q")
    dates = _choice(args, "dates", tuple(_ITEM_DATES)) or "first_seen"
    start, end = _range(args)
    col = _ITEM_DATES[dates]
    q = select(Item)
    # built-in entities (no ":") are shared; "<tenant_id>:<name>" belongs to that tenant
    if scope.tenant_ids is not None:
        q = q.where(or_(~Item.entity_key.contains(":"),
                        *[Item.entity_key.startswith(f"{t}:") for t in sorted(scope.tenant_ids)]))
    if site_id:
        q = q.where(Item.site_id == site_id)
    if action:
        q = q.where(Item.action == action)
    if entity:
        q = q.where(or_(Item.entity_key == entity, Item.entity_key.endswith(f":{entity}")))
    if text:
        like = f"%{text.lower()}%"
        q = q.where(or_(func.lower(Item.item_key).like(like), func.lower(cast(Item.data, String)).like(like)))
    if start:
        q = q.where(col >= start)
    if end:
        q = q.where(col < end)
    total = _count(s, q)
    rows = []
    for i in s.scalars(q.order_by(col.desc(), Item.id).limit(limit)):
        data = i.data if isinstance(i.data, dict) else {}
        meta = data.get("_meta") if isinstance(data.get("_meta"), dict) else {}
        link = data.get("link") or meta.get("url")
        rows.append({
            "id": i.id, "site_id": i.site_id, "action": i.action, "entity": i.entity_key.split(":", 1)[-1],
            "title": _clip(data.get("title") or data.get("name")), "link": link if isinstance(link, str) else None,
            "data": _item_data(data), "first_seen_at": _iso(i.first_seen_at), "updated_at": _iso(i.updated_at),
            "last_seen_at": _iso(i.last_seen_at),
            "url": _url("/app/items", site=i.site_id, entity=i.entity_key.split(":", 1)[-1])})
    return _page(rows, total, "items", dates=dates)


def _day(args: dict, key: str) -> date | None:
    value = _str(args, key, 10)
    if value is None:
        return None
    try:
        return date.fromisoformat(value)
    except ValueError:
        raise ToolError(f"{key} must be a date like 2026-12-01 (IST day, included)") from None


def monitoring(s, scope: Scope, args: dict) -> dict:
    """What scraper0 did on each site, by version. Platform-wide like the dashboard's Monitoring page (every tenant's
    runs, the same numbers for everyone); only counts and labels, never a job input."""
    from scraper0.services import monitoring as monitoring_svc
    days = args.get("days", 30)
    if isinstance(days, bool) or not isinstance(days, int) or not 0 <= days <= monitoring_svc.MAX_DAYS:
        raise ToolError(f"days must be an integer from 0 (all history) to {monitoring_svc.MAX_DAYS}")
    site_id = _str(args, "site_id", 400)                       # one site, or several separated by commas
    ids = [x.strip() for x in (site_id or "").split(",") if x.strip()]
    start, end = _day(args, "from"), _day(args, "to")
    if start and end and start > end:
        raise ToolError("from must not be after to")
    data = monitoring_svc.build(site_ids=ids, days=days or None, start=start, end=end)
    rows = []
    for site in data["sites"]:
        for act in site["actions"]:
            for v in act["versions"]:
                r = v["refresh"]
                if not (r["runs"] or any(o["runs"] for o in v["other"].values())):
                    continue
                rows.append({
                    "site_id": site["site_id"], "action": act["action"], "version": v["version"],
                    "implementation": v["label"], "status": v["status"], "locked": v["version"] == act["locked_version"],
                    "runs": r["runs"], "succeeded": r["succeeded"], "failed": r["failed"],
                    "events_created": r["events_created"], "events_updated": r["events_updated"],
                    "events_unchanged": r["events_unchanged"], "avg_events_read": r["avg_events_read"],
                    "first_run": r["first_run"], "last_run": r["last_run"], "last_error": _clip(r["last_error"]),
                    "other_runs": {k: o["runs"] for k, o in v["other"].items() if o["runs"]},
                    "started_by": [{"by": t["by"], "via": t["via"], "key": t["key"], "runs": t["runs"]}
                                   for t in v["triggers"][:5]]})
    totals: dict[str, int] = {}
    for site in data["sites"]:
        for impl, n in site["events_created_by_implementation"].items():
            totals[impl] = totals.get(impl, 0) + n
    shown = rows[:MAX_LIMIT * 4]
    return _page(shown, len(rows), "versions", window_days=data["window_days"], since=data["since"], until=data["until"],
                 events_created_by_implementation=totals, truncated_jobs=data["truncated"],
                 url=_url("/app/monitoring", site=",".join(ids), **{"from": data["from"], "to": data["to"]}),
                 note="events_created = new in scraper0's shared store (not what a downstream app imported). "
                      "started_by is recorded only for runs after it shipped.")


# ---------------------------------------------------------------------- registry

_LIMIT = {"type": "integer", "minimum": 1, "maximum": MAX_LIMIT, "default": DEFAULT_LIMIT,
          "description": f"How many to return (default {DEFAULT_LIMIT}, at most {MAX_LIMIT})."}
_FROM = {"type": "string", "description": "Only from this moment on: ISO date or date-time (UTC), inclusive."}
_TO = {"type": "string", "description": "Only before this moment: ISO date or date-time (UTC), exclusive."}


@dataclass(frozen=True)
class Tool:
    name: str
    description: str
    input_schema: dict
    run: Callable[[Any, Scope, dict], dict]


def _schema(**props: dict) -> dict:
    return {"type": "object", "properties": props, "additionalProperties": False}


TOOLS: list[Tool] = [
    Tool("list_sites",
         "Websites onboarded in scraper0, with their actions (name, kind, status). Search by name or URL with q.",
         _schema(q={"type": "string", "description": "Text in the site id, name or URL."}, limit=_LIMIT),
         list_sites),
    Tool("list_actions",
         "Actions (recipes) on onboarded sites: what scraper0 can read or do on each site, whether a version is "
         "locked, and its health (last success, last failure and error, consecutive failures, item count).",
         _schema(site_id={"type": "string", "description": "Only this site, e.g. karmana-in."},
                 status={"type": "string", "enum": ["draft", "locked", "broken"]},
                 kind={"type": "string", "enum": ["read", "write"]}, limit=_LIMIT),
         list_actions),
    Tool("list_jobs",
         "Runs in scraper0 (refreshes, learns, lookups, writes), newest first: status, site and action, item counts, "
         "error. from/to filter on when the job was created.",
         _schema(status={"type": "string", "enum": list(JOB_STATUSES)}, kind={"type": "string", "enum": list(JOB_KINDS)},
                 site_id={"type": "string", "description": "Only jobs on this site."}, **{"from": _FROM, "to": _TO},
                 limit=_LIMIT),
         list_jobs),
    Tool("list_items",
         "Items scraper0 has scraped and stored (events by default entity), newest first, with their fields and source "
         "link. from/to filter on `dates`: first_seen (default: when scraper0 first found it), updated (content last "
         "changed) or last_seen.",
         _schema(site_id={"type": "string"}, action={"type": "string", "description": "e.g. fetch_events"},
                 entity={"type": "string", "description": "e.g. event"},
                 q={"type": "string", "description": "Text anywhere in the item."},
                 dates={"type": "string", "enum": list(_ITEM_DATES), "default": "first_seen"},
                 **{"from": _FROM, "to": _TO}, limit=_LIMIT),
         list_items),
    Tool("monitoring",
         "What scraper0 did on each site by version: runs, successes and failures, events created / updated / "
         "unchanged, and how many events each kind of implementation (hard-coded, recipe, action plan) created; plus "
         "what started the runs (API key, dashboard, scheduler). Platform-wide, the same for everyone.",
         _schema(site_id={"type": "string", "description": "Only this site, e.g. mybharat-gov-in; several separated "
                                                          "by commas. Omit for every site."},
                 days={"type": "integer", "minimum": 0, "maximum": 730, "default": 30,
                       "description": "Look back this many days (0 = all history). Ignored when from or to is given."},
                 **{"from": {"type": "string", "description": "First day (YYYY-MM-DD, IST), included."},
                    "to": {"type": "string", "description": "Last day (YYYY-MM-DD, IST), included."}}),
         monitoring),
]
BY_NAME = {t.name: t for t in TOOLS}
