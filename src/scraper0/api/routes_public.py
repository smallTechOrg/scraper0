from __future__ import annotations

import threading
import time
from collections import defaultdict, deque

from fastapi import APIRouter, Body, Request, Response
from fastapi.responses import JSONResponse
from sqlalchemy import select, text

from scraper0 import __version__
from scraper0.api.deps import SESSION_COOKIE, APIError, resolve
from scraper0.config import get_settings
from scraper0.core.entities import BUILTIN_SPECS
from scraper0.db.models import AccessRequest, User
from scraper0.db.session import session_scope
from scraper0.services import auth as auth_svc

router = APIRouter()

_rl: dict[str, deque] = defaultdict(deque)
_rl_lock = threading.Lock()


def _rate_limit(key: str, limit: int, window_s: int) -> None:
    nowt = time.monotonic()
    with _rl_lock:
        q = _rl[key]
        while q and nowt - q[0] > window_s:
            q.popleft()
        if len(q) >= limit:
            raise APIError(429, "rate_limited", "too many requests, try again later")
        q.append(nowt)


def client_ip(request: Request) -> str:
    fwd = request.headers.get("x-forwarded-for", "")
    return fwd.split(",")[0].strip() if fwd else (request.client.host if request.client else "?")


@router.get("/api/health")
def health():
    db = "ok"
    try:
        with session_scope() as s:
            s.execute(text("SELECT 1"))
    except Exception:
        db = "error"
    body = {"status": "ok" if db == "ok" else "degraded", "message": "Service is running", "db": db,
            "version": __version__}
    return JSONResponse(body, status_code=200 if db == "ok" else 503)


@router.get("/health")
def standard_health():
    """The agent standard's health check (zer0 spec/agent-standard.md section 4): public, one cheap DB query."""
    try:
        with session_scope() as s:
            s.execute(text("SELECT 1"))
        ok = True
    except Exception:
        ok = False
    body = {"status": "ok" if ok else "error", "version": get_settings().version or "dev"}
    return JSONResponse(body, status_code=200 if ok else 503, headers={"Cache-Control": "no-store"})


@router.get("/v1/meta")
def meta():
    from scraper0.connectors.base import all_connectors
    return {"data": {"version": __version__, "entities": list(BUILTIN_SPECS),
                     "connectors": [{"name": c.name, "source": c.source, "description": c.description,
                                     "actions": sorted(c.actions)} for c in all_connectors()]}}


@router.post("/v1/access-requests", status_code=201)
def access_request(request: Request, body: dict = Body(...)):
    _rate_limit(f"ar:{client_ip(request)}", 5, 3600)
    name, email = str(body.get("name") or "").strip(), str(body.get("email") or "").strip().lower()
    if not name or "@" not in email or len(email) > 320 or len(name) > 200:
        raise APIError(422, "invalid_input", "name and a valid email are required")
    with session_scope() as s:
        ar = AccessRequest(name=name, email=email, organisation=str(body.get("organisation") or "")[:200],
                           use_case=str(body.get("use_case") or "")[:4000])
        s.add(ar)
        s.flush()
        return {"data": {"id": ar.id, "status": "pending"}}


# ------------------------------------------------------------------ auth
# Sign-in is "Sign in with Google" via Zer0 only (api/routes_auth.py). There is no password login, invite link or
# password change.

def _user(u: User) -> dict:
    return {"id": u.id, "email": u.email, "name": u.name, "is_platform_admin": u.is_platform_admin}


@router.post("/v1/auth/logout", status_code=204)
def logout(request: Request):
    with session_scope() as s:
        auth_svc.end_session(s, request.cookies.get(SESSION_COOKIE))
    resp = Response(status_code=204)
    resp.delete_cookie(SESSION_COOKIE, path="/")
    return resp


@router.get("/v1/auth/me")
def me(request: Request):
    p = resolve(request, need_tenant=False)
    if p.user is None:
        raise APIError(400, "not_a_user", "API keys have no user; use GET /v1/tenant")
    with session_scope() as s:
        u = s.get(User, p.user.id)
        tenants = [{"id": t.id, "slug": t.slug, "name": t.name, "role": r, "status": t.status}
                   for t, r in auth_svc.memberships(s, u)]
        return {"data": {"user": _user(u), "tenants": tenants, "zer0_role": p.zer0_role}}


def users_by_ids(s, ids):
    return {u.id: u for u in s.scalars(select(User).where(User.id.in_(ids)))}
