"""Pacing of local jobs per (person, site) (spec/local-runner.md P2.5, A46).

A caller must not be able to burn a person's account: every local job (render and plan) reserves a slot here at
submit, after its runner was resolved online and before it is queued. The person is the runner's `users.id` (the
same account in every tenant), the site is the job's `site_id`. A job counts when it is queued, whatever its
outcome. A "day" is the calendar day in Asia/Kolkata.

The counters live in `runner_pacing`, changed by ONE conditional UPDATE: atomic on Postgres (row lock, the WHERE is
re-checked after a wait) and on SQLite (one writer). No session is held beyond the reservation itself.
"""
from __future__ import annotations

import math
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone

import structlog
from sqlalchemy import case, select, update
from sqlalchemy.exc import IntegrityError

from scraper0.db.models import RunnerPacing, now
from scraper0.db.session import session_scope
from scraper0.services.sites import SiteError

log = structlog.get_logger(__name__)


@dataclass(frozen=True)
class Limits:
    min_interval_s: int
    daily_cap: int


BUILTIN: dict[str, Limits] = {"linkedin-com": Limits(20, 80)}
DEFAULT = Limits(0, 1000)
MAX_INTERVAL_S = 3600
KOLKATA = timezone(timedelta(hours=5, minutes=30), "Asia/Kolkata")     # no daylight saving: a fixed offset is exact
FIELDS = {"min_interval_s": "pace_min_interval_s", "daily_cap": "pace_daily_cap"}


def builtin(site_id: str) -> Limits:
    """The built-in limits of a site: the loosest values an admin may set."""
    return BUILTIN.get(site_id, DEFAULT)


def effective(site) -> Limits:
    """The limits in force for a `Site` row: its own values (sites.pace_*), never looser than builtin()."""
    base = builtin(site.site_id)
    interval, cap = site.pace_min_interval_s, site.pace_daily_cap
    interval = base.min_interval_s if not _is_int(interval) else max(base.min_interval_s, min(interval, MAX_INTERVAL_S))
    cap = base.daily_cap if not _is_int(cap) else max(1, min(base.daily_cap, cap))
    return Limits(interval, cap)


def _is_int(v) -> bool:
    return isinstance(v, int) and not isinstance(v, bool)


def check_setting(site_id: str, value) -> dict:
    """The `pacing` object of `PATCH /v2/sites/{site_id}` → the column values to write ({"pace_min_interval_s"?,
    "pace_daily_cap"?}, only the keys sent; None returns a field to the built-in value). SiteError(422,
    "invalid_input") for anything but an object of those two keys holding integers (not booleans) or null, and
    for a value looser than the built-in limit or out of range."""
    base = builtin(site_id)
    if not isinstance(value, dict):
        raise SiteError(422, "invalid_input", "pacing must be an object: {\"min_interval_s\"?, \"daily_cap\"?}")
    unknown = sorted(str(k) for k in value if k not in FIELDS)
    if unknown:
        raise SiteError(422, "invalid_input", f"pacing has unknown keys: {', '.join(unknown)} "
                                              "(allowed: min_interval_s, daily_cap)")
    out: dict = {}
    if "min_interval_s" in value:
        v = value["min_interval_s"]
        if v is not None and (not _is_int(v) or not base.min_interval_s <= v <= MAX_INTERVAL_S):
            raise SiteError(422, "invalid_input", f"pacing.min_interval_s must be an integer from "
                                                  f"{base.min_interval_s} to {MAX_INTERVAL_S} for {site_id} "
                                                  f"(its built-in limit is {base.min_interval_s} s), or null")
        out["pace_min_interval_s"] = v
    if "daily_cap" in value:
        v = value["daily_cap"]
        if v is not None and (not _is_int(v) or not 1 <= v <= base.daily_cap):
            raise SiteError(422, "invalid_input", f"pacing.daily_cap must be an integer from 1 to {base.daily_cap} "
                                                  f"for {site_id} (its built-in limit is {base.daily_cap} a day), "
                                                  "or null")
        out["pace_daily_cap"] = v
    return out


def _utc(dt: datetime) -> datetime:
    return dt.replace(tzinfo=timezone.utc) if dt.tzinfo is None else dt.astimezone(timezone.utc)


def day_of(at: datetime) -> str:
    """The Asia/Kolkata calendar date of an instant, YYYY-MM-DD."""
    return _utc(at).astimezone(KOLKATA).date().isoformat()


