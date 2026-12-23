"""Local runners (spec/local-runner.md).

/v1/runner/…   the runner protocol v1: called by the agent with `Authorization: Bearer s0r_…` (pair: no auth).
               These never read the session cookie and need no CSRF header.
/v1/runners    the dashboard API: a person's own runner and its pairing code (session; tenant from X-Tenant).
"""
from __future__ import annotations

import json
import threading

import anyio
from fastapi import APIRouter, Body, Depends, Request, Response
from sqlalchemy import select
from starlette.concurrency import run_in_threadpool

from scraper0.api.deps import APIError, resolve
from scraper0.api.routes_public import _rate_limit, client_ip
from scraper0.db.models import Runner
from scraper0.db.session import session_scope
from scraper0.services import runners
from scraper0.services.sites import SiteError

router = APIRouter(prefix="/v1")

MAX_RESULT_BYTES = 10 * 1024 * 1024      # a `complete` body over this is refused (413)
MAX_SMALL_BODY_BYTES = 64 * 1024        # any other authenticated runner body read after its 401 check
PAIR_ATTEMPTS, PAIR_WINDOW_S = 10, 600   # per client IP


def _call(fn, *a, **kw):
    try:
        return fn(*a, **kw)
    except SiteError as e:
        raise APIError(e.status, e.code, e.message, e.extra) from None


def _bearer(request: Request) -> str | None:
    scheme, _, value = request.headers.get("authorization", "").partition(" ")
    return value.strip() if scheme.lower() == "bearer" and value.strip() else None


def _check_protocol(body: dict) -> None:
    protocol = body.get("protocol")
    if protocol is None:
        return
    if isinstance(protocol, bool) or not isinstance(protocol, int):
        raise APIError(422, "invalid_input", "protocol must be an integer")
    if protocol < runners.MIN_PROTOCOL:
        raise APIError(426, "agent_upgrade_required", "this agent is too old for this server: update scraper0 on "
                                                      "this machine")


def _runner_id(request: Request, body: dict | None = None, seen: bool = True) -> str:
    """Authenticate the runner token → runner id. Marks the runner seen unless told not to (GET /v1/runner/me)."""
    with session_scope() as s:
        r = _call(runners.runner_for_token, s, _bearer(request))
        if body is not None:
            _check_protocol(body)
            version = body.get("agent_version")
            if isinstance(version, str) and version and version[:32] != r.agent_version:
                if not runners.storable(version):      # a lone surrogate: refused as `pair` refuses it, not a 500
                    raise APIError(422, "invalid_input", "agent_version must be valid text (it has a character "
                                                         "that cannot be stored)")
                r.agent_version = version[:32]
        if seen:
            runners.mark_seen(s, r)
        return r.id


async def _read_capped(request: Request, cap: int = MAX_RESULT_BYTES, what: str = "the result is larger than 10 MB",
                       empty: bytes = b"null") -> dict:
    """A JSON object body, refused with 413 as soon as it passes the cap (never buffered beyond it). An empty body
    parses as `empty`."""
    too_large = APIError(413, "payload_too_large", what)
    declared = request.headers.get("content-length", "")
    if declared.isdigit() and int(declared) > cap:
        raise too_large
    chunks, size = [], 0
    async for chunk in request.stream():
        size += len(chunk)
        if size > cap:
            raise too_large
        chunks.append(chunk)
    try:
        body = json.loads(b"".join(chunks) or empty)
    except (ValueError, UnicodeDecodeError):
        raise APIError(422, "invalid_input", "the body must be JSON") from None
    if not isinstance(body, dict):
        raise APIError(422, "invalid_input", "the body must be a JSON object")
    return body


async def _authed_result(request: Request) -> tuple[str, dict]:
    """`complete`: (runner id, JSON body). The token is authenticated in full first, in a short DB session that
    is closed before any of the body is read: a caller without a live runner token gets its 401 and the server
    reads and holds none of what it sent."""
    runner_id = await run_in_threadpool(_runner_id, request)
    return runner_id, await _read_capped(request)


async def _authed_small_body(request: Request) -> tuple[str, dict]:
    """A small runner call: (runner id, JSON object body; an empty body is {}). Authenticated in full before any of
    the body is read, so an anonymous caller gets its 401 whatever it sent (never a 422 for a malformed body)."""
    runner_id = await run_in_threadpool(_runner_id, request)
    return runner_id, await _read_capped(request, MAX_SMALL_BODY_BYTES, "the body is larger than 64 KB", b"{}")


