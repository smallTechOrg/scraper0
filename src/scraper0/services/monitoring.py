"""Monitoring: what scraper0 did on each site, by version: how many runs, how many events each version created, what
started the runs. Computed at query time from the jobs and the versions, so the history that is already there counts.

A refresh job's input carries the version it ran (also when it failed) and its result the numbers: `count` (events read)
and `stored` ({created, updated, unchanged} in the shared store). Learns, lookups and writes are counted next to them.
Jobs started since this shipped also carry `trigger`: what started the run (a read, "Refresh now", a schedule, a learn,
a lookup, a write), through which API key (its label, never the secret), the dashboard, or the scheduler.

Everyone who is signed in sees the same platform-wide numbers (runs of every tenant)."""
from __future__ import annotations

from collections import Counter, defaultdict
from datetime import date, datetime, time, timedelta, timezone

from sqlalchemy import select

from scraper0.core.dates import IST
from scraper0.db.models import ActionVersion, Job, Site, SiteAction, Tenant, now

KINDS = ("site_refresh", "site_learn", "site_lookup", "site_write", "connector")
OTHER = {"site_learn": "learn", "site_lookup": "lookup", "connector": "lookup", "site_write": "write"}
IMPLEMENTATION_LABEL = {"code": "hard-coded", "learned": "recipe", "plan": "action plan"}
MAX_JOBS = 20000                # a safety cap on how many jobs one request reads
MAX_DAYS = 730


def trigger_from(principal, by: str) -> dict:
    """What started a run, from who called: an API key (its label and shown prefix), a signed-in person (no name is
    stored), and what they asked for (`by`: read, refresh_now, learn, repair, lookup, write)."""
    if getattr(principal, "via", None) == "api_key":
        return {"by": by, "via": "api_key", "key": principal.api_key_name, "key_prefix": principal.api_key_prefix}
    return {"by": by, "via": "dashboard"}


def _aware(d: datetime | None) -> datetime | None:
    if d is None:
        return None
    return d if d.tzinfo else d.replace(tzinfo=timezone.utc)


def _iso(d: datetime | None) -> str | None:
    d = _aware(d)
    return d.isoformat() if d else None


def _job_site(j: Job) -> tuple[str | None, str | None, int | None]:
    inp = j.input if isinstance(j.input, dict) else {}
    result = j.result if isinstance(j.result, dict) else {}
    site = inp.get("site_id") if isinstance(inp.get("site_id"), str) else None
    action = inp.get("site_action") or inp.get("action")
    version = result.get("version") if isinstance(result.get("version"), int) else inp.get("version")
    return site, action if isinstance(action, str) else None, version if isinstance(version, int) else None


def _empty_bucket() -> dict:
    return {"refresh": {"runs": 0, "succeeded": 0, "failed": 0, "cancelled": 0, "in_progress": 0, "created": 0, "updated": 0,
                        "unchanged": 0, "reads": [], "seconds": [], "first_run": None, "last_run": None,
                        "last_error": None, "last_error_at": None},
            "other": {"learn": {"runs": 0, "failed": 0}, "lookup": {"runs": 0, "failed": 0},
                      "write": {"runs": 0, "failed": 0}},
            "triggers": Counter()}


def window(days: int | None, start: date | None, end: date | None) -> tuple[datetime | None, datetime | None, int | None]:
    """→ (since, until, days): the last `days` (None = all history), or `start`..`end` as IST calendar days, both included,
    either may be open (then `days` is None). `until` is exclusive."""
    if start is not None or end is not None:
        since = datetime.combine(start, time.min, tzinfo=IST).astimezone(timezone.utc) if start else None
        until = datetime.combine(end + timedelta(days=1), time.min, tzinfo=IST).astimezone(timezone.utc) if end else None
        return since, until, None
    return (now() - timedelta(days=days) if days else None), None, days


