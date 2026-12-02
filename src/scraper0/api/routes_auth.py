"""Sign in with Google via Zer0 (Zer0 identity contract v1, part B): OIDC authorization code + PKCE (S256).

``GET /auth/zer0/start?next=/app`` creates state, nonce and a PKCE verifier, keeps them in a short-lived ENCRYPTED
cookie bound to this browser, and redirects (303) to Zer0's authorization endpoint. ``GET /auth/zer0/callback``
checks the state against that cookie, redeems the code (client_secret_basic + code_verifier), verifies the ID token
(RS256 via JWKS, iss, aud = client id, exp/iat with 60 s skew, nonce, tenant), maps the person to a scraper0 user
(services/zer0_login.py) and starts scraper0's OWN session (the s0_session cookie). Failures go back to
``/login?error=<code>``.

The dashboard proxies /auth/zer0/* to the API (frontend/next.config.ts), so both cookies are first-party on the
dashboard's origin. The redirect URI is ``SCRAPER0_FRONTEND_URL`` + ``/auth/zer0/callback``; register it in Zer0.
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import json
import time
from urllib.parse import urlencode

import structlog
from cryptography.fernet import InvalidToken
from fastapi import APIRouter, Request
from fastapi.responses import RedirectResponse, Response

from scraper0.api.deps import SESSION_COOKIE, APIError
from scraper0.config import get_settings
from scraper0.core import crypto, zer0
from scraper0.db.session import session_scope
from scraper0.services import auth as auth_svc
from scraper0.services.zer0_login import SignInRefused, user_for_identity

log = structlog.get_logger("scraper0.auth.zer0")
router = APIRouter()

START_PATH = "/auth/zer0/start"
CALLBACK_PATH = "/auth/zer0/callback"
PENDING_COOKIE = "s0_zer0_auth"
PENDING_TTL_S = 600
DEFAULT_NEXT = "/app"
NO_STORE = {"Cache-Control": "no-store"}


def safe_next(value: str | None) -> str:
    """Only a path on this site (no scheme, no host, no //, no backslash)."""
    if not value or not value.startswith("/") or value.startswith("//") or "\\" in value or len(value) > 500:
        return DEFAULT_NEXT
    return value


def code_challenge(verifier: str) -> str:
    return base64.urlsafe_b64encode(hashlib.sha256(verifier.encode("ascii")).digest()).decode("ascii").rstrip("=")


def redirect_uri() -> str:
    return get_settings().frontend_url.rstrip("/") + CALLBACK_PATH


def _fernet():
    return crypto.derived_fernet("zer0-pending-sign-in")


def _read_pending(request: Request) -> dict | None:
    raw = request.cookies.get(PENDING_COOKIE)
    if not raw:
        return None
    try:
        data = json.loads(_fernet().decrypt(raw.encode("ascii"), ttl=PENDING_TTL_S))
    except (InvalidToken, ValueError, TypeError, UnicodeError):
        return None
    if not isinstance(data, dict) or not all(isinstance(data.get(k), str) and data[k] for k in ("s", "n", "v", "r")):
        return None
    return data


def _enabled() -> None:
    if not get_settings().zer0_enabled:
        raise APIError(404, "zer0_disabled", "Sign in with Google via Zer0 is not configured on this scraper0")


def _fail(code: str, next_path: str = DEFAULT_NEXT) -> Response:
    q = {"error": code}
    if next_path != DEFAULT_NEXT:
        q["next"] = next_path
    resp = RedirectResponse(f"/login?{urlencode(q)}", status_code=303, headers=NO_STORE)
    resp.delete_cookie(PENDING_COOKIE, path="/auth/zer0")
    return resp


@router.get("/v1/auth/config")
def auth_config():
    return {"data": {"google_sign_in": get_settings().zer0_enabled}}


@router.get(START_PATH, include_in_schema=False)
def zer0_start(next: str | None = None):
    _enabled()
    st = get_settings()
    target = safe_next(next)
    state, nonce, verifier = crypto.token(32), crypto.token(32), crypto.token(48)
    callback = redirect_uri()
    params = {"response_type": "code", "client_id": st.zer0_client_id or "", "redirect_uri": callback,
              "scope": "openid email profile", "state": state, "nonce": nonce,
              "code_challenge": code_challenge(verifier), "code_challenge_method": "S256",
              "tenant": st.zer0_tenant or ""}
    try:
        location = zer0.get_client(st.zer0_issuer or "").authorize_url(params)
    except zer0.Zer0Error as e:
        log.warning("zer0_login_failed", reason=e.reason)
        return _fail("unavailable", target)
    pending = {"s": state, "n": nonce, "v": verifier, "r": callback, "x": target, "e": int(time.time()) + PENDING_TTL_S}
    resp = RedirectResponse(location, status_code=303, headers=NO_STORE)
    resp.set_cookie(PENDING_COOKIE, _fernet().encrypt(json.dumps(pending, separators=(",", ":")).encode()).decode(),
                    max_age=PENDING_TTL_S, httponly=True, samesite="lax", secure=st.cookie_secure, path="/auth/zer0")
    log.info("zer0_login_started")
    return resp


@router.get(CALLBACK_PATH, include_in_schema=False)
def zer0_callback(request: Request, code: str | None = None, state: str | None = None, error: str | None = None):
    _enabled()
    st = get_settings()
    pending = _read_pending(request)
    if pending is None:
        log.warning("zer0_login_failed", reason="no_pending")
        return _fail("start_again")
    target = safe_next(pending.get("x"))
    if not state or not hmac.compare_digest(state.encode(), pending["s"].encode()):
        log.warning("zer0_login_failed", reason="state")
        return _fail("start_again", target)
    if error:
        log.warning("zer0_login_failed", reason="provider_error", error=error[:60])
        return _fail("no_access" if error == "access_denied" else "zer0_error", target)
    if not code:
        log.warning("zer0_login_failed", reason="no_code")
        return _fail("zer0_error", target)
    client = zer0.get_client(st.zer0_issuer or "")
    try:
        id_token = client.exchange_code(
            code=code, redirect_uri=pending["r"], code_verifier=pending["v"], client_id=st.zer0_client_id or "",
            client_secret=st.zer0_client_secret.get_secret_value() if st.zer0_client_secret else "")
        identity = client.verify(id_token, audience=st.zer0_client_id or "", tenant=st.zer0_tenant or "",
                                 nonce=pending["n"])
    except zer0.Zer0Error as e:
        log.warning("zer0_login_failed", reason=e.reason)
        if e.reason in ("exchange", "unavailable", "tenant"):
            return _fail({"exchange": "exchange_failed"}.get(e.reason, e.reason), target)
        return _fail("invalid_token", target)
    with session_scope() as s:
        try:
            user = user_for_identity(s, identity)
        except SignInRefused as e:
            log.warning("zer0_login_refused", reason=e.code, sub=identity.sub, tenant=identity.tenant)
            s.rollback()
            return _fail(e.code, target)
        auth_svc.end_session(s, request.cookies.get(SESSION_COOKIE))     # a fresh session id at every sign-in
        raw = auth_svc.create_session(s, user, st.session_days, zer0_role=identity.role)
        log.info("login_ok", method="zer0", user_id=user.id, sub=identity.sub, tenant=identity.tenant,
                 role=identity.role)
    resp = RedirectResponse(target, status_code=303, headers=NO_STORE)
    resp.delete_cookie(PENDING_COOKIE, path="/auth/zer0")
    resp.set_cookie(SESSION_COOKIE, raw, max_age=st.session_days * 86400, httponly=True, samesite="lax",
                    secure=st.cookie_secure, path="/")
    return resp
