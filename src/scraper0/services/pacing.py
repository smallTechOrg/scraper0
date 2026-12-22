"""Pacing of local jobs per (person, site) (spec/local-runner.md P2.5, reworked by P3.6; A46, A57 to A61).

A caller must not be able to burn a person's account: every local job (render and plan) reserves a slot here at
submit, after its runner was resolved online and before it is queued. The person is the runner's `users.id` (the
same account in every tenant), the site is the job's `site_id`. A "day" is the calendar day in Asia/Kolkata.

Four fences, all on the (person, site) row of `runner_pacing`:
- the interval between two calls and the calls a day (`daily_cap`, counted when queued, never refunded);
- the page loads a day (`daily_page_loads`): reserved at submit for the plan's upper bound, settled from the
  `usage.page_loads` the runner reports (unused loads refunded, an overrun charged), refunded in full for a job
  that was never claimed;
- a cool-down after a safety stop (`after_failure`), which refuses every call of that person on that site;
- the error streak: 5 failures in a row with a code of STREAK_CODES set a 15-minute cool-down of kind error_streak.

Every write is ONE conditional UPDATE: atomic on Postgres (row lock, the WHERE is re-checked after a wait) and on
SQLite (one writer). No session is held beyond the reservation itself.
"""
from __future__ import annotations

import math
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone

import structlog
from sqlalchemy import case, false, select, update
from sqlalchemy.exc import IntegrityError

from scraper0.db.models import Job, RunnerPacing, Site, now
from scraper0.db.session import session_scope
from scraper0.services.sites import SiteError

log = structlog.get_logger(__name__)


@dataclass(frozen=True)
class Limits:
    min_interval_s: int
    daily_cap: int                          # calls per person per site per day
    daily_page_loads: int = 10_000          # page loads per person per site per day


BUILTIN: dict[str, Limits] = {"linkedin-com": Limits(20, 2000, 2000)}
DEFAULT = Limits(0, 1000, 10_000)
MAX_INTERVAL_S = 3600
KOLKATA = timezone(timedelta(hours=5, minutes=30), "Asia/Kolkata")     # no daylight saving: a fixed offset is exact
FIELDS = {"min_interval_s": "pace_min_interval_s", "daily_cap": "pace_daily_cap",
          "daily_page_loads": "pace_daily_page_loads"}
COOLDOWN_S = {"rate_limited": 900, "captcha": 900, "checkpoint": 300, "logout": 300, "error_streak": 900}
SAFETY_KIND = {"site_rate_limited": "rate_limited", "site_captcha": "captcha", "site_checkpoint": "checkpoint",
               "runner_needs_login": "logout", "runner_session_missing": "session_missing"}
STREAK_CODES = {"site_http_error", "job_timeout"}
STREAK_LIMIT = 5
KIND_WORDS = {"rate_limited": "a rate limit", "captcha": "a captcha", "checkpoint": "a security check",
              "logout": "a sign-in page", "error_streak": f"{STREAK_LIMIT} errors in a row"}


def builtin(site_id: str) -> Limits:
    """The built-in limits of a site: the loosest values an admin may set."""
    return BUILTIN.get(site_id, DEFAULT)


def effective(site) -> Limits:
    """The limits in force for a `Site` row: its own values (sites.pace_*), never looser than builtin()."""
    base = builtin(site.site_id)
    interval, cap = site.pace_min_interval_s, site.pace_daily_cap
    loads = getattr(site, "pace_daily_page_loads", None)
    interval = base.min_interval_s if not _is_int(interval) else max(base.min_interval_s, min(interval, MAX_INTERVAL_S))
    cap = base.daily_cap if not _is_int(cap) else max(1, min(base.daily_cap, cap))
    loads = base.daily_page_loads if not _is_int(loads) else max(1, min(base.daily_page_loads, loads))
    return Limits(interval, cap, loads)


def _is_int(v) -> bool:
    return isinstance(v, int) and not isinstance(v, bool)