def build(site_ids: list[str] | None = None, days: int | None = 30, start: date | None = None,
          end: date | None = None) -> dict:
    """The dashboard data. `site_ids` None/empty = every site. The window is `start`..`end` (IST calendar days, both
    included, either may be open) when either is given, else the last `days` (None = all history)."""
    from scraper0.db.session import session_scope
    site_ids = [x for x in (site_ids or []) if x] or None
    since, until, days = window(days, start, end)
    with session_scope() as s:
        q = select(Job).where(Job.kind.in_(KINDS))
        if since is not None:
            q = q.where(Job.created_at >= since)
        if until is not None:
            q = q.where(Job.created_at < until)
        if site_ids:
            q = q.where(Job.input["site_id"].as_string().in_(site_ids))
        jobs = list(s.scalars(q.order_by(Job.created_at.desc()).limit(MAX_JOBS + 1)))
        truncated = len(jobs) > MAX_JOBS
        jobs = list(reversed(jobs[:MAX_JOBS]))
        tenants = {t.id: t.slug for t in s.scalars(select(Tenant))}
        sites = {x.site_id: x for x in s.scalars(select(Site).where(Site.site_id.in_(site_ids)) if site_ids else select(Site))}
        rq = select(SiteAction, ActionVersion).join(ActionVersion, ActionVersion.action_id == SiteAction.id)
        rows = s.execute(rq.where(SiteAction.site_id.in_(site_ids)) if site_ids else rq).all()
        actions: dict[tuple, dict] = {}
        versions: dict[tuple, dict] = {}
        for a, v in rows:
            actions[(a.site_id, a.name)] = {"kind": a.kind, "mode": a.mode, "status": a.status,
                                            "locked_version": a.locked_version, "implementation": a.implementation}
            snap = v.implementation_snapshot if isinstance(v.implementation_snapshot, dict) else {}
            versions[(a.site_id, a.name, v.version)] = {
                "implementation": snap.get("implementation") or a.implementation, "status": v.status,
                "locked_by": v.locked_by, "locked_at": _iso(v.locked_at)}

    buckets: dict[tuple, dict] = defaultdict(_empty_bucket)
    daily: dict[tuple, dict] = defaultdict(lambda: {"created": 0, "runs": 0, "failed": 0})
    for j in jobs:
        site, action, version = _job_site(j)
        if site is None or action is None:
            continue
        b = buckets[(site, action, version)]
        trig = (j.input or {}).get("trigger") if isinstance(j.input, dict) else None
        trig = trig if isinstance(trig, dict) else {}
        b["triggers"][(trig.get("by"), trig.get("via"), trig.get("key"), trig.get("key_prefix"),
                       tenants.get(j.tenant_id) or "?")] += 1
        if j.kind != "site_refresh":
            o = b["other"][OTHER[j.kind]]
            o["runs"] += 1
            o["failed"] += j.status == "failed"
            continue
        r = b["refresh"]
        r["runs"] += 1
        created_at = _aware(j.created_at)
        if r["first_run"] is None or created_at < r["first_run"]:
            r["first_run"] = created_at
        if r["last_run"] is None or created_at > r["last_run"]:
            r["last_run"] = created_at
        day = (site, action, version, created_at.astimezone(IST).date().isoformat())
        daily[day]["runs"] += 1
        if j.status == "succeeded":
            r["succeeded"] += 1
            res = j.result if isinstance(j.result, dict) else {}
            stored = res.get("stored") if isinstance(res.get("stored"), dict) else {}
            for k in ("created", "updated", "unchanged"):
                r[k] += int(stored.get(k) or 0)
            daily[day]["created"] += int(stored.get("created") or 0)
            if isinstance(res.get("count"), int):
                r["reads"].append(res["count"])
            if j.started_at and j.finished_at:
                r["seconds"].append((_aware(j.finished_at) - _aware(j.started_at)).total_seconds())
        elif j.status == "failed":
            r["failed"] += 1
            daily[day]["failed"] += 1
            if r["last_error_at"] is None or created_at > r["last_error_at"]:
                r["last_error"], r["last_error_at"] = (j.error or "")[:300] or None, created_at
        elif j.status == "cancelled":
            r["cancelled"] += 1
        else:
            r["in_progress"] += 1

    # every version that exists is listed (a retired connector with no run in the window still shows), plus any version
    # that only the jobs remember (an action that has since been removed)
    keys = set(versions) | set(buckets)
    out_sites: dict[str, dict] = {}
    for site, action, version in sorted(keys, key=lambda k: (k[0], k[1], k[2] if k[2] is not None else -1)):
        meta = versions.get((site, action, version))
        b = buckets.get((site, action, version)) or _empty_bucket()
        r = b["refresh"]
        impl = meta["implementation"] if meta else None
        row = {
            "version": version, "implementation": impl, "label": IMPLEMENTATION_LABEL.get(impl or "", "removed" if meta is None else impl),
            "status": meta["status"] if meta else "removed", "locked_by": meta["locked_by"] if meta else None,
            "locked_at": meta["locked_at"] if meta else None,
            "refresh": {"runs": r["runs"], "succeeded": r["succeeded"], "failed": r["failed"], "cancelled": r["cancelled"],
                        "in_progress": r["in_progress"], "events_created": r["created"], "events_updated": r["updated"],
                        "events_unchanged": r["unchanged"],
                        "avg_events_read": round(sum(r["reads"]) / len(r["reads"]), 1) if r["reads"] else None,
                        "last_events_read": r["reads"][-1] if r["reads"] else None,
                        "avg_seconds": round(sum(r["seconds"]) / len(r["seconds"]), 1) if r["seconds"] else None,
                        "first_run": _iso(r["first_run"]), "last_run": _iso(r["last_run"]),
                        "last_error": r["last_error"], "last_error_at": _iso(r["last_error_at"])},
            "other": b["other"],
            "triggers": [{"by": by, "via": via, "key": key, "key_prefix": prefix, "tenant": tenant, "runs": n}
                         for (by, via, key, prefix, tenant), n in b["triggers"].most_common()],
        }
        site_entry = out_sites.get(site)
        if site_entry is None:
            info = sites.get(site)
            site_entry = out_sites[site] = {"site_id": site, "name": info.name if info else site,
                                            "base_url": info.base_url if info else None,
                                            "events_created_by_implementation": {}, "actions": {}}
        by_impl = site_entry["events_created_by_implementation"]
        by_impl[row["label"]] = by_impl.get(row["label"], 0) + r["created"]
        act = site_entry["actions"].get(action)
        if act is None:
            info = actions.get((site, action)) or {}
            act = site_entry["actions"][action] = {"action": action, "kind": info.get("kind"), "mode": info.get("mode"),
                                                   "status": info.get("status", "removed"),
                                                   "locked_version": info.get("locked_version"), "versions": []}
        act["versions"].append(row)
    for entry in out_sites.values():
        entry["actions"] = list(entry["actions"].values())

    series = [{"site_id": k[0], "action": k[1], "version": k[2], "date": k[3], **v}
              for k, v in sorted(daily.items(), key=lambda kv: (kv[0][3], kv[0][0], kv[0][1], kv[0][2] or -1))]
    return {"window_days": days, "site_ids": site_ids or [], "since": _iso(since), "until": _iso(until),
            "from": start.isoformat() if start else None, "to": end.isoformat() if end else None,
            "generated_at": _iso(now()),
            "truncated": truncated, "sites": list(out_sites.values()), "daily": series}