# ------------------------------------------------------------------ runner protocol v1

@router.post("/runner/pair", status_code=201)
def pair(request: Request, body: dict = Body(...)):
    _rate_limit(f"runner_pair:{client_ip(request)}", PAIR_ATTEMPTS, PAIR_WINDOW_S)
    _check_protocol(body)
    code, name = body.get("code"), body.get("name")
    if not isinstance(code, str) or not code.strip():
        raise APIError(422, "invalid_input", "code is required")
    if name is not None and not isinstance(name, str):
        raise APIError(422, "invalid_input", "name must be a string")
    platform, version = body.get("platform"), body.get("agent_version")
    return {"data": _call(runners.pair, code, name, platform if isinstance(platform, str) else "",
                          version if isinstance(version, str) else "")}


@router.get("/runner/me")
def me(request: Request):
    with session_scope() as s:
        r = _call(runners.runner_for_token, s, _bearer(request))     # does not count as "seen"
        return {"data": runners.identity(s, r)}


@router.delete("/runner/me", status_code=204)
def unpair(request: Request):
    with session_scope() as s:
        runners.revoke(s, _call(runners.runner_for_token, s, _bearer(request)))
    return Response(status_code=204)


async def _watch_disconnect(request: Request, gone: threading.Event) -> None:
    """Wait for the ASGI disconnect of the caller → `gone` set. A plain wait, not `request.is_disconnected()`: that
    one's immediate cancel never sees the disconnect through the app's `@app.middleware("http")`."""
    try:
        while not gone.is_set():
            if (await request.receive()).get("type") == "http.disconnect":
                gone.set()
    except Exception:       # noqa: BLE001 — a receive that cannot be read any more: leave `gone` as it is
        return


@router.post("/runner/claim")
async def claim(request: Request, body: dict | None = Body(None)):
    """Async so that a waiting claim can notice its caller went away (an agent stopped with Ctrl-C): it then gives
    up without taking a job, and a job it took for a caller already gone goes back to the queue (services/runners
    .claim). The DB work runs in the thread pool, as it would for a sync route."""
    body = body or {}
    wait_s = body.get("wait_s", 0)
    if isinstance(wait_s, bool) or not isinstance(wait_s, (int, float)) or not 0 <= wait_s <= runners.MAX_CLAIM_WAIT_S:
        raise APIError(422, "invalid_input", f"wait_s must be a number from 0 to {runners.MAX_CLAIM_WAIT_S}")
    # claim marks it seen on every check while it waits
    runner_id = await run_in_threadpool(_runner_id, request, body, False)
    # plan_level (P3.8): missing (an agent from before Phase 3) or not an integer ≥ 1 counts as 1
    level = runners.plan_level_of(body.get("plan_level"))
    gone, out = threading.Event(), {}

    async def run_claim():
        try:
            out["job"] = await run_in_threadpool(_call, runners.claim, runner_id, wait_s, level, gone.is_set)
        except Exception as e:      # noqa: BLE001 — re-raised below, outside the task group (no ExceptionGroup)
            out["error"] = e
        tg.cancel_scope.cancel()    # the claim is done: stop watching for the disconnect

    async with anyio.create_task_group() as tg:
        tg.start_soon(_watch_disconnect, request, gone)
        tg.start_soon(run_claim)
    if "error" in out:
        raise out["error"]
    return {"data": {"job": out["job"]}}


@router.post("/runner/jobs/{job_id}/progress")
def progress(job_id: str, request: Request, body: dict | None = Body(None)):
    body = body or {}
    message, data = body.get("message"), body.get("data")
    if message is not None and not isinstance(message, str):
        raise APIError(422, "invalid_input", "message must be a string")
    if data is not None and not isinstance(data, dict):
        raise APIError(422, "invalid_input", "data must be an object")
    runner_id = _runner_id(request)
    cancel, commit = _call(runners.report_progress, runner_id, job_id, message, data)
    out = {"cancel": cancel}
    if commit is not None:          # only when the call sent submit_started: the commit handshake (P5.6)
        out["commit"] = commit
    return {"data": out}