def check_setting(site_id: str, value) -> dict:
    """The `pacing` object of `PATCH /v2/sites/{site_id}` → the column values to write ({"pace_min_interval_s"?,
    "pace_daily_cap"?, "pace_daily_page_loads"?}, only the keys sent; None returns a field to the built-in value).
    SiteError(422, "invalid_input") for anything but an object of those keys holding integers (not booleans) or
    null, and for a value looser than the built-in limit or out of range."""
    base = builtin(site_id)
    if not isinstance(value, dict):
        raise SiteError(422, "invalid_input", "pacing must be an object: {\"min_interval_s\"?, \"daily_cap\"?, "
                                              "\"daily_page_loads\"?}")
    unknown = sorted(str(k) for k in value if k not in FIELDS)
    if unknown:
        raise SiteError(422, "invalid_input", f"pacing has unknown keys: {', '.join(unknown)} "
                                              "(allowed: min_interval_s, daily_cap, daily_page_loads)")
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
    if "daily_page_loads" in value:
        v = value["daily_page_loads"]
        if v is not None and (not _is_int(v) or not 1 <= v <= base.daily_page_loads):
            raise SiteError(422, "invalid_input", f"pacing.daily_page_loads must be an integer from 1 to "
                                                  f"{base.daily_page_loads} for {site_id} (its built-in limit is "
                                                  f"{base.daily_page_loads} page loads a day), or null")
        out["pace_daily_page_loads"] = v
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




def india_time(at: datetime) -> str:
    """HH:MM of an instant in Asia/Kolkata (how a cool-down's end is worded)."""
    return _utc(at).astimezone(KOLKATA).strftime("%H:%M")


def paused_text(site_id: str, until: datetime) -> str:
    """The words the server appends to a safety stop's message (P3.5)."""
    return f"this person's {site_id} reads are paused until {india_time(until)} India time"


def _row_values(user_id: str, site_id: str) -> dict:
    return {"user_id": user_id, "site_id": site_id, "last_job_at": None, "day": "", "day_count": 0,
            "day_page_loads": 0, "error_streak": 0}


def _insert_missing(s, user_id: str, site_id: str) -> None:
    """INSERT … ON CONFLICT DO NOTHING of the (person, site) row in the session `s`: one write statement, no read
    before it (a concurrent insert of the same row is neither an error nor, on SQLite, a stale snapshot)."""
    dialect = s.get_bind().dialect.name
    if dialect in ("sqlite", "postgresql"):
        if dialect == "sqlite":
            from sqlalchemy.dialects.sqlite import insert
        else:
            from sqlalchemy.dialects.postgresql import insert
        s.execute(insert(RunnerPacing).values(**_row_values(user_id, site_id)).on_conflict_do_nothing())
    elif s.get(RunnerPacing, (user_id, site_id)) is None:
        s.add(RunnerPacing(**_row_values(user_id, site_id)))
        s.flush()


def _ensure_row(user_id: str, site_id: str) -> None:
    """Insert the (person, site) row when it is missing, in its own short session."""
    try:
        with session_scope() as s:
            _insert_missing(s, user_id, site_id)
    except IntegrityError:          # inserted meanwhile by a concurrent submit
        pass


def _where(user_id: str, site_id: str) -> tuple:
    return RunnerPacing.user_id == user_id, RunnerPacing.site_id == site_id


def _count(n) -> int:
    return n if _is_int(n) and n >= 0 else 1


# ------------------------------------------------------------------ reserve (at submit)

