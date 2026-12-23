"""Analytics: what scraper0 got done, which errors it hit, which attributes came back missing.

Built at request time from the jobs table (and the action catalogue), like services/monitoring.py. Everyone who is
signed in sees the same platform-wide numbers.

* **Done** is named from the action itself: "<Entity>s · <kind>" ("Events · read", "Issues · write"), so a new action
  needs no change here. A list read counts the items it stored for the first time, a lookup counts successful
  lookups, a write counts submits that went through (`outcome_unknown` ones are counted apart).
* **Errors** are the exact `jobs.error` text of every failed run, grouped by message (digits and long ids collapsed)
  and site, action and version.
* **Attributes missing** come from `result.attributes`, which a refresh records from release onwards: how many stored
  items lacked each optional attribute, and how many were dropped for lacking a required one. The same items are read on
  every run, so a group shows its latest run in the window (not a sum), and a day shows that day's latest run. Runs before
  the release report nothing; `attribute_runs` says how many runs did.
"""
from __future__ import annotations

import re
from collections import defaultdict
from datetime import date, timedelta

from sqlalchemy import select

from scraper0.core.dates import IST
from scraper0.db.models import ActionVersion, Job, Site, SiteAction, WriteRecord, now
from scraper0.services.monitoring import IMPLEMENTATION_LABEL, MAX_DAYS, MAX_JOBS, _aware, _iso, window

OPS = {"site_refresh": "refresh", "site_learn": "learn", "site_lookup": "lookup", "connector": "lookup",
       "site_write": "write"}
LEARN_LABEL = "Learning and repair"
RECENT = timedelta(hours=24)            # an error seen within this long is "still happening"
_ID = re.compile(r"\b[0-9a-f]{8,}\b", re.I)
_NUM = re.compile(r"\d+")

__all__ = ["MAX_DAYS", "build", "label_for", "fingerprint"]


def plural(word: str) -> str:
    """issue_status → Issue statuses, event → Events, entity → Entities."""
    w = (word or "item").replace("_", " ").strip().lower() or "item"
    if re.search(r"(s|x|z|ch|sh)$", w):
        w += "es"
    elif re.search(r"[^aeiou]y$", w):
        w = w[:-1] + "ies"
    else:
        w += "s"
    return w.capitalize()


def label_for(entity: str | None, kind: str | None) -> str:
    """The name of what an action produces, from its entity and kind: Events · read, Issues · write."""
    return f"{plural(entity or 'item')} · {kind or 'read'}"


def fingerprint(message: str) -> str:
    """Errors that differ only by a number or an id are the same error."""
    return _NUM.sub("#", _ID.sub("…", message or "")).strip()[:300]


def _percentile(values: list[float], q: float) -> float | None:
    if not values:
        return None
    v = sorted(values)
    return round(v[min(len(v) - 1, int(q * len(v)))], 1)


def _job_fields(j: Job) -> tuple[str | None, str | None, int | None]:
    inp = j.input if isinstance(j.input, dict) else {}
    res = j.result if isinstance(j.result, dict) else {}
    site = inp.get("site_id") if isinstance(inp.get("site_id"), str) else None
    action = inp.get("site_action") or inp.get("action")
    version = res.get("version") if isinstance(res.get("version"), int) else inp.get("version")
    return site, action if isinstance(action, str) else None, version if isinstance(version, int) else None


def _count(d: dict, key: str, n: int) -> None:
    d[key] = d.get(key, 0) + n


