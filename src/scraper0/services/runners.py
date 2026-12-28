"""Local runners (spec/local-runner.md): the registry and pairing, and the runner protocol's job handling.

A runner is an agent on a person's machine. It pairs with a one-time code, then polls `claim` for the jobs queued
for that person in that tenant, runs them in its own Chrome profile and reports back. A local job is an ordinary
`jobs` row with `runner_user_id` set; it is never dispatched to a worker.

Every job state change here is one conditional UPDATE (`… WHERE status = …`), so a job reaches exactly one final
state whoever gets there first: the runner, the waiting /v2 request, or the tick. No function holds a DB session
while it waits. Tokens and pairing codes are stored as SHA-256 only and never logged.
"""
from __future__ import annotations

import base64
import binascii
import json
import math
import re
import secrets
import threading
import time
from collections.abc import Callable
from datetime import datetime, timedelta, timezone

import structlog
from sqlalchemy import exists, false, func, select, update
from sqlalchemy.orm import aliased

from scraper0.config import get_settings
from scraper0.core.crypto import sha256, token
from scraper0.core.redact import GENERIC
from scraper0.db.models import (ActionVersion, Job, JobEvent, Membership, Runner, Site, SiteAction, Tenant, User,
                                WriteRecord, now)
from scraper0.db.session import session_scope
from scraper0.jobs import runner as job_runner
from scraper0.services.sites import SiteError, _encodable

log = structlog.get_logger(__name__)

TOKEN_PREFIX = "s0r_"
PROTOCOL = 1
MIN_PROTOCOL = 1
RUNNER_UNAVAILABLE = {"runner_offline", "runner_busy", "runner_lost", "runner_needs_login"}   # → 503 in /v2
# Phase 3 (P3.5, P3.8): also 503 in /v2. Kept as its own set so RUNNER_UNAVAILABLE stays the Phase 2 set its tests
# pin; UNAVAILABLE_503 is what /v2 answers 503 for.
SAFETY_UNAVAILABLE = {"runner_session_missing", "site_rate_limited", "site_captcha", "site_checkpoint",
                      "runner_outdated"}
UNAVAILABLE_503 = RUNNER_UNAVAILABLE | SAFETY_UNAVAILABLE

CODE_ALPHABET = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"    # 32 characters: no I, O, 0, 1
CODE_LENGTH = 10
DEFAULT_NAME = "Local runner"
POLL_INTERVAL_S = 3
HEARTBEAT_INTERVAL_S = 10
SEEN_WRITE_INTERVAL_S = 10       # last_seen_at is written at most this often
MAX_CLAIM_WAIT_S = 25            # under the dashboard proxy's 30 s limit
CLAIM_RECHECK_S = 1.0            # a waiting claim re-checks about once a second
DEADLINE_MARGIN_S = 45           # RunnerJob.deadline_s = the job's own timeout_s + this (75 → 120)
MAX_RENDER_REQUESTS = 60
LOCAL_PLAN_TIMEOUT_S = 90        # a local plan job without its own run_timeout_s (A54): deadline_s 135
MIN_RUN_TIMEOUT_S, MAX_RUN_TIMEOUT_S = 30, 900    # a plan's run_timeout_s (P3.4, P3.7)
PLAN_LEVEL = 3                   # the highest plan level this server knows (P3.4, P5.3)
USAGE_KEYS = ("page_loads", "scrolls", "expands", "menus")
MAX_PLAN_CALLS = 20
PLAN_RESULT_KEYS = {"output", "session", "final_url", "calls", "stats"}
PLAN_CALL_KEYS = ("method", "url", "status", "content_type", "response")    # kept per calls[] entry; the rest is dropped
PLAN_STATS_KEYS = ("outcomes", "alternatives", "targets", "retries", "failed_step", "ms", "ai_calls")   # kept in stats
MAX_STATS_ENTRIES = 100          # a stats object or list keeps its first this-many scalar entries
MAX_STATS_TEXT = 200             # characters kept of any text in stats (keys and values)
SESSION_STATES = ("ok", "logged_out")
MAX_ERROR_MESSAGE = 500
MAX_ERROR_CODE = 64
MAX_EVIDENCE_BYTES = 256 * 1024
MAX_EMAIL_CHARS = 320
# failure evidence of local writes and dry runs (P5.9)
MAX_CAPTURE_BYTES = 1024 * 1024      # a capture over this, JSON-encoded, is dropped (the failure still lands)
MAX_SCREENSHOT_BYTES = 400 * 1024
MAX_DOM_BYTES = 64 * 1024
MAX_PAGE_TEXT = 2000
MAX_CAPTURE_URL = 2048
MAX_CAPTURE_TITLE = 200
JPEG_MAGIC = b"\xff\xd8\xff"
EVIDENCE_EVENT = "evidence"
MAX_PREVIEW_TEXT = 500

MESSAGES = {
    "runner_offline": "the local runner is offline: open the scraper0 runner app, or start `scraper0 agent run`",
    "runner_busy": "the local runner is busy with another job: try again when it has finished",
    "runner_lost": "the local runner stopped reporting while it ran the job",
    "runner_outdated": "this runner's scraper0 is too old for {action}: the runner app updates by itself (leave it "
                       "open), a checkout needs an update and a restart of `scraper0 agent run`",
}
# an unclaimed job of a runner that looks online but runs nothing (A50): it was most likely just stopped
NOT_PICKED_UP = ("the local runner did not pick up the job: it may have just been stopped. Start it with "
                 "`scraper0 agent run`")


def _aware(dt: datetime) -> datetime:
    # SQLite returns naive datetimes; everything we store is UTC
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def _iso(dt: datetime | None) -> str | None:
    return _aware(dt).isoformat() if dt else None


def settings_public() -> dict:
    """`Settings` of the protocol: what the agent needs to pace itself."""
    return {"poll_interval_s": POLL_INTERVAL_S, "heartbeat_interval_s": HEARTBEAT_INTERVAL_S,
            "online_window_s": get_settings().runner_online_window_s, "protocol": PROTOCOL}


# ------------------------------------------------------------------ text a caller sent

def storable(value) -> bool:
    """Whether a string can be stored and sent. A lone surrogate (JSON carries one as "\\ud800") cannot: it
    raises UnicodeEncodeError at the database bind, which would be a 500."""
    return isinstance(value, str) and _encodable(value)


def check_text(**fields) -> None:
    """SiteError(422, "invalid_input") for the first named value that is a string and is not valid text. Other
    types pass: each caller checks its own types."""
    for field, value in fields.items():
        if isinstance(value, str) and not _encodable(value):
            raise SiteError(422, "invalid_input", f"{field} must be valid text (it has a character that cannot be "
                                                  f"stored)")


def scrub(value):
    """The value with every lone surrogate in its strings (and its dict keys) replaced by U+FFFD, through dicts
    and lists. For what must be stored whatever it holds: a failure report, a page's HTML."""
    if isinstance(value, str):
        if value.isascii() or _encodable(value):
            return value
        return "".join("\ufffd" if 0xD800 <= ord(c) <= 0xDFFF else c for c in value)
    if isinstance(value, dict):
        return {scrub(k): scrub(v) for k, v in value.items()}
    if isinstance(value, list):
        return [scrub(v) for v in value]
    return value


# ------------------------------------------------------------------ pairing

def normalise_code(code: str | None) -> str:
    """Upper-cased, with the dash (and any space) removed: what the hash is taken of."""
    return re.sub(r"[\s-]", "", code if isinstance(code, str) else "").upper()


def _new_code() -> tuple[str, str]:
    """→ (hash, the code as shown "XXXXX-XXXXX"). One byte picks one of 32 characters, so there is no bias."""
    raw = "".join(CODE_ALPHABET[b & 31] for b in secrets.token_bytes(CODE_LENGTH))
    return sha256(raw), f"{raw[:5]}-{raw[5:]}"


def _clean_name(name: str | None) -> str | None:
    name = name.strip()[:100] if isinstance(name, str) else ""
    return name or None