def reserve(user_id: str, site_id: str, limits: Limits, at: datetime | None = None, page_loads: int = 1) -> dict:
    """Count one local job of this person on this site and reserve its page loads, or refuse it →
    {"page_loads": n, "day": "YYYY-MM-DD"} (the day the loads were counted on: the job's budget). Refused:
    SiteError(429, "runner_rate_limited", message, retry_after_s=n, limit="cooldown" | "page_loads" | "daily" |
    "interval", cooldown_kind=… for a cool-down); nothing is counted when it is refused."""
    at = _utc(at or now())
    today = day_of(at)
    n = _count(page_loads)
    loads_cap = limits.daily_page_loads
    # 1. the row
    _ensure_row(user_id, site_id)
    # 2. one conditional UPDATE: one row changed = allowed
    P = RunnerPacing
    new_day_ok = (P.day < today) if n <= loads_cap else false()
    conds = [*_where(user_id, site_id),
             (P.day < today) | (P.day_count < limits.daily_cap),
             P.cooldown_until.is_(None) | (P.cooldown_until <= at),
             new_day_ok | ((P.day >= today) & (P.day_page_loads + n <= loads_cap))]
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
                                day_count=case((P.day >= today, P.day_count + 1), else_=1),
                                day_page_loads=case((P.day >= today, P.day_page_loads + n), else_=n))
                        .execution_options(synchronize_session=False)).rowcount
        row = s.scalar(select(P).where(*_where(user_id, site_id)))
        if won:
            # read back inside the same transaction (the write lock is held): the day the loads were counted on
            return {"page_loads": n, "day": row.day if row is not None and row.day else today}
        last = _utc(row.last_job_at) if row is not None and row.last_job_at is not None else None
        same_day = row is not None and row.day >= today
        counted_day = row.day if row is not None and row.day > today else today
        until = _utc(row.cooldown_until) if row is not None and row.cooldown_until is not None else None
        kind = row.cooldown_kind if row is not None else None
        used = row.day_page_loads if same_day else 0
        daily = same_day and row.day_count >= limits.daily_cap
    # 3. refused, in the order of P3.6: cooldown, page_loads, daily, interval
    extra: dict = {}
    if until is not None and until > at:
        limit, wait = "cooldown", max(1, math.ceil((until - at).total_seconds()))
        kind = kind or "rate_limited"
        message = (f"{paused_text(site_id, until)} after {KIND_WORDS.get(kind, kind)}: try again in {wait} s")
        extra = {"cooldown_kind": kind, "cooldown_until": until.isoformat()}
    elif used + n > loads_cap:
        limit, wait = "page_loads", _seconds_to_end_of(counted_day, at)
        message = (f"{site_id} allows {loads_cap} page loads per person a day: {used} are used and this call needs "
                   f"{n}")
    elif daily:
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
    raise SiteError(429, "runner_rate_limited", message, retry_after_s=wait, limit=limit, **extra)


# ------------------------------------------------------------------ the daily write cap (P5.8)

WRITE_DAILY_CAP = {"linkedin-com": 10}
WRITE_DAILY_DEFAULT = 100


def write_cap(site_id: str) -> int:
    return WRITE_DAILY_CAP.get(site_id, WRITE_DAILY_DEFAULT)


def _day_bounds(at: datetime) -> tuple[datetime, datetime]:
    """The UTC instants that start and end the Asia/Kolkata calendar day of `at`."""
    local = _utc(at).astimezone(KOLKATA)
    start = datetime.combine(local.date(), datetime.min.time(), tzinfo=KOLKATA)
    return start.astimezone(timezone.utc), (start + timedelta(days=1)).astimezone(timezone.utc)


def _is_dry_run(inp) -> bool:
    local = inp.get("local") if isinstance(inp, dict) else None
    write = local.get("write") if isinstance(local, dict) else None
    return isinstance(write, dict) and write.get("dry_run") is True


def writes_today(s, user_id: str, site_id: str, at: datetime | None = None) -> int:
    """Today's (Asia/Kolkata) local site_write jobs of this person on this site, dry runs not counted."""
    start, end = _day_bounds(at or now())
    rows = s.scalars(select(Job.input).where(Job.kind == "site_write", Job.runner_user_id == user_id,
                                             Job.created_at >= start, Job.created_at < end))
    return sum(1 for inp in rows if isinstance(inp, dict) and inp.get("site_id") == site_id
               and not _is_dry_run(inp))