def seconds_to_midnight(at: datetime) -> int:
    """Whole seconds (at least 1) from `at` to the next midnight in Asia/Kolkata."""
    local = _utc(at).astimezone(KOLKATA)
    midnight = datetime.combine(local.date() + timedelta(days=1), datetime.min.time(), tzinfo=KOLKATA)
    return max(1, math.ceil((midnight - local).total_seconds()))


def _seconds_to_end_of(day: str, at: datetime) -> int:
    """Whole seconds (at least 1) from `at` to the midnight (Asia/Kolkata) that ends the calendar day `day`."""
    end = datetime.combine(date.fromisoformat(day) + timedelta(days=1), datetime.min.time(), tzinfo=KOLKATA)
    return max(1, math.ceil((end - _utc(at)).total_seconds()))


def _ensure_row(user_id: str, site_id: str) -> None:
    """Insert the (person, site) row when it is missing, in its own short session. One write statement (INSERT … ON
    CONFLICT DO NOTHING): no read before it, so a concurrent insert of the same row is neither an error nor, on
    SQLite, a stale read snapshot upgraded to a write."""
    values = {"user_id": user_id, "site_id": site_id, "last_job_at": None, "day": "", "day_count": 0}
    try:
        with session_scope() as s:
            dialect = s.get_bind().dialect.name
            if dialect in ("sqlite", "postgresql"):
                if dialect == "sqlite":
                    from sqlalchemy.dialects.sqlite import insert
                else:
                    from sqlalchemy.dialects.postgresql import insert
                s.execute(insert(RunnerPacing).values(**values).on_conflict_do_nothing())
            elif s.get(RunnerPacing, (user_id, site_id)) is None:
                s.add(RunnerPacing(**values))
    except IntegrityError:          # inserted meanwhile by a concurrent submit
        pass


def reserve(user_id: str, site_id: str, limits: Limits, at: datetime | None = None) -> None:
    """Count one local job of this person on this site, or refuse it. SiteError(429, "runner_rate_limited",
    message, retry_after_s=n, limit="interval" | "daily"); nothing is counted when it is refused."""
    at = _utc(at or now())
    today = day_of(at)
    # 1. the row
    _ensure_row(user_id, site_id)
    # 2. one conditional UPDATE: one row changed = allowed
    P = RunnerPacing
    conds = [P.user_id == user_id, P.site_id == site_id, (P.day < today) | (P.day_count < limits.daily_cap)]
    if limits.min_interval_s > 0:
        # no interval clause at 0: a submit whose clock reading is older than a concurrent winner's must not be
        # refused for a limit that does not exist
        conds.append(P.last_job_at.is_(None) | (P.last_job_at <= at - timedelta(seconds=limits.min_interval_s)))
    # last_job_at never moves backwards: the later of the stored instant and this one
    last_job_at = case((P.last_job_at.is_not(None) & (P.last_job_at > at), P.last_job_at), else_=at)
    # nor does the day: a submit whose clock reading falls on an earlier day than the stored one (a race at
    # midnight India time) counts toward the stored day and never resets it. ISO dates compare as text; "" (a new
    # row) is earlier than any day.
    with session_scope() as s:
        won = s.execute(update(P).where(*conds)
                        .values(last_job_at=last_job_at, day=case((P.day > today, P.day), else_=today),
                                day_count=case((P.day >= today, P.day_count + 1), else_=1))
                        .execution_options(synchronize_session=False)).rowcount
        if won:
            return
        row = s.scalar(select(P).where(P.user_id == user_id, P.site_id == site_id))
        last = _utc(row.last_job_at) if row is not None and row.last_job_at is not None else None
        daily = row is not None and row.day >= today and row.day_count >= limits.daily_cap
        counted_day = row.day if row is not None and row.day > today else today
    # 3. refused: daily wins when both hold
    if daily:
        limit, wait = "daily", _seconds_to_end_of(counted_day, at)
        reads = "one read" if limits.daily_cap == 1 else f"{limits.daily_cap} reads"
        message = (f"{site_id} allows {reads} per person a day: try again in {wait} s "
                   "(the count starts again at midnight India time)")
    else:
        limit = "interval"
        left = (last + timedelta(seconds=limits.min_interval_s) - at).total_seconds() if last else 1
        wait = max(1, math.ceil(left))
        message = f"{site_id} allows one read every {limits.min_interval_s} s per person: try again in {wait} s"
    # no site, action or email in this log line (spec/local-runner.md "Logging"); the user id is not an email
    log.info("local_call_refused", code="runner_rate_limited", user_id=user_id, limit=limit, retry_after_s=wait)
    raise SiteError(429, "runner_rate_limited", message, retry_after_s=wait, limit=limit)