def create_pairing(s, tenant_id: str, user_id: str, name: str | None = None) -> tuple[Runner, str, datetime]:
    """A pairing code for this person's own runner in this tenant → (runner, code "XXXXX-XXXXX", expires_at).
    A pending or expired runner of theirs is reused with a new code. SiteError(409, "runner_exists") when they
    already have a paired one; SiteError(422, "invalid_input") for a name that is not valid text."""
    check_text(name=name)
    # serialise concurrent creates for one person (Postgres; SQLite has a single writer anyway)
    s.execute(select(User.id).where(User.id == user_id).with_for_update())
    live = s.scalars(select(Runner).where(Runner.tenant_id == tenant_id, Runner.user_id == user_id,
                                          Runner.revoked_at.is_(None)).order_by(Runner.created_at)).all()
    if any(r.token_hash for r in live):
        raise SiteError(409, "runner_exists", "you already have a paired local runner in this workspace: "
                                              "revoke it first")
    code_hash, shown = _new_code()
    expires = now() + timedelta(seconds=get_settings().runner_pairing_ttl_s)
    name = _clean_name(name)
    if live:
        r = live[0]
        r.pairing_code_hash, r.pairing_expires_at = code_hash, expires
        if name:
            r.name = name
    else:
        r = Runner(tenant_id=tenant_id, user_id=user_id, name=name or DEFAULT_NAME, pairing_code_hash=code_hash,
                   pairing_expires_at=expires, sessions={})
        s.add(r)
    s.flush()
    return r, shown, expires


def _is_member(s, user: User | None, tenant_id: str) -> bool:
    """The person may still act in the tenant: a member, or a platform admin (who can act in any tenant)."""
    if user is None:
        return False
    return user.is_platform_admin or s.get(Membership, (user.id, tenant_id)) is not None


def pair(code: str, name: str | None, platform: str, agent_version: str) -> dict:
    """Trade a pairing code for the runner token → the /pair "data". The code is single use; an unknown, used,
    expired or revoked code gets one answer: SiteError(404, "pairing_code_invalid")."""
    invalid = SiteError(404, "pairing_code_invalid", "this pairing code is not valid: it may have been used or "
                                                     "have expired. Create a new one in Local runners.")
    check_text(code=code, name=name, platform=platform, agent_version=agent_version)
    norm = normalise_code(code)
    if len(norm) != CODE_LENGTH:
        raise invalid
    code_hash = sha256(norm)
    raw = TOKEN_PREFIX + token(30)
    at = now()
    with session_scope() as s:
        r = s.scalar(select(Runner).where(Runner.pairing_code_hash == code_hash))
        if (r is None or r.revoked_at is not None or r.token_hash is not None or r.pairing_expires_at is None
                or _aware(r.pairing_expires_at) <= at):
            raise invalid
        tenant, user = s.get(Tenant, r.tenant_id), s.get(User, r.user_id)
        if tenant is None or not _is_member(s, user, r.tenant_id):
            raise invalid
        values = {"pairing_code_hash": None, "pairing_expires_at": None, "token_hash": sha256(raw),
                  "token_prefix": raw[:10], "paired_at": at, "last_seen_at": None,
                  "platform": str(platform or "")[:64], "agent_version": str(agent_version or "")[:32]}
        if _clean_name(name):
            values["name"] = _clean_name(name)
        # single use: of two requests with the same code, only one finds the hash still there
        won = s.execute(update(Runner).where(Runner.id == r.id, Runner.pairing_code_hash == code_hash,
                                             Runner.token_hash.is_(None), Runner.revoked_at.is_(None))
                        .values(**values)).rowcount
        if not won:
            raise invalid
        data = {"runner_id": r.id, "token": raw, "name": values.get("name", r.name),
                "tenant": {"id": tenant.id, "slug": tenant.slug, "name": tenant.name},
                "account": {"email": user.email, "name": user.name}, "settings": settings_public()}
        ids = {"runner_id": r.id, "tenant_id": tenant.id, "user_id": user.id}
    log.info("runner_paired", **ids)
    return data


# ------------------------------------------------------------------ token auth, status, public view

def runner_for_token(s, raw: str | None) -> Runner:
    """The runner a bearer token belongs to. SiteError 401 invalid_runner_token (unknown) | 401 runner_revoked
    (revoked, or its person is no longer a member of the tenant) | 403 tenant_suspended."""
    if not raw or not isinstance(raw, str) or not raw.startswith(TOKEN_PREFIX):
        raise SiteError(401, "invalid_runner_token", "invalid runner token: pair this machine again")
    r = s.scalar(select(Runner).where(Runner.token_hash == sha256(raw)))
    if r is None:
        raise SiteError(401, "invalid_runner_token", "invalid runner token: pair this machine again")
    tenant = s.get(Tenant, r.tenant_id)
    if r.revoked_at is not None or tenant is None or not _is_member(s, s.get(User, r.user_id), r.tenant_id):
        raise SiteError(401, "runner_revoked", "this runner was revoked: pair this machine again")
    if tenant.status != "active":
        raise SiteError(403, "tenant_suspended", "this tenant is suspended")
    return r


def _seen_interval_s() -> float:
    # at most once per 10 s, and always well inside the online window (tests and demos shorten the window)
    return min(float(SEEN_WRITE_INTERVAL_S), get_settings().runner_online_window_s / 3)


def mark_seen(s, r: Runner, at: datetime | None = None) -> None:
    """Record that the runner called (throttled write). Every authenticated runner call but GET /v1/runner/me."""
    at = at or now()
    if r.last_seen_at is None or (at - _aware(r.last_seen_at)).total_seconds() >= _seen_interval_s():
        r.last_seen_at = at


def status_of(r: Runner, at: datetime | None = None) -> str:
    """pending | expired | online | offline | revoked."""
    at = at or now()
    if r.revoked_at is not None:
        return "revoked"
    if not r.token_hash:
        live = r.pairing_expires_at is not None and _aware(r.pairing_expires_at) > at
        return "pending" if live else "expired"
    window = timedelta(seconds=get_settings().runner_online_window_s)
    if r.last_seen_at is not None and at - _aware(r.last_seen_at) <= window:
        return "online"
    return "offline"


def is_busy(s, runner_id: str) -> bool:
    return s.scalar(select(Job.id).where(Job.runner_id == runner_id, Job.status == "running").limit(1)) is not None


def runner_public(s, r: Runner, viewer_user_id: str | None) -> dict:
    u = s.get(User, r.user_id)
    return {"id": r.id, "name": r.name,
            "account": {"user_id": r.user_id, "email": u.email if u else "", "name": u.name if u else ""},
            "mine": bool(viewer_user_id) and r.user_id == viewer_user_id,
            "status": status_of(r), "busy": is_busy(s, r.id),
            "platform": r.platform or "", "agent_version": r.agent_version or "", "token_prefix": r.token_prefix,
            "created_at": _iso(r.created_at), "paired_at": _iso(r.paired_at), "last_seen_at": _iso(r.last_seen_at),
            "sessions": r.sessions or {},
            "pacing": _pacing().state(s, r.user_id, sites=tuple((r.sessions or {}).keys()))}


def _pacing():
    from scraper0.services import pacing      # pacing imports services.sites: never at module top here
    return pacing


def identity(s, r: Runner) -> dict:
    """The tenant and account a runner acts as (GET /v1/runner/me)."""
    t, u = s.get(Tenant, r.tenant_id), s.get(User, r.user_id)
    return {"runner_id": r.id, "name": r.name, "status": status_of(r),
            "tenant": {"id": t.id, "slug": t.slug, "name": t.name},
            "account": {"email": u.email, "name": u.name},
            "sessions": r.sessions or {},
            "pacing": _pacing().state(s, r.user_id, sites=tuple((r.sessions or {}).keys())),
            "settings": settings_public(), "server_time": now().isoformat()}


def revoke(s, r: Runner, reason: str | None = None) -> None:
    """Revoke a runner: its next call answers 401 runner_revoked, and a job it was running fails as runner_lost."""
    if r.revoked_at is not None:
        return
    r.revoked_at = now()
    r.pairing_code_hash = r.pairing_expires_at = None     # a pending code can no longer be used
    s.flush()
    running = s.scalars(select(Job.id).where(Job.runner_id == r.id, Job.status == "running")).all()
    for job_id in running:
        _finish(s, job_id, "running", "failed", "runner_lost", "the local runner was revoked while it ran the job")
    extra = {"reason": reason} if reason else {}
    log.info("runner_revoked", runner_id=r.id, tenant_id=r.tenant_id, jobs_failed=len(running), **extra)