def check_write_cap(s, user_id: str, site_id: str, at: datetime | None = None) -> None:
    """Inside the transaction that inserts the write job (P5.8): the (person, site) pacing row is locked first, by a
    no-op UPDATE (a row lock on Postgres, the write lock on SQLite, so the count below is exact under concurrent
    submits), then today's writes are counted; at the cap → SiteError(429, "runner_rate_limited", limit="writes",
    retry_after_s=<seconds to midnight India time>). It must be the first statement of its session (SQLite)."""
    at = _utc(at or now())
    P = RunnerPacing
    s.execute(update(P).where(*_where(user_id, site_id)).values(error_streak=P.error_streak)
              .execution_options(synchronize_session=False))
    s.execute(select(P.user_id).where(*_where(user_id, site_id)).with_for_update())
    cap = write_cap(site_id)
    if writes_today(s, user_id, site_id, at) < cap:
        return
    wait = seconds_to_midnight(at)
    log.info("local_call_refused", code="runner_rate_limited", user_id=user_id, limit="writes", retry_after_s=wait)
    raise SiteError(429, "runner_rate_limited", f"{site_id} allows {cap} writes per person a day: try again after "
                                                "midnight India time", retry_after_s=wait, limit="writes")


# ------------------------------------------------------------------ settle, cool-downs, the error streak

def budget_of(value) -> dict | None:
    """A job's `local.budget` → {"page_loads": n, "day": "YYYY-MM-DD"}, or None when it has none (a job queued by a
    Phase 2 server) or it is malformed."""
    if not isinstance(value, dict):
        return None
    n, day = value.get("page_loads"), value.get("day")
    if not _is_int(n) or n < 0 or not isinstance(day, str) or len(day) != 10:
        return None
    return {"page_loads": n, "day": day}


def settle(s, user_id: str, site_id: str, budget: dict | None, used: int | None) -> None:
    """Settle a job's page-load reservation against what the runner reported (in the caller's session, the one of
    the job's final UPDATE): `used` < n refunds the difference, `used` > n charges the extra, both on the row of
    `budget.day` only; `used` None (no report) changes nothing. A job never claimed settles with used 0."""
    budget = budget_of(budget)
    if budget is None or not _is_int(used) or used < 0:
        return
    delta = used - budget["page_loads"]
    if delta == 0:
        return
    P = RunnerPacing
    value = P.day_page_loads + delta
    s.execute(update(P).where(*_where(user_id, site_id), P.day == budget["day"])
              .values(day_page_loads=case((value < 0, 0), else_=value))
              .execution_options(synchronize_session=False))


def _set_cooldown(s, user_id: str, site_id: str, kind: str, at: datetime, extra_where=(), **values) -> bool:
    """cooldown_until = max(stored, at + COOLDOWN_S[kind]), cooldown_kind the kind of the later one, plus `values`,
    in one conditional UPDATE → whether a row changed."""
    P = RunnerPacing
    until = at + timedelta(seconds=COOLDOWN_S[kind])
    later = P.cooldown_until.is_not(None) & (P.cooldown_until > until)
    return bool(s.execute(update(P).where(*_where(user_id, site_id), *extra_where)
                          .values(cooldown_until=case((later, P.cooldown_until), else_=until),
                                  cooldown_kind=case((later, P.cooldown_kind), else_=kind), **values)
                          .execution_options(synchronize_session=False)).rowcount)


def _cooldown_now(s, user_id: str, site_id: str) -> dict | None:
    row = s.execute(select(RunnerPacing.cooldown_kind, RunnerPacing.cooldown_until)
                    .where(*_where(user_id, site_id))).first()
    if row is None or row[1] is None:
        return None
    return {"kind": row[0], "until": _utc(row[1])}