def build(action: str | None = None, site_ids: list[str] | None = None, version: int | None = None,
          days: int | None = 30, start: date | None = None, end: date | None = None) -> dict:
    """`action` is an action name, "learn" for learning and repair, or None for all. `version` narrows to one version."""
    from scraper0.db.session import session_scope
    site_ids = [x for x in (site_ids or []) if x] or None
    since, until, days = window(days, start, end)
    generated = now()
    with session_scope() as s:
        q = select(Job).where(Job.kind.in_(tuple(OPS)))
        if since is not None:
            q = q.where(Job.created_at >= since)
        if until is not None:
            q = q.where(Job.created_at < until)
        if site_ids:
            q = q.where(Job.input["site_id"].as_string().in_(site_ids))
        jobs = list(s.scalars(q.order_by(Job.created_at.desc()).limit(MAX_JOBS + 1)))
        truncated = len(jobs) > MAX_JOBS
        jobs = list(reversed(jobs[:MAX_JOBS]))

        names = {x.site_id: x.name for x in s.scalars(select(Site))}
        meta: dict[tuple, dict] = {}
        catalog: dict[str, dict] = {}
        impl_of: dict[tuple, str] = {}
        versions_of: dict[int, list[ActionVersion]] = defaultdict(list)
        for v in s.scalars(select(ActionVersion).order_by(ActionVersion.version)):
            versions_of[v.action_id].append(v)
        for a in s.scalars(select(SiteAction).order_by(SiteAction.site_id, SiteAction.name)):
            meta[(a.site_id, a.name)] = {"entity": a.entity, "kind": a.kind, "mode": a.mode}
            site = catalog.setdefault(a.site_id, {"site_id": a.site_id, "name": names.get(a.site_id, a.site_id), "actions": {}})
            act = site["actions"].setdefault(a.name, {"action": a.name, "entity": a.entity, "kind": a.kind, "mode": a.mode,
                                                       "label": label_for(a.entity, a.kind), "locked_version": a.locked_version,
                                                       "versions": []})
            for v in versions_of.get(a.id, []):
                snap = v.implementation_snapshot if isinstance(v.implementation_snapshot, dict) else {}
                label = IMPLEMENTATION_LABEL.get(snap.get("implementation") or a.implementation, a.implementation)
                impl_of[(a.site_id, a.name, v.version)] = label
                act["versions"].append({"version": v.version, "label": f"v{v.version} {label}", "implementation": label,
                                        "status": v.status})
        write_ids = [j.id for j in jobs if OPS[j.kind] == "write"]
        unknown = set()
        if write_ids:
            for i in range(0, len(write_ids), 500):
                unknown |= set(s.scalars(select(WriteRecord.job_id).where(WriteRecord.job_id.in_(write_ids[i:i + 500]),
                                                                          WriteRecord.status == "outcome_unknown")))

    cards: dict[str, dict] = {}
    daily: dict[tuple, dict] = {}
    errors: dict[tuple, dict] = {}
    attrs: dict[tuple, dict] = {}
    seconds: list[float] = []
    refresh_runs = attribute_runs = 0
    for j in jobs:
        op = OPS[j.kind]
        site, name, ver = _job_fields(j)
        if site is None or name is None:
            continue
        if action == "learn" and op != "learn":
            continue
        if action and action != "learn" and (op == "learn" or name != action):
            continue
        if version is not None and ver != version:
            continue
        info = meta.get((site, name), {})
        if op == "learn":
            label = LEARN_LABEL
        elif info:
            label = label_for(info.get("entity"), info.get("kind"))
        else:
            label = f"{name} (removed)"          # an action that no longer exists: kept in the history, not given a card
        res = j.result if isinstance(j.result, dict) else {}
        stored = res.get("stored") if isinstance(res.get("stored"), dict) else {}
        ok, bad = j.status == "succeeded", j.status == "failed"
        done = 0
        if ok and op == "refresh":
            done = int(stored.get("created") or 0)
        elif ok and op in ("lookup", "write"):
            done = 1
        created_at = _aware(j.created_at)
        day = created_at.astimezone(IST).date().isoformat()
        row = daily.setdefault((day, site, name, ver, label), {"done": 0, "failed": 0, "missing": {}, "dropped": {}})
        row["done"] += done
        row["failed"] += 1 if bad else 0

        if op != "learn" and info:
            card = cards.setdefault(label, {"label": label, "entity": info.get("entity") or "item", "kind": info.get("kind") or "read",
                                            "mode": info.get("mode") or "list",
                                            "done": 0, "updated": 0, "unknown": 0, "runs": 0, "failed": 0})
            card["done"] += done
            card["updated"] += int(stored.get("updated") or 0)
            card["unknown"] += 1 if j.id in unknown else 0
            card["runs"] += 1
            card["failed"] += 1 if bad else 0
        if op != "learn" and ok and j.started_at and j.finished_at:
            seconds.append((_aware(j.finished_at) - _aware(j.started_at)).total_seconds())

        if bad:
            msg = (j.error or "").strip() or "The run failed without an error message"
            e = errors.setdefault((site, name, ver, op, fingerprint(msg)), {
                "message": msg, "site_id": site, "action": name, "version": ver, "label": label, "count": 0,
                "first_at": created_at, "last_at": created_at, "latest_job_id": j.id, "unknown_outcome": j.id in unknown})
            e["count"] += 1
            if created_at >= e["last_at"]:
                e["message"], e["last_at"], e["latest_job_id"], e["unknown_outcome"] = msg, created_at, j.id, j.id in unknown
            e["first_at"] = min(e["first_at"], created_at)

        if op == "refresh":
            refresh_runs += 1
            report = res.get("attributes") if isinstance(res.get("attributes"), dict) else None
            if ok and report is not None:
                attribute_runs += 1
                # what a site looks like now, not a sum over runs (the same items are read again every run): the latest run
                # of the version in the window gives the group's numbers, the latest run of each day gives that day's
                g = attrs.setdefault((site, name, ver), {"site_id": site, "action": name, "version": ver, "label": label,
                                                         "entity": info.get("entity") or "item", "runs": 0})
                missing = {k: int(n) for k, n in (report.get("missing") or {}).items()}
                dropped = {k: int(n) for k, n in (report.get("dropped") or {}).items()}
                g.update(runs=g["runs"] + 1, checked=int(report.get("checked") or 0), missing=missing, dropped=dropped,
                         last_at=created_at)
                row["missing"], row["dropped"] = dict(missing), dict(dropped)

    def version_label(site: str, name: str, ver: int | None) -> str:
        return f"v{ver} {impl_of.get((site, name, ver), 'removed')}" if ver is not None else "no version"

    error_rows = sorted(errors.values(), key=lambda e: (e["last_at"] < generated - RECENT, -e["count"]))
    return {
        "window_days": days, "since": _iso(since), "until": _iso(until), "generated_at": _iso(generated), "truncated": truncated,
        "filters": {"action": action, "site_ids": site_ids or [], "version": version},
        "catalog": [{**x, "actions": list(x["actions"].values())} for x in catalog.values()],
        "cards": list(cards.values()),
        "run_time": {"p50": _percentile(seconds, 0.5), "p95": _percentile(seconds, 0.95), "runs": len(seconds)},
        "daily": [{"date": k[0], "site_id": k[1], "action": k[2], "version": k[3], "label": k[4], **v}
                  for k, v in sorted(daily.items(), key=lambda kv: (kv[0][0], kv[0][1], kv[0][2], kv[0][3] or -1))],
        "errors": [{"message": e["message"], "site_id": e["site_id"], "action": e["action"], "version": e["version"],
                    "version_label": version_label(e["site_id"], e["action"], e["version"]), "label": e["label"],
                    "count": e["count"], "first_at": _iso(e["first_at"]), "last_at": _iso(e["last_at"]),
                    "recent": e["last_at"] >= generated - RECENT, "latest_job_id": e["latest_job_id"],
                    "outcome_unknown": e["unknown_outcome"]} for e in error_rows],
        "attributes": [{**g, "last_at": _iso(g["last_at"]), "version_label": version_label(g["site_id"], g["action"], g["version"])}
                       for g in sorted(attrs.values(), key=lambda g: (g["site_id"], g["action"], g["version"] or -1))
                       if g["missing"] or g["dropped"]],
        "attribute_runs": {"reporting": attribute_runs, "refresh_runs": refresh_runs},
    }