def revoke_member_runners(s, tenant_id: str, user_id: str) -> int:
    """Revoke every unrevoked runner of this person in this tenant (A49: their membership was just removed) → how
    many. A running job of theirs fails as runner_lost. Re-adding the person does not restore a runner."""
    rows = s.scalars(select(Runner).where(Runner.tenant_id == tenant_id, Runner.user_id == user_id,
                                          Runner.revoked_at.is_(None))).all()
    for r in rows:
        revoke(s, r, reason="member_removed")
    return len(rows)


# ------------------------------------------------------------------ sign-in state (P2.4)

def set_session(s, r: Runner, site_id: str, state: str) -> dict:
    """Record the sign-in state of the runner's profile on a site → the runner's sessions. Under a row lock on the
    runner; the JSON is reassigned as a new dict (so the change is seen). SiteError(422) for another state."""
    if state not in SESSION_STATES:
        raise SiteError(422, "invalid_input", "state must be \"ok\" or \"logged_out\"")
    s.refresh(r, attribute_names=["sessions"], with_for_update=True)
    sessions = dict(r.sessions or {})
    sessions[site_id] = {"state": state, "checked_at": now().isoformat()}
    r.sessions = sessions
    s.flush()
    if state == "ok":                 # a working sign-in ends a logout or missing-session pause early (P3.6)
        _pacing().clear_cooldown(s, r.user_id, site_id, ("logout", "session_missing"))
    return sessions


def _set_job_session(s, runner_id: str, site_id, state: str) -> None:
    """A job outcome's sign-in state, for the job's own site (the server's site_id, never a name the runner sent)."""
    r = s.get(Runner, runner_id)
    if r is not None and isinstance(site_id, str) and site_id:
        set_session(s, r, site_id, state)


def _sign_in_candidates(s, site: Site):
    """(source, action, plan) in order: the locked versions of the site's local plan actions (by action name), then
    the site's shipped plans (sites.PLAN_ACTIONS)."""
    from scraper0 import site_plans
    from scraper0.core import action_plans
    from scraper0.services import sites
    actions = s.scalars(select(SiteAction).where(
        SiteAction.site_id == site.site_id, SiteAction.implementation == "plan", SiteAction.run_on == "local",
        SiteAction.locked_version.is_not(None)).order_by(SiteAction.name)).all()
    for a in actions:
        v = s.scalar(select(ActionVersion).where(ActionVersion.action_id == a.id,
                                                 ActionVersion.version == a.locked_version))
        plan = (v.implementation_snapshot or {}).get("plan") if v is not None else None
        if isinstance(plan, dict):
            yield "locked", a.name, plan
    for entry in sites.PLAN_ACTIONS:      # (base_url, action, entity, file, run_on)
        base, name, file = entry[0], entry[1], entry[3]
        try:
            if sites.parse_base_url(base)[0] != site.site_id:
                continue
            plan = action_plans.validate(site_plans.load(site.site_id, file))
        except Exception:                  # noqa: BLE001 - a broken shipped entry is skipped, never a 500
            continue
        yield "shipped", name, plan


def sign_in_for_site(site_id: str) -> dict:
    """SignIn of a site, for `agent login`: from the first plan (see _sign_in_candidates) that has a session step
    with a `sign_in` descriptor whose two URLs are pages of the site. SiteError 404 site_not_onboarded |
    404 sign_in_unknown."""
    from scraper0.core import action_plans
    from scraper0.core.urls import same_site_url
    with session_scope() as s:
        site = s.get(Site, site_id) if isinstance(site_id, str) and _encodable(site_id) else None
        if site is None:
            raise SiteError(404, "site_not_onboarded", f"no site {site_id!r} is onboarded")
        base_url = site.base_url
        for source, name, plan in _sign_in_candidates(s, site):
            try:
                d = action_plans.sign_in_descriptor(plan, base_url)
                if not d:
                    continue
                sign_in_url = same_site_url(d["sign_in_url"], base_url)
                check_url = same_site_url(d["check_url"], base_url)
            except Exception:              # noqa: BLE001 - an invalid plan or an off-site descriptor is skipped
                log.info("sign_in_descriptor_skipped", site_id=site_id, action=name, source=source)
                continue
            return {"site_id": site.site_id, "base_url": base_url, "sign_in_url": sign_in_url,
                    "check_url": check_url, "logged_in": d.get("logged_in"), "source": source, "action": name}
    raise SiteError(404, "sign_in_unknown", f"scraper0 knows no sign-in page for {site_id}")


# ------------------------------------------------------------------ the caller's side: resolve, submit, wait

def _paired_runner(s, tenant_id: str, user_id: str) -> Runner | None:
    return s.scalar(select(Runner).where(Runner.tenant_id == tenant_id, Runner.user_id == user_id,
                                         Runner.token_hash.is_not(None), Runner.revoked_at.is_(None))
                    .order_by(Runner.paired_at.desc()).limit(1))


def resolve_account(tenant_id: str, email: str) -> dict:
    """`run_as` → {"runner_id", "user_id", "email"} for a paired, unrevoked, ONLINE runner of that member.
    SiteError(404, "runner_not_found") | SiteError(503, "runner_offline"); nothing is queued in either case."""
    email = (email or "").strip().lower() if isinstance(email, str) else ""
    if len(email) > MAX_EMAIL_CHARS or not _encodable(email):       # no such person: never reaches the database
        email = ""
    code = None
    with session_scope() as s:
        u = s.scalar(select(User).where(User.email == email)) if email else None
        r = _paired_runner(s, tenant_id, u.id) if u is not None and _is_member(s, u, tenant_id) else None
        if r is None:
            code = "runner_not_found"
        elif status_of(r) != "online":
            code = "runner_offline"
        else:
            return {"runner_id": r.id, "user_id": u.id, "email": u.email}
        runner_id = r.id if r is not None else None
    log.info("local_call_refused", code=code, tenant_id=tenant_id, runner_id=runner_id)
    if code == "runner_not_found":
        raise SiteError(404, "runner_not_found", "that person has no paired local runner in this workspace: "
                                                 "pair one in Local runners (`scraper0 agent pair <code>`)")
    raise SiteError(503, "runner_offline", MESSAGES["runner_offline"])


def submit_local(tenant_id: str, user_id: str, kind: str, input: dict, idem_hash: str | None = None) -> str:
    """Queue a job for that person's runner → job id. It is never dispatched: the runner claims it, within
    runner_claim_timeout_s. `idem_hash` is the call's Idempotency-Key (IntegrityError when a job has it already)."""
    if kind not in job_runner.KINDS:
        raise job_runner.JobInputError(f"kind must be one of {sorted(job_runner.KINDS)}")
    with session_scope() as s:
        j = add_local_job(s, tenant_id, user_id, kind, input)
        j.idem_hash = idem_hash
        return j.id


def add_local_job(s, tenant_id: str, user_id: str, kind: str, input: dict) -> Job:
    """submit_local inside the caller's session (a local write commits its job with its write record, P5.5)."""
    if kind not in job_runner.KINDS:
        raise job_runner.JobInputError(f"kind must be one of {sorted(job_runner.KINDS)}")
    j = job_runner.add_job(s, tenant_id, kind, dict(input or {}))
    j.runner_user_id = user_id
    j.claim_deadline_at = now() + timedelta(seconds=get_settings().runner_claim_timeout_s)
    s.flush()
    return j


def wait_local(job_id: str, timeout_s: float) -> str | None:
    """Poll until the job ends or the timeout passes → its final status, or None when still running. Every poll
    also enforces the job's deadlines: unclaimed past claim_deadline_at → runner_offline | runner_busy; running
    with no heartbeat for runner_lost_s → runner_lost. No DB session is held between polls."""
    deadline = time.monotonic() + timeout_s
    delay = 0.05
    while True:
        with session_scope() as s:
            _expire(s, job_id)
        with session_scope() as s:
            st = s.scalar(select(Job.status).where(Job.id == job_id))
        if st is None or st in job_runner.TERMINAL:
            return st or "failed"
        left = deadline - time.monotonic()
        if left <= 0:
            return None
        time.sleep(min(delay, left))
        delay = min(delay * 1.5, 1.0)