def after_failure(s, user_id: str, site_id: str, code: str, at: datetime | None = None) -> dict | None:
    """A failed local job's code → the cool-down it set ({"kind", "until"}: what is in force now), or None.
    A safety stop (SAFETY_KIND) pauses the person's reads of the site and resets the error streak (a missing
    session sets no pause); a code of STREAK_CODES adds one to the streak, and the STREAK_LIMIT-th in a row sets a
    cool-down of kind error_streak and resets it. Any other code changes nothing."""
    at = _utc(at or now())
    if not isinstance(site_id, str) or not site_id or s.get(Site, site_id) is None:
        return None
    P = RunnerPacing
    kind = SAFETY_KIND.get(code)
    if kind is not None:
        _insert_missing(s, user_id, site_id)
        if kind not in COOLDOWN_S:              # session_missing: no pause, but a safety stop resets the streak
            s.execute(update(P).where(*_where(user_id, site_id)).values(error_streak=0)
                      .execution_options(synchronize_session=False))
            return None
        _set_cooldown(s, user_id, site_id, kind, at, error_streak=0)
        set_to = _cooldown_now(s, user_id, site_id)
        log.info("local_cooldown_set", user_id=user_id, kind=set_to["kind"] if set_to else kind,
                 until=set_to["until"].isoformat() if set_to else None)
        return set_to
    if code not in STREAK_CODES:
        return None
    _insert_missing(s, user_id, site_id)
    for _ in range(3):                          # two conditional UPDATEs; the second re-checks what the first saw
        if s.execute(update(P).where(*_where(user_id, site_id), P.error_streak + 1 < STREAK_LIMIT)
                     .values(error_streak=P.error_streak + 1)
                     .execution_options(synchronize_session=False)).rowcount:
            return None
        if _set_cooldown(s, user_id, site_id, "error_streak", at, (P.error_streak + 1 >= STREAK_LIMIT,),
                         error_streak=0):
            set_to = _cooldown_now(s, user_id, site_id)
            log.info("local_cooldown_set", user_id=user_id, kind="error_streak",
                     until=set_to["until"].isoformat() if set_to else None)
            return set_to
    return None


def after_success(s, user_id: str, site_id: str) -> None:
    """A succeeded local job: the error streak starts again."""
    P = RunnerPacing
    if isinstance(site_id, str) and site_id:
        s.execute(update(P).where(*_where(user_id, site_id), P.error_streak != 0).values(error_streak=0)
                  .execution_options(synchronize_session=False))


def clear_cooldown(s, user_id: str, site_id: str, kinds: tuple[str, ...]) -> None:
    """End a cool-down of one of these kinds now (agent login reporting ok ends a logout pause)."""
    P = RunnerPacing
    if isinstance(site_id, str) and site_id and kinds:
        s.execute(update(P).where(*_where(user_id, site_id), P.cooldown_kind.in_(list(kinds)))
                  .values(cooldown_until=None, cooldown_kind=None).execution_options(synchronize_session=False))


def state(s, user_id: str, at: datetime | None = None, sites=()) -> dict:
    """A person's pacing per site → {site_id: {"page_loads_today", "page_loads_cap", "cooldown": {"kind", "until"}
    | None}}: every site with a row, plus the site ids in `sites` (a runner's sign-ins) with nothing counted."""
    at = _utc(at or now())
    today = day_of(at)
    rows = {r.site_id: r for r in s.scalars(select(RunnerPacing).where(RunnerPacing.user_id == user_id))}
    out: dict = {}
    for site_id in sorted(set(rows) | {x for x in sites if isinstance(x, str)}):
        site = s.get(Site, site_id)
        if site is None:
            continue
        r = rows.get(site_id)
        until = _utc(r.cooldown_until) if r is not None and r.cooldown_until is not None else None
        cooldown = {"kind": r.cooldown_kind, "until": until.isoformat()} if until is not None and until > at else None
        out[site_id] = {"page_loads_today": (r.day_page_loads or 0) if r is not None and r.day >= today else 0,
                        "page_loads_cap": effective(site).daily_page_loads, "cooldown": cooldown}
    return out