@router.post("/runner/jobs/{job_id}/complete")
def complete(job_id: str, authed: tuple[str, dict] = Depends(_authed_result)):
    runner_id, body = authed
    status = _call(runners.complete, runner_id, job_id, body.get("result"), body.get("duration_ms"),
                   body.get("usage"), body.get("capture"))
    return {"data": {"status": status}}


async def _authed_failure(request: Request) -> tuple[str, dict]:
    """`fail`: as `complete` (10 MB cap, authenticated before any of the body is read); an empty body is {}."""
    runner_id = await run_in_threadpool(_runner_id, request)
    return runner_id, await _read_capped(request, what="the failure report is larger than 10 MB", empty=b"{}")


@router.post("/runner/jobs/{job_id}/fail")
def fail(job_id: str, authed: tuple[str, dict] = Depends(_authed_failure)):
    """Read like `complete` (P3.8): the token is authenticated before any of the body is read, and the body (it may
    carry a partial output) is capped at 10 MB."""
    runner_id, body = authed
    committed = body.get("committed")
    return {"data": {"status": _call(runners.fail, runner_id, job_id, body.get("error"), body.get("duration_ms"),
                                     body.get("usage"), body.get("partial"),
                                     committed if isinstance(committed, bool) else None, body.get("capture"))}}


@router.get("/runner/sites/{site_id}/sign-in")
def sign_in_info(site_id: str, request: Request):
    """SignIn for `agent login` (P2.4): where the person signs in to a site, and the check of a signed-in page."""
    _runner_id(request)
    return {"data": _call(runners.sign_in_for_site, site_id)}


@router.post("/runner/sessions/{site_id}")
def report_session(site_id: str, authed: tuple[str, dict] = Depends(_authed_small_body)):
    """`agent login` reports the sign-in state of the runner's profile on a site → the runner's sessions."""
    runner_id, body = authed                                 # 401 before any of the body is read
    state = body.get("state")
    if state not in runners.SESSION_STATES:
        raise APIError(422, "invalid_input", "state must be \"ok\" or \"logged_out\"")
    info = _call(runners.sign_in_for_site, site_id)          # 404 site_not_onboarded | sign_in_unknown
    with session_scope() as s:
        r = s.get(Runner, runner_id)
        return {"data": {"sessions": _call(runners.set_session, s, r, info["site_id"], state)}}


# ------------------------------------------------------------------ dashboard API

@router.get("/runners")
def list_runners(request: Request):
    p = resolve(request)
    with session_scope() as s:
        rows = s.scalars(select(Runner).where(Runner.tenant_id == p.tenant_id, Runner.revoked_at.is_(None))
                         .order_by(Runner.created_at, Runner.id)).all()
        viewer = p.user.id if p.user else None
        return {"data": [runners.runner_public(s, r, viewer) for r in rows]}


@router.post("/runners", status_code=201)
def create_runner(request: Request, body: dict | None = Body(None)):
    p = resolve(request)      # a Zer0 viewer is refused here (403 read_only)
    if p.user is None:
        raise APIError(403, "forbidden", "API keys cannot pair a local runner: a runner belongs to a person. "
                                         "Sign in to the dashboard and add it under Local runners.")
    name = (body or {}).get("name")
    if name is not None and not isinstance(name, str):
        raise APIError(422, "invalid_input", "name must be a string")
    with session_scope() as s:
        r, code, expires = _call(runners.create_pairing, s, p.tenant_id, p.user.id, name)
        return {"data": {"runner": runners.runner_public(s, r, p.user.id), "pairing_code": code,
                         "expires_at": expires.isoformat()}}


@router.delete("/runners/{runner_id}", status_code=204)
def revoke_runner(runner_id: str, request: Request):
    p = resolve(request)
    with session_scope() as s:
        r = s.get(Runner, runner_id)
        if r is None or r.tenant_id != p.tenant_id or r.revoked_at is not None:
            raise APIError(404, "not_found", "runner not found")
        owner = p.user is not None and r.user_id == p.user.id
        if not (owner or p.role == "admin" or p.is_platform_admin):
            raise APIError(403, "forbidden", "only the runner's owner or a tenant admin can revoke it")
        runners.revoke(s, r)
    return Response(status_code=204)