# ------------------------------------------------------------------ deadlines

def _finish(s, job_id: str, from_status: str, status: str, error_code: str | None, error: str | None,
            result: dict | None = None, *extra_where, committed: bool | None = None) -> bool:
    """One conditional UPDATE to a final state, plus the `done` event when it won → whether it did. A local write's
    result gains its `write` block (in place, when a result dict is given), and its write record or (a dry run) its
    version's preview is finalised in the same session, only when this UPDATE won (P5.6, P5.7)."""
    progress = dict(s.scalar(select(Job.progress).where(Job.id == job_id)) or {})
    progress["message"] = {"succeeded": "done", "failed": "failed", "cancelled": "cancelled"}[status]
    values = {"status": status, "error": error, "error_code": error_code, "finished_at": now(), "progress": progress}
    j = s.get(Job, job_id)
    write_job = _is_local_write(j)
    if write_job:
        result = result if result is not None else {}
        rec = _write_record(s, j)
        if rec is not None:
            started = bool(rec.submit_started)
            rs = record_status(status, committed, started)
            result["write"] = {"status": rs, "submit_started": started,
                               "committed": committed if isinstance(committed, bool) else
                               (started if status == "succeeded" else rs == "outcome_unknown"),
                               "verified": status == "succeeded"}
    if result is not None:
        values["result"] = result
    won = s.execute(update(Job).where(Job.id == job_id, Job.status == from_status, *extra_where)
                    .values(**values).execution_options(synchronize_session=False)).rowcount
    if won:
        s.add(JobEvent(job_id=job_id, type="done", data={"status": status, "error": error, "error_code": error_code}))
        if write_job:
            _finalize_write(s, j, status, error_code, error, result or {}, committed)
    return bool(won)


def _expire(s, job_id: str | None = None) -> dict:
    """Fail local jobs past a deadline (one job, or all of them) → {"unclaimed_failed": n, "lost_failed": n}."""
    st, at = get_settings(), now()
    only = (Job.id == job_id,) if job_id else ()
    unclaimed = lost = 0
    rows = s.execute(select(Job.id, Job.tenant_id, Job.runner_user_id).where(
        *only, Job.runner_user_id.is_not(None), Job.status == "queued", Job.claim_deadline_at <= at)).all()
    for jid, tenant_id, user_id in rows:
        r = _paired_runner(s, tenant_id, user_id)
        online = r is not None and status_of(r, at) == "online"
        # busy only when it really runs another job (A50); online and idle: it was most likely just stopped
        code = "runner_busy" if online and is_busy(s, r.id) else "runner_offline"
        text = MESSAGES[code] if code == "runner_busy" or not online else NOT_PICKED_UP
        if _finish(s, jid, "queued", "failed", code, text):
            unclaimed += 1
            _refund(s, jid)                   # never claimed: nothing was opened (P3.6)
            log.info("runner_job_done", job_id=jid, runner_id=r.id if r else None, status="failed", error_code=code,
                     duration_ms=None, result_bytes=0)
    cutoff = at - timedelta(seconds=st.runner_lost_s)
    rows = s.execute(select(Job.id, Job.runner_id).where(
        *only, Job.runner_user_id.is_not(None), Job.status == "running", Job.heartbeat_at < cutoff)).all()
    for jid, runner_id in rows:
        if _finish(s, jid, "running", "failed", "runner_lost", MESSAGES["runner_lost"], None,
                   Job.heartbeat_at < cutoff):
            lost += 1
            log.info("runner_job_done", job_id=jid, runner_id=runner_id, status="failed", error_code="runner_lost",
                     duration_ms=None, result_bytes=0)
    return {"unclaimed_failed": unclaimed, "lost_failed": lost}


def sweep() -> dict:
    """Enforce the deadlines of every local job (the tick: for jobs whose caller went away)."""
    with session_scope() as s:
        return _expire(s)


# ------------------------------------------------------------------ the runner's side: claim, progress, complete, fail

def _version_plan(s, site_id, action, version) -> dict | None:
    """The plan of a stored action version, or None when the action or the version is gone."""
    if not isinstance(site_id, str) or not isinstance(action, str) or isinstance(version, bool) \
            or not isinstance(version, int):
        return None
    a = s.scalar(select(SiteAction).where(SiteAction.site_id == site_id, SiteAction.name == action))
    v = s.scalar(select(ActionVersion).where(ActionVersion.action_id == a.id, ActionVersion.version == version)) \
        if a is not None else None
    plan = (v.implementation_snapshot or {}).get("plan") if v is not None else None
    return plan if isinstance(plan, dict) else None


def _runner_job(s, j: Job) -> dict:
    """RunnerJob: what the agent gets. type/options = job.input.local; input = job.input.data. A plan job also
    gets the version's plan (loaded here, never copied into the job; null when the version is gone) and
    site.base_url. No credentials."""
    inp = j.input or {}
    local = inp.get("local") if isinstance(inp.get("local"), dict) else {}
    options = local.get("options") if isinstance(local.get("options"), dict) else {}
    timeout_s = options.get("timeout_s")
    default = LOCAL_PLAN_TIMEOUT_S if local.get("type") == "plan" else 75
    timeout_s = timeout_s if isinstance(timeout_s, (int, float)) and not isinstance(timeout_s, bool) else default
    job = {"id": j.id, "kind": j.kind, "type": local.get("type"), "site_id": inp.get("site_id"),
           "action": inp.get("action"), "version": inp.get("version"),
           "input": inp.get("data") if isinstance(inp.get("data"), dict) else {},
           "options": options, "deadline_s": int(timeout_s) + DEADLINE_MARGIN_S}
    if local.get("type") == "plan":
        base_url = local.get("base_url")
        if not isinstance(base_url, str) or not base_url:
            site = s.get(Site, inp.get("site_id")) if isinstance(inp.get("site_id"), str) else None
            base_url = site.base_url if site is not None else ""
        job["plan"] = _version_plan(s, inp.get("site_id"), inp.get("action"), inp.get("version"))
        job["site"] = {"base_url": base_url}
        budget = _pacing().budget_of(local.get("budget"))
        if budget is not None:
            job["budget"] = {"page_loads": budget["page_loads"]}
        if j.kind == "site_write":                 # P5.10: a local write or a dry run
            job["write"] = {"dry_run": _is_dry_run(j)}
    return job


def _is_dry_run(j: Job) -> bool:
    write = _local_of(j).get("write")
    return isinstance(write, dict) and write.get("dry_run") is True


def _is_local_write(j: Job | None) -> bool:
    """A local plan job of kind site_write (a write or a dry run)."""
    return (j is not None and j.kind == "site_write" and j.runner_user_id is not None
            and _local_of(j).get("type") == "plan")


def _write_record(s, j: Job) -> WriteRecord | None:
    """The write record of a local write job (never of a dry run)."""
    if not _is_local_write(j) or _is_dry_run(j):
        return None
    rid = (j.input or {}).get("write_record_id")
    if isinstance(rid, bool) or not isinstance(rid, int):
        return None
    return s.get(WriteRecord, rid)


def record_status(status: str, committed: bool | None, submit_started: bool) -> str:
    """A local write job's end → its write record's status (P5.6): the runner's word is trusted for committed false
    (it clicks only after the server's confirmation); without a word, the handshake decides."""
    if status == "succeeded":
        return "succeeded"
    if committed is True:
        return "outcome_unknown"
    if committed is False:
        return "failed"
    return "outcome_unknown" if submit_started else "failed"


def _cut_strings(value, n: int):
    if isinstance(value, str):
        return value[:n]
    if isinstance(value, dict):
        return {k: _cut_strings(v, n) for k, v in value.items()}
    if isinstance(value, list):
        return [_cut_strings(v, n) for v in value]
    return value


def _finalize_write(s, j: Job, status: str, error_code: str | None, error: str | None, result: dict,
                    committed: bool | None) -> None:
    """After a local site_write job's final UPDATE won (same session): its write record takes the outcome of P5.6's
    table, or (a dry run) the version's preview takes the dry run (P5.7)."""
    if _is_dry_run(j):
        inp = j.input or {}
        a = s.scalar(select(SiteAction).where(SiteAction.site_id == inp.get("site_id"),
                                              SiteAction.name == inp.get("action")))
        # the row is locked (after the job's, the order every path takes) so two tenants' dry runs ending at once
        # never lose one another's entry
        v = s.scalar(select(ActionVersion).where(ActionVersion.action_id == a.id,
                                                 ActionVersion.version == inp.get("version")).with_for_update()) \
            if a is not None and isinstance(inp.get("version"), int) else None
        if v is None:
            return
        data = result.get("data") if status == "succeeded" and isinstance(result.get("data"), dict) else {}
        err = result.get("error") if isinstance(result.get("error"), dict) else None
        dry = {"ok": status == "succeeded", "job_id": j.id, "at": now().isoformat(), "by": inp.get("run_as"),
               "input": _cut_strings(inp.get("data") if isinstance(inp.get("data"), dict) else {}, MAX_PREVIEW_TEXT),
               "stopped_at": data.get("stopped_at"), "would_commit": data.get("would_commit"),
               "shown": data.get("shown") if isinstance(data.get("shown"), dict) else {},
               "discarded": data.get("discarded") if isinstance(data.get("discarded"), bool) else False,
               "error": None if status == "succeeded" else {
                   "code": (err or {}).get("code") or error_code, "message": (err or {}).get("message") or error,
                   "step": (err or {}).get("step")},
               "capture": result.get("capture")}
        # per tenant (the version is shared; the dry run is the tenant's own): sites.preview_for shows a caller only
        # its tenant's entry as `dry_run`. An old-format shared `dry_run` (tenant unknown) is dropped here.
        prev = {k: val for k, val in (v.preview if isinstance(v.preview, dict) else {}).items() if k != "dry_run"}
        by = dict(prev["dry_run_by_tenant"]) if isinstance(prev.get("dry_run_by_tenant"), dict) else {}
        by[j.tenant_id] = dry
        prev["dry_run_by_tenant"] = by
        v.preview = prev
        return
    rec = _write_record(s, j)
    if rec is None:
        return
    new = (result.get("write") or {}).get("status") or record_status(status, committed, bool(rec.submit_started))
    values: dict = {"status": new, "updated_at": now()}
    if new == "succeeded":
        values.update(output=result.get("data"), error=None)
    else:
        values["error"] = error or error_code or "the write failed"
    s.execute(update(WriteRecord).where(WriteRecord.id == rec.id, WriteRecord.job_id == j.id,
                                        WriteRecord.status == "running").values(**values)
              .execution_options(synchronize_session=False))


def _local_of(j: Job) -> dict:
    local = (j.input or {}).get("local")
    return local if isinstance(local, dict) else {}


def _refund(s, job_id: str) -> None:
    """A job that was never claimed gives back all of its reserved page loads."""
    j = s.get(Job, job_id)
    if j is not None and j.runner_user_id:
        _pacing().settle(s, j.runner_user_id, (j.input or {}).get("site_id"), _local_of(j).get("budget"), 0)


def plan_level_of(value) -> int:
    """A claim's `plan_level` → 1 (missing or not an integer ≥ 1: an agent from before Phase 3) or the value."""
    return value if isinstance(value, int) and not isinstance(value, bool) and value >= 1 else 1


def _job_level(j: Job) -> int:
    local = _local_of(j)
    if local.get("type") != "plan":
        return 1
    return plan_level_of(local.get("plan_level"))


MAX_OUTDATED_PER_CHECK = 20       # jobs too new for the runner failed in one check before it gives up for now


def _fail_outdated(s, j: Job, runner_id: str) -> bool:
    """A queued plan job whose plan level is above the claim's: failed at once as runner_outdated (never handed
    out, so an old agent never runs a plan while ignoring its pace and safety rules), its page loads refunded."""
    action = (j.input or {}).get("action")
    text = MESSAGES["runner_outdated"].format(action=action if isinstance(action, str) else "this action")
    failure = {"code": "runner_outdated", "message": text, "step": None, "evidence": None}
    result = {"error": failure, "runner": _runner_block(s, runner_id, 0)}
    if not _finish(s, j.id, "queued", "failed", "runner_outdated", text, result):
        return False
    _refund(s, j.id)
    log.info("runner_job_done", job_id=j.id, runner_id=runner_id, status="failed", error_code="runner_outdated",
             duration_ms=None, result_bytes=0, page_loads=0)
    return True


def _claim_once(runner_id: str, plan_level: int = 1) -> tuple[dict | None, bool, dict | None]:
    """One check, in its own short session → (the claimed RunnerJob or None, whether the runner may keep waiting,
    the claimed job's state before the claim, for _release). A queued job of a higher plan level than the claim's
    is failed (runner_outdated) and the next one is tried."""
    for _ in range(MAX_OUTDATED_PER_CHECK):
        payload, keep_waiting, outdated, prior = _claim_step(runner_id, plan_level)
        if not outdated:
            return payload, keep_waiting, prior
    return None, True, None


def _claim_step(runner_id: str, plan_level: int) -> tuple[dict | None, bool, bool, dict | None]:
    with session_scope() as s:
        # the row lock serialises two claims of one runner (Postgres); on SQLite the UPDATE below is atomic
        r = s.scalar(select(Runner).where(Runner.id == runner_id).with_for_update())
        if r is None or r.revoked_at is not None or not r.token_hash:
            return None, False, False, None
        at = now()
        mark_seen(s, r, at)
        other = aliased(Job)
        idle = ~exists().where(other.runner_id == runner_id, other.status == "running")
        job_id = s.scalar(select(Job.id).where(
            Job.tenant_id == r.tenant_id, Job.runner_user_id == r.user_id, Job.status == "queued",
            Job.claim_deadline_at > at, idle).order_by(Job.created_at, Job.id).limit(1))
        if job_id is None:
            return None, True, False, None
        candidate = s.get(Job, job_id)
        prior = {"input": candidate.input, "progress": candidate.progress}
        if _job_level(candidate) > plan_level:
            _fail_outdated(s, candidate, runner_id)
            return None, True, True, None
        won = s.execute(update(Job).where(
            Job.id == job_id, Job.tenant_id == r.tenant_id, Job.runner_user_id == r.user_id, Job.status == "queued",
            Job.claim_deadline_at > at, idle).values(
            status="running", runner_id=runner_id, started_at=at, heartbeat_at=at, attempts=Job.attempts + 1,
            progress={"message": "claimed by the local runner"}).execution_options(synchronize_session=False)).rowcount
        if not won:
            return None, True, False, None
        j = s.get(Job, job_id)
        s.refresh(j)
        local = _local_of(j)
        if local.get("type") != "plan" and "budget" in local:
            # a render's budget only serves the refund of a job never claimed: once claimed it stays charged its
            # one page load whatever it reports, and its stored input is the Phase 2 one
            j.input = {**(j.input or {}), "local": {k: v for k, v in local.items() if k != "budget"}}
        s.add(JobEvent(job_id=job_id, type="progress", data={"message": "claimed by the local runner"}))
        payload = _runner_job(s, j)
        queued_ms = int((at - _aware(j.created_at)).total_seconds() * 1000)
    log.info("runner_claimed", job_id=job_id, runner_id=runner_id, queued_ms=queued_ms)
    return payload, False, False, prior


# The newest claim of each runner (in this process; one small int per runner): a waiting claim gives way as soon as a newer claim of the same
# runner arrives, so a restarted agent is never beaten to its next job by the claim its old process left waiting.
_claim_gen: dict[str, int] = {}
_claim_gen_lock = threading.Lock()


def _new_claim(runner_id: str) -> int:
    with _claim_gen_lock:
        gen = _claim_gen.get(runner_id, 0) + 1
        _claim_gen[runner_id] = gen
        return gen


def _superseded(runner_id: str, gen: int) -> bool:
    with _claim_gen_lock:
        return _claim_gen.get(runner_id, gen) != gen


def _release(runner_id: str, job_id: str, prior: dict | None) -> bool:
    """Undo a claim the runner can no longer receive (its connection closed before the job reached it): the job is
    queued again, as it was before (input, progress, attempts), for the runner's next claim → whether it was."""
    prior = prior or {}
    with session_scope() as s:
        won = s.execute(update(Job).where(Job.id == job_id, Job.runner_id == runner_id, Job.status == "running")
                        .values(status="queued", runner_id=None, started_at=None, heartbeat_at=None,
                                attempts=Job.attempts - 1, input=prior.get("input"),
                                progress=prior.get("progress") or {"message": "queued"})
                        .execution_options(synchronize_session=False)).rowcount
        if won:
            s.add(JobEvent(job_id=job_id, type="progress",
                           data={"message": "back in the queue: the local runner went away before it got the job"}))
    if won:
        log.info("runner_claim_released", job_id=job_id, runner_id=runner_id)
    return bool(won)


def claim(runner_id: str, wait_s: float = 0, plan_level: int = 1, gone: Callable[[], bool] | None = None
          ) -> dict | None:
    """Claim the oldest queued job of this runner's person in its tenant that is still inside its claim window,
    by one atomic UPDATE, only if the runner has no running job → RunnerJob | None. Marks the runner seen.
    With nothing to claim it re-checks about once a second for up to wait_s (0–25); no session is held while
    it sleeps. `plan_level` is the agent's (P3.8; 1 when it sent none): a plan job above it is failed as
    runner_outdated, never handed out.

    A waiting claim stops (→ None, nothing assigned) when `gone()` says the caller's connection closed, or when a
    newer claim of the same runner arrived. A job claimed for a caller found gone right after is put back in the
    queue (→ None), so it waits for the runner's next live claim instead of ending runner_lost."""
    plan_level = plan_level_of(plan_level)
    try:
        wait_s = float(wait_s or 0)
    except (TypeError, ValueError):
        wait_s = 0.0
    deadline = time.monotonic() + max(0.0, min(wait_s, MAX_CLAIM_WAIT_S))
    gen = _new_claim(runner_id)
    while True:
        if gone is not None and gone():
            return None
        payload, keep_waiting, prior = _claim_once(runner_id, plan_level)
        if payload is not None:
            if gone is not None and gone():
                _release(runner_id, payload["id"], prior)
                return None
            return payload
        if not keep_waiting:
            return None
        left = deadline - time.monotonic()
        if left <= 0:
            return None
        time.sleep(min(CLAIM_RECHECK_S, left))
        if _superseded(runner_id, gen):
            return None


def _own_running(s, runner_id: str, job_id: str) -> Job:
    """The job, when it is this runner's and still running. SiteError 404 not_found | 409 job_not_running."""
    j = s.get(Job, job_id)
    if j is None or j.runner_id != runner_id:
        raise SiteError(404, "not_found", "job not found")
    if j.status != "running":
        raise SiteError(409, "job_not_running", "this job already ended")
    return j


def _ended() -> SiteError:
    return SiteError(409, "job_not_running", "this job already ended")


def _ms(duration_ms) -> int:
    ok = isinstance(duration_ms, (int, float)) and not isinstance(duration_ms, bool)
    return max(0, int(duration_ms)) if ok else 0


def _runner_block(s, runner_id: str, duration_ms: int) -> dict:
    version = s.scalar(select(Runner.agent_version).where(Runner.id == runner_id))
    return {"runner_id": runner_id, "agent_version": version or "", "duration_ms": duration_ms}


def report_progress(runner_id: str, job_id: str, message: str | None, data: dict | None
                    ) -> tuple[bool, bool | None]:
    """Heartbeat (always), and with a message or data a `progress` job event and jobs.progress → (the job's cancel
    flag, `commit`). `commit` is None unless the call sent `submit_started` (the commit handshake, P5.6): then it is
    True only for a local write that is not a dry run, whose cancel flag is not set, and whose write record (this
    job's, still running) now has submit_started set, in the same transaction as the progress event. A set cancel
    flag answers (True, False) and changes nothing. SiteError 404 not_found | 409 job_not_running | 422
    invalid_input (text that cannot be stored)."""
    asked = isinstance(data, dict) and "submit_started" in data
    wants_commit = asked and data.get("submit_started") is True
    check_text(message=message)
    for k, v in (data if isinstance(data, dict) else {}).items():
        check_text(data=k)
        check_text(data=v)
    # defence in depth (P2.1): the agent strips on the machine; what it sent passes the generic rules again here,
    # before anything is stored or cut
    if isinstance(message, str):
        message = GENERIC.text(message)
    if isinstance(data, dict):
        data = GENERIC.value(data)
    with session_scope() as s:
        j = _own_running(s, runner_id, job_id)
        commit: bool | None = False if asked else None
        rec = _write_record(s, j) if wants_commit else None
        if rec is not None and j.cancel_requested:  # cancelled before the point of no return: nothing is clicked
            return True, False
        values: dict = {"heartbeat_at": now()}
        scalars = {k: v for k, v in (data if isinstance(data, dict) else {}).items()
                   if isinstance(k, str) and isinstance(v, (int, float, str, bool))}
        message = message if isinstance(message, str) and message else None
        if message or scalars:
            snap = dict(j.progress or {})
            snap.update(scalars)
            if message:
                snap["message"] = message[:300]
            values["progress"] = snap
        # the job row first, then the write record: the order _finish / _finalize_write take (no deadlock). A commit
        # request's UPDATE also requires the cancel flag unset, so a cancel that lands between the read above and
        # this UPDATE wins and nothing is clicked.
        where = [Job.id == job_id, Job.runner_id == runner_id, Job.status == "running"]
        if rec is not None:
            where.append(func.coalesce(Job.cancel_requested, false()) == false())
        won = s.execute(update(Job).where(*where).values(**values)
                        .execution_options(synchronize_session=False)).rowcount
        if not won:
            st = s.execute(select(Job.status, Job.cancel_requested).where(Job.id == job_id)).first()
            if rec is not None and st is not None and st[0] == "running" and st[1]:
                return True, False               # lost to the cancel: the record and the job are unchanged
            raise _ended()
        if rec is not None:
            commit = bool(s.execute(update(WriteRecord).where(
                WriteRecord.id == rec.id, WriteRecord.job_id == job_id, WriteRecord.status == "running")
                .values(submit_started=True, updated_at=now()).execution_options(synchronize_session=False)).rowcount)
        if "progress" in values:
            s.add(JobEvent(job_id=job_id, type="progress", data=values["progress"]))
        if commit:
            log.info("runner_commit_confirmed", job_id=job_id, runner_id=runner_id)
        return bool(j.cancel_requested), commit


def _stat_scalar(v):
    """A scalar of a plan's stats (None, bool, int, finite float, or text cut to MAX_STATS_TEXT), or ... (dropped)."""
    if v is None or isinstance(v, (bool, int)):
        return v
    if isinstance(v, float):
        return v if math.isfinite(v) else ...
    if isinstance(v, str):
        return v[:MAX_STATS_TEXT]
    return ...


def _plan_stats(stats) -> dict:
    """The stats of a plan result as stored: only PLAN_STATS_KEYS, each a scalar or a small flat object / list of
    scalars (anything nested or of another type is dropped), then the server's redaction pass."""
    out: dict = {}
    for key in PLAN_STATS_KEYS:
        if not isinstance(stats, dict) or key not in stats:
            continue
        v = stats[key]
        if isinstance(v, dict):
            flat = {}
            for k, x in v.items():
                x = _stat_scalar(x)
                if isinstance(k, str) and x is not ...:
                    flat[k[:MAX_STATS_TEXT]] = x
                    if len(flat) >= MAX_STATS_ENTRIES:
                        break
            out[key] = flat
        elif isinstance(v, list):
            out[key] = [x for x in map(_stat_scalar, v) if x is not ...][:MAX_STATS_ENTRIES]
        else:
            v = _stat_scalar(v)
            if v is not ...:
                out[key] = v
    return GENERIC.value(out)


def _plan_result_problem(result) -> str | None:
    """Why a PlanWire is not one (P2.2 `complete` for type plan), or None."""
    extra = sorted(str(k) for k in result if k not in PLAN_RESULT_KEYS)
    if extra:
        return f"a plan result may hold only output, session, final_url, calls and stats (not {', '.join(extra)})"
    if not isinstance(result.get("output"), dict):
        return "result.output must be an object"
    if result.get("session") not in ("ok", None):
        return "result.session must be \"ok\" or null"
    if "final_url" in result and not isinstance(result["final_url"], str):
        return "result.final_url must be a string"
    calls = result.get("calls", [])
    if not isinstance(calls, list) or any(not isinstance(c, dict) for c in calls):
        return "result.calls must be a list of objects"
    if len(calls) > MAX_PLAN_CALLS:
        return f"result.calls has more than {MAX_PLAN_CALLS} entries"
    for c in calls:
        status = c.get("status")
        if not isinstance(c.get("url"), str) or isinstance(status, bool) or not isinstance(status, int):
            return "every entry of result.calls needs a string url and an integer status"
    stats = result.get("stats", {})
    if not isinstance(stats, dict):
        return "result.stats must be an object"
    if "ai_calls" in stats and (isinstance(stats["ai_calls"], bool) or stats["ai_calls"] != 0):
        return "a local plan must not call AI (stats.ai_calls must be 0)"
    return None


def _result_problem(job_type, result) -> str | None:
    """Why a `complete` result does not fit the job's type, or None when it does."""
    if job_type not in ("render", "plan"):
        return f"this server cannot accept a result for job type {job_type!r}"
    if not isinstance(result, dict):
        return "result must be an object"
    if job_type == "plan":
        return _plan_result_problem(result)
    if not isinstance(result.get("html"), str):
        return "result.html must be a string"
    if not isinstance(result.get("final_url"), str):
        return "result.final_url must be a string"
    requests = result.get("requests")
    if not isinstance(requests, list) or any(not isinstance(x, dict) for x in requests):
        return "result.requests must be a list of objects"
    if len(requests) > MAX_RENDER_REQUESTS:
        return f"result.requests has more than {MAX_RENDER_REQUESTS} entries"
    return None


def usage_of(value) -> dict | None:
    """A reported `usage` → {"page_loads", "scrolls", "expands", "menus"} with the keys that hold an integer ≥ 0
    (anything else is ignored), or None when nothing usable was sent."""
    if not isinstance(value, dict):
        return None
    out = {k: value[k] for k in USAGE_KEYS
           if isinstance(value.get(k), int) and not isinstance(value.get(k), bool) and value[k] >= 0}
    return out or None


def partial_of(value) -> dict | None:
    """A reported `partial` → {"output": {…}} after the server's redaction pass (P3.9), or None (dropped) when it
    is not {"output": object}."""
    if not isinstance(value, dict) or not isinstance(value.get("output"), dict):
        return None
    out = GENERIC.output(scrub(value["output"]))
    return {"output": out} if isinstance(out, dict) else None


def _without_none(d: dict, *keys: str) -> dict:
    return {k: v for k, v in d.items() if k not in keys or v is not None}


def _settle_job(s, j: Job, usage: dict | None) -> None:
    """Settle the job's page-load reservation from the runner's report (only after its final UPDATE won)."""
    if j.runner_user_id:
        _pacing().settle(s, j.runner_user_id, (j.input or {}).get("site_id"), _local_of(j).get("budget"),
                         (usage or {}).get("page_loads"))


def _page_loads(usage: dict | None):
    return (usage or {}).get("page_loads")


def complete(runner_id: str, job_id: str, result: dict, duration_ms: int, usage=None, capture=None) -> str:
    """Finish a job with its result → "succeeded". The result is checked against the job's input.local.type; a
    wrong shape fails the job as invalid_result and raises SiteError(422, "invalid_result"). `usage` (P3.8) is
    stored beside the result and settles the job's page loads. A dry run's output must say `dry_run: true`, and its
    `capture` (P5.9) is stored as the job's evidence; a local write's record or a dry run's preview is finalised
    in the same session (P5.6, P5.7). SiteError 404 not_found | 409 job_not_running."""
    duration_ms = _ms(duration_ms)
    usage = usage_of(usage)
    result = scrub(result)       # a page can hold a lone surrogate: it is stored as U+FFFD, never a 500
    with session_scope() as s:
        j = _own_running(s, runner_id, job_id)
        local = (j.input or {}).get("local")
        job_type = local.get("type") if isinstance(local, dict) else None
        problem = _result_problem(job_type, result)
        dry = _is_local_write(j) and _is_dry_run(j)
        if not problem and dry and (result.get("output") or {}).get("dry_run") is not True:
            problem = "a dry run's output must have dry_run: true"
        summary = _store_evidence(s, job_id, capture) if dry else None
        block = _runner_block(s, runner_id, duration_ms)
        ended = Job.runner_id == runner_id
        stored = _without_none({"data": result, "usage": usage, "runner": block}, "usage")
        if not problem and job_type == "plan":
            # the server's own redaction pass (defence in depth; the runner already stripped it), including each
            # card's capped raw HTML (Redactor.output, P3.9)
            stored = {"data": GENERIC.output(result["output"]),
                      "plan_run": {"session": result.get("session"), "final_url": GENERIC.url(result.get("final_url")),
                                   "calls": GENERIC.value([{k: c[k] for k in PLAN_CALL_KEYS if k in c}
                                                          for c in result.get("calls") or []]),
                                   "stats": _plan_stats(result.get("stats"))},
                      "runner": block}
            if usage is not None:
                stored["usage"] = usage
        if summary is not None:
            stored["capture"] = summary
        if problem:
            text = f"the local runner sent a result of the wrong shape: {problem}"
            failure = {"code": "invalid_result", "message": text, "step": None, "evidence": None}
            won = _finish(s, job_id, "running", "failed", "invalid_result", text,
                          _without_none({"error": failure, "usage": usage, "runner": block, "capture": summary},
                                        "usage", "capture"), ended)
            status, error_code, size = "failed", "invalid_result", 0
        else:
            won = _finish(s, job_id, "running", "succeeded", None, None, stored, ended)
            status, error_code = "succeeded", None
            size = len(json.dumps(result, ensure_ascii=False, default=str).encode())
        if not won:
            raise _ended()
        _settle_job(s, j, usage)
        if not problem and j.runner_user_id:
            _pacing().after_success(s, j.runner_user_id, (j.input or {}).get("site_id"))
        if not problem and job_type == "plan" and result.get("session") == "ok":
            _set_job_session(s, runner_id, (j.input or {}).get("site_id"), "ok")
    # outside the session: the failed state above must be committed before the 422 is raised
    log.info("runner_job_done", job_id=job_id, runner_id=runner_id, status=status, error_code=error_code,
             duration_ms=duration_ms, result_bytes=size, page_loads=_page_loads(usage))
    if problem:
        raise SiteError(422, "invalid_result", problem)
    return status


def _clean_error(error) -> dict:
    """Cut a failure report to its limits. Nothing is rejected: a failure report must always land."""
    error = scrub(error) if isinstance(error, dict) else {}      # text that cannot be stored is replaced
    code = re.sub(r"[^a-z0-9_]", "", str(error.get("code") or "").lower())[:MAX_ERROR_CODE] or "runner_error"
    raw = error.get("message")
    message = (raw if isinstance(raw, str) else "" if raw is None else str(raw))
    message = (GENERIC.text(message) or "")[:MAX_ERROR_MESSAGE]       # the server's redaction pass (P2.1)
    step = error.get("step")
    step = step[:64] if isinstance(step, str) and step else None
    evidence = error.get("evidence")
    if not isinstance(evidence, dict):
        evidence = None
    else:
        evidence = GENERIC.value(evidence)        # the server's redaction pass (P2.1), before any excerpt is cut
        evidence = evidence if isinstance(evidence, dict) else {"redacted": True}
        try:
            dumped = json.dumps(evidence, ensure_ascii=False, default=str)
        except (TypeError, ValueError):
            dumped, evidence = "", None
        if evidence is not None and len(dumped.encode()) > MAX_EVIDENCE_BYTES:
            excerpt = dumped.encode()[:MAX_EVIDENCE_BYTES // 2].decode("utf-8", "ignore")
            evidence = {"truncated": True, "excerpt": excerpt}
        elif evidence is not None:
            evidence = json.loads(dumped)
    return {"code": code, "message": message or code, "step": step, "evidence": evidence}


def fail(runner_id: str, job_id: str, error: dict, duration_ms: int, usage=None, partial=None,
         committed: bool | None = None, capture=None) -> str:
    """Finish a job with the runner's failure → "failed", or "cancelled" when the code is `cancelled` and the
    job's cancel flag is set. Stores {"error", "partial", "usage", "safety", "runner"}; settles the job's page loads
    from `usage`; a safety stop (pacing.SAFETY_KIND, the kind derived here from the code, never sent by the runner)
    pauses that person's reads of the site and its end is appended to the message; a code of the error streak
    counts toward it. A local write (P5.6): `committed` (the runner's word on the commit click; anything but a
    boolean is no word) decides its write record with the stored handshake, and `capture` (P5.9) is stored as the
    job's evidence; a dry run's preview records the failure. SiteError 404 not_found | 409 job_not_running."""
    pacing = _pacing()
    duration_ms = _ms(duration_ms)
    err = _clean_error(error)
    usage, partial = usage_of(usage), partial_of(partial)
    committed = committed if isinstance(committed, bool) else None
    with session_scope() as s:
        j = _own_running(s, runner_id, job_id)
        write_job = _is_local_write(j)
        summary = _store_evidence(s, job_id, capture) if write_job else None
        status = "cancelled" if err["code"] == "cancelled" and j.cancel_requested else "failed"
        text = "cancelled by user" if status == "cancelled" else err["message"]
        site_id = (j.input or {}).get("site_id")
        kind = pacing.SAFETY_KIND.get(err["code"]) if status == "failed" else None
        safety = None
        if kind is not None:
            url = (err.get("evidence") or {}).get("url")
            safety = {"kind": kind, "url": GENERIC.url(url) if isinstance(url, str) else None, "cooldown_until": None}
        # partial, usage and safety are present only when there is one (a Phase 2 report stores what it did)
        result = _without_none({"error": err, "partial": partial, "usage": usage, "safety": safety,
                                "runner": _runner_block(s, runner_id, duration_ms), "capture": summary},
                               "partial", "usage", "safety", "capture")
        if not _finish(s, job_id, "running", status, err["code"], text, result, Job.runner_id == runner_id,
                       committed=committed if write_job else None):
            raise _ended()
        _settle_job(s, j, usage)
        cooldown = None
        if status == "failed" and j.runner_user_id:
            cooldown = pacing.after_failure(s, j.runner_user_id, site_id, err["code"])
        if cooldown is not None and safety is not None:
            # the job's error keeps the runner's words; /v2 appends the pause's end to its answer (P3.5)
            safety["cooldown_until"] = cooldown["until"].isoformat()
            s.execute(update(Job).where(Job.id == job_id).values(result=result)
                      .execution_options(synchronize_session=False))
        if err["code"] in ("runner_needs_login", "runner_session_missing"):
            _set_job_session(s, runner_id, site_id, "logged_out")
    extra = {"committed": committed} if write_job else {}
    log.info("runner_job_done", job_id=job_id, runner_id=runner_id, status=status, error_code=err["code"],
             duration_ms=duration_ms, result_bytes=0, page_loads=_page_loads(usage), **extra)
    return status


# ------------------------------------------------------------------ failure evidence (P5.9)

def _capture_text(value, cap: int) -> str | None:
    if not isinstance(value, str):
        return None
    return (GENERIC.text(value) or "")[:cap]


def _cut_html(html: str, cap: int) -> tuple[str, bool]:
    """HTML cut to at most `cap` UTF-8 bytes at a tag boundary (after the last complete `>`) → (html, cut)."""
    raw = html.encode()
    if len(raw) <= cap:
        return html, False
    head = raw[:cap].decode("utf-8", "ignore")
    end = head.rfind(">")
    return (head[:end + 1] if end >= 0 else ""), True


def _clean_screenshot(value) -> tuple[dict | None, str | None]:
    """→ (the stored screenshot {"mime", "data_b64", "width", "height", "bytes"}, why it was left out)."""
    if value is None:
        return None, None
    if not isinstance(value, dict) or value.get("mime") != "image/jpeg" or not isinstance(value.get("data_b64"), str):
        return None, "invalid"
    try:
        raw = base64.b64decode(value["data_b64"], validate=True)
    except (binascii.Error, ValueError):
        return None, "invalid"
    if not raw.startswith(JPEG_MAGIC):
        return None, "not_jpeg"
    if len(raw) > MAX_SCREENSHOT_BYTES:
        return None, "too_large"
    dims = {}
    for k in ("width", "height"):
        v = value.get(k)
        dims[k] = v if isinstance(v, int) and not isinstance(v, bool) and 0 < v <= 20000 else None
    return {"mime": "image/jpeg", "data_b64": base64.b64encode(raw).decode(), **dims, "bytes": len(raw)}, None


def _clean_capture(capture) -> dict | None:
    """A capture the runner sent → what is stored (types and caps checked again, the server's redaction pass:
    GENERIC.html on the DOM excerpt, GENERIC.text on the texts; a screenshot must be a JPEG), or None when there is
    none or it is over MAX_CAPTURE_BYTES JSON-encoded (dropped; the failure still lands)."""
    if not isinstance(capture, dict):
        return None
    try:
        size = len(json.dumps(capture, ensure_ascii=False, default=str).encode())
    except (TypeError, ValueError):
        return None
    if size > MAX_CAPTURE_BYTES:
        log.info("capture_dropped", reason="too_large", bytes=size)
        return None
    capture = scrub(capture)
    step = capture.get("step")
    code = re.sub(r"[^a-z0-9_]", "", str(capture.get("code") or "").lower())[:MAX_ERROR_CODE] or None
    url = capture.get("url")
    dom = capture.get("dom_excerpt")
    dom, cut = _cut_html(GENERIC.html(dom) or "", MAX_DOM_BYTES) if isinstance(dom, str) else (None, False)
    shot, omitted = _clean_screenshot(capture.get("screenshot"))
    sent_omitted = capture.get("screenshot_omitted")
    if omitted is None and isinstance(sent_omitted, str) and shot is None:
        omitted = re.sub(r"[^a-z0-9_]", "", sent_omitted.lower())[:32] or None
    return {"step": step[:64] if isinstance(step, str) and step else None, "code": code,
            "message": _capture_text(capture.get("message"), MAX_ERROR_MESSAGE),
            "url": (GENERIC.url(url) or "")[:MAX_CAPTURE_URL] if isinstance(url, str) else None,
            "title": _capture_text(capture.get("title"), MAX_CAPTURE_TITLE),
            "page_text": _capture_text(capture.get("page_text"), MAX_PAGE_TEXT),
            "dom_excerpt": dom, "dom_truncated": bool(cut or capture.get("dom_truncated") is True),
            "screenshot": shot, "screenshot_omitted": omitted}


def _store_evidence(s, job_id: str, capture) -> dict | None:
    """Store a cleaned capture as the job's one `evidence` event → the summary kept in jobs.result.capture, or None."""
    data = _clean_capture(capture)
    if data is None:
        return None
    data["captured_at"] = now().isoformat()
    ev = JobEvent(job_id=job_id, type=EVIDENCE_EVENT, data=data)
    s.add(ev)
    s.flush()
    shot = data.get("screenshot")
    return {"event_id": ev.id, "step": data["step"], "code": data["code"], "has_screenshot": shot is not None,
            "screenshot_bytes": shot["bytes"] if shot else 0,
            "dom_bytes": len((data.get("dom_excerpt") or "").encode()),
            "text_chars": len(data.get("page_text") or "")}


def evidence_of(s, job_id: str) -> dict | None:
    """The newest evidence event of a job (its data), or None."""
    ev = s.scalar(select(JobEvent).where(JobEvent.job_id == job_id, JobEvent.type == EVIDENCE_EVENT)
                  .order_by(JobEvent.id.desc()).limit(1))
    return dict(ev.data or {}) if ev is not None else None
