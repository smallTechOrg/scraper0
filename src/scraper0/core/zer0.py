"""Zer0 identity (contract v1): OIDC discovery, the authorization-code exchange, ID-token verification (part B), and
the ``X-Zer0-Identity`` header Zer0 sends on MCP calls (part A, ``verify_identity_header``).

Same rules as the other Zer0 agents (sales0 ``integrations/zer0.py``):

* ``{issuer}/.well-known/openid-configuration`` gives ``authorization_endpoint``, ``token_endpoint`` and ``jwks_uri``.
  Discovery + JWKS are cached for at most an hour; a token signed with an unknown ``kid`` triggers ONE refetch (at most
  one per ``UNKNOWN_KID_REFETCH_S``, so junk kids cannot hammer Zer0).
* The code is redeemed with ``client_secret_basic`` and the PKCE ``code_verifier``.
* The ID token: RS256 against the JWKS, ``iss`` (exact), ``aud`` = client id, ``exp`` / ``iat`` / ``nbf`` with 60 s skew,
  a lifetime of at most 10 minutes, ``nonce``, and ``tenant`` = this deployment's Zer0 tenant.
* The MCP identity header: the same checks without ``nonce``, plus ``typ`` = ``zer0-identity`` and a lifetime of at most
  5 minutes.
* Tokens are never logged; only ``sub``, ``tenant`` and the decision are.

Only ``cryptography`` is used (no JWT library). ``HTTP_FACTORY`` is the test seam (an ``httpx.MockTransport`` issuer).
"""
from __future__ import annotations

import base64
import binascii
import hmac
import json
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

import httpx
import structlog
from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric import padding, rsa

log = structlog.get_logger("scraper0.zer0")

ROLE_ORDER = {"viewer": 1, "editor": 2, "admin": 3}
SKEW_S = 60
ID_TOKEN_MAX_LIFETIME_S = 600
IDENTITY_MAX_LIFETIME_S = 300
IDENTITY_TYP = "zer0-identity"
AGENT_NAME = "scraper0"
CACHE_TTL_S = 3600
UNKNOWN_KID_REFETCH_S = 30
HTTP_TIMEOUT_S = 10.0
MAX_TOKEN_BYTES = 16 * 1024


class Zer0Error(Exception):
    """A sign-in failure. ``reason`` is a short machine word, safe to log and show (never a token)."""

    def __init__(self, reason: str, message: str) -> None:
        super().__init__(message)
        self.reason = reason
        self.message = message


@dataclass(frozen=True)
class Identity:
    sub: str
    email: str
    name: str
    tenant: str
    roles: tuple[str, ...]
    email_verified: bool | None = None

    @property
    def role(self) -> str | None:
        """The highest known role for scraper0, or None (no access)."""
        known = [r for r in self.roles if r in ROLE_ORDER]
        return max(known, key=ROLE_ORDER.__getitem__) if known else None


def _b64url_decode(part: str) -> bytes:
    try:
        return base64.urlsafe_b64decode(part + "=" * (-len(part) % 4))
    except (binascii.Error, ValueError) as exc:
        raise Zer0Error("malformed", "The token is not a valid JWT.") from exc


def _b64url_int(value: Any) -> int:
    if not isinstance(value, str):
        raise ValueError("not a string")
    return int.from_bytes(_b64url_decode(value), "big")


def _parse(token: str) -> tuple[dict, dict, bytes, bytes]:
    if not isinstance(token, str) or not token or len(token) > MAX_TOKEN_BYTES:
        raise Zer0Error("malformed", "The token is not a valid JWT.")
    parts = token.strip().split(".")
    if len(parts) != 3:
        raise Zer0Error("malformed", "The token is not a valid JWT.")
    try:
        header = json.loads(_b64url_decode(parts[0]))
        claims = json.loads(_b64url_decode(parts[1]))
    except ValueError as exc:
        raise Zer0Error("malformed", "The token is not a valid JWT.") from exc
    if not isinstance(header, dict) or not isinstance(claims, dict):
        raise Zer0Error("malformed", "The token is not a valid JWT.")
    return header, claims, f"{parts[0]}.{parts[1]}".encode("ascii"), _b64url_decode(parts[2])


def _norm_issuer(value: str) -> str:
    return value.rstrip("/")


def _num(claims: dict, name: str, *, required: bool) -> float | None:
    value = claims.get(name)
    if value is None:
        if required:
            raise Zer0Error("claims", f"The token has no {name}.")
        return None
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise Zer0Error("claims", f"The token's {name} is not a number.")
    return float(value)


def _public_key(jwk: dict) -> rsa.RSAPublicKey:
    if jwk.get("kty") != "RSA":
        raise ValueError("not an RSA key")
    return rsa.RSAPublicNumbers(_b64url_int(jwk.get("e")), _b64url_int(jwk.get("n"))).public_key()


class Zer0Client:
    """Discovery/JWKS cache + code exchange + ID-token verification for one issuer."""

    def __init__(self, issuer: str, *, now: Callable[[], float] | None = None) -> None:
        self.issuer = _norm_issuer(issuer)
        self._now = now or time.time
        self._lock = threading.Lock()
        self._discovery: dict | None = None
        self._keys: dict[str, rsa.RSAPublicKey] = {}
        self._fetched_at: float | None = None
        self._last_unknown_kid_refetch: float | None = None

    def _http(self) -> httpx.Client:
        return HTTP_FACTORY() if HTTP_FACTORY else httpx.Client(timeout=HTTP_TIMEOUT_S)

    def _get_json(self, url: str) -> dict:
        try:
            with self._http() as http:
                response = http.get(url, headers={"Accept": "application/json"})
            response.raise_for_status()
            data = response.json()
        except (httpx.HTTPError, ValueError) as exc:
            log.warning("zer0_fetch_failed", url=url, error=type(exc).__name__)
            raise Zer0Error("unavailable", "Zer0 could not be reached to check the sign-in. Try again shortly.") from exc
        if not isinstance(data, dict):
            raise Zer0Error("unavailable", "Zer0 returned an unexpected answer. Try again shortly.")
        return data

    def _refresh(self) -> None:
        """Discovery, then the JWKS it points at (caller holds the lock)."""
        discovery = self._get_json(f"{self.issuer}/.well-known/openid-configuration")
        named = discovery.get("issuer")
        if named is not None and _norm_issuer(str(named)) != self.issuer:
            raise Zer0Error("unavailable", "Zer0's discovery document names a different issuer.")
        jwks = self._get_json(str(discovery.get("jwks_uri") or f"{self.issuer}/.well-known/jwks.json"))
        keys: dict[str, rsa.RSAPublicKey] = {}
        for jwk in jwks.get("keys") or []:
            if not isinstance(jwk, dict) or not jwk.get("kid") or jwk.get("use", "sig") != "sig":
                continue
            try:
                keys[str(jwk["kid"])] = _public_key(jwk)
            except (ValueError, TypeError, Zer0Error):
                log.warning("zer0_jwk_skipped", kid=str(jwk.get("kid"))[:64])
        self._discovery, self._keys, self._fetched_at = discovery, keys, self._now()
        log.info("zer0_keys_fetched", keys=len(keys))

    def _stale(self) -> bool:
        return self._fetched_at is None or self._now() - self._fetched_at >= CACHE_TTL_S

    def discovery(self) -> dict:
        with self._lock:
            if self._discovery is None or self._stale():
                self._refresh()
            return dict(self._discovery or {})

    def key_for(self, kid: str) -> rsa.RSAPublicKey:
        with self._lock:
            if self._stale():
                self._refresh()
            key = self._keys.get(kid)
            if key is not None:
                return key
            stamp = self._now()
            recent = self._last_unknown_kid_refetch
            if recent is None or stamp - recent >= UNKNOWN_KID_REFETCH_S:
                self._last_unknown_kid_refetch = stamp
                self._refresh()          # one refetch: Zer0 may have rotated its signing key
                key = self._keys.get(kid)
            if key is None:
                raise Zer0Error("unknown_kid", "The token was signed with a key Zer0 does not publish.")
            return key

    def authorize_url(self, params: dict[str, str]) -> str:
        endpoint = self.discovery().get("authorization_endpoint")
        if not isinstance(endpoint, str) or not endpoint:
            raise Zer0Error("unavailable", "Zer0's discovery document has no authorization endpoint.")
        return str(httpx.URL(endpoint, params=params))

    def exchange_code(self, *, code: str, redirect_uri: str, code_verifier: str, client_id: str,
                      client_secret: str) -> str:
        """POST the code to the token endpoint (client_secret_basic + PKCE verifier); returns the raw id_token."""
        endpoint = self.discovery().get("token_endpoint")
        if not isinstance(endpoint, str) or not endpoint:
            raise Zer0Error("unavailable", "Zer0's discovery document has no token endpoint.")
        try:
            with self._http() as http:
                response = http.post(endpoint, auth=(client_id, client_secret), headers={"Accept": "application/json"},
                                     data={"grant_type": "authorization_code", "code": code,
                                           "redirect_uri": redirect_uri, "code_verifier": code_verifier})
        except httpx.HTTPError as exc:
            log.warning("zer0_token_exchange_unreachable", error=type(exc).__name__)
            raise Zer0Error("exchange", "Zer0 could not be reached to finish the sign-in. Try again.") from exc
        if response.status_code != 200:
            error = ""
            try:
                body = response.json()
                error = str(body.get("error", ""))[:60] if isinstance(body, dict) else ""
            except ValueError:
                pass
            log.warning("zer0_token_exchange_failed", status=response.status_code, error=error)
            raise Zer0Error("exchange", "Zer0 did not accept the sign-in code (it may have expired). Try again.")
        try:
            id_token = response.json().get("id_token")
        except (ValueError, AttributeError) as exc:
            raise Zer0Error("exchange", "Zer0 returned an unexpected answer. Try again.") from exc
        if not isinstance(id_token, str) or not id_token:
            raise Zer0Error("exchange", "Zer0 returned no ID token. Try again.")
        return id_token

    def verify(self, token: str, *, audience: str, tenant: str, nonce: str | None,
               max_lifetime_s: int = ID_TOKEN_MAX_LIFETIME_S, typ: str | None = None) -> Identity:
        """An ID token (``nonce`` given) or an MCP identity header (``nonce=None``, ``typ`` given)."""
        header, claims, signing_input, signature = _parse(token)
        if header.get("alg") != "RS256":
            raise Zer0Error("alg", "The token is not signed with RS256.")
        kid = header.get("kid")
        if not isinstance(kid, str) or not kid:
            raise Zer0Error("malformed", "The token has no key id.")
        try:
            self.key_for(kid).verify(signature, signing_input, padding.PKCS1v15(), hashes.SHA256())
        except InvalidSignature as exc:
            raise Zer0Error("signature", "The token's signature is not valid.") from exc
        if not claims.get("iss") or _norm_issuer(str(claims["iss"])) != self.issuer:
            raise Zer0Error("issuer", "The token was not issued by this deployment's Zer0.")
        aud = claims.get("aud")
        if audience not in (aud if isinstance(aud, list) else [aud]):
            raise Zer0Error("audience", "The token is meant for another application.")
        now = self._now()
        exp = _num(claims, "exp", required=True)
        iat = _num(claims, "iat", required=True)
        nbf = _num(claims, "nbf", required=False)
        assert exp is not None and iat is not None
        if exp <= now - SKEW_S:
            raise Zer0Error("expired", "The token has expired.")
        if iat > now + SKEW_S or (nbf is not None and nbf > now + SKEW_S):
            raise Zer0Error("not_yet_valid", "The token is not valid yet (check the clocks).")
        if exp - iat > max_lifetime_s:
            raise Zer0Error("lifetime", "The token lives longer than Zer0 tokens may.")
        if typ is not None and claims.get("typ") != typ:
            raise Zer0Error("typ", "The token is not a Zer0 identity token.")
        if nonce is not None:
            got = claims.get("nonce")
            if not isinstance(got, str) or not hmac.compare_digest(got.encode(), nonce.encode()):
                raise Zer0Error("nonce", "The sign-in answer does not belong to this sign-in (nonce mismatch).")
        elif typ is None:
            raise Zer0Error("claims", "Neither a nonce nor a token type to check.")
        sub = claims.get("sub")
        if not isinstance(sub, str) or not sub:
            raise Zer0Error("claims", "The token has no subject.")
        if claims.get("tenant") != tenant:
            raise Zer0Error("tenant", "The token is for another organisation.")
        roles = claims.get("roles") if isinstance(claims.get("roles"), list) else []
        verified = claims.get("email_verified")
        return Identity(sub=sub, email=str(claims.get("email") or "").strip().lower(),
                        name=str(claims.get("name") or "").strip(), tenant=str(claims["tenant"]),
                        roles=tuple(r for r in roles if isinstance(r, str)),
                        email_verified=verified if isinstance(verified, bool) else None)


HTTP_FACTORY: Callable[[], httpx.Client] | None = None   # test seam (httpx.MockTransport fake issuer)
_CLIENTS: dict[str, Zer0Client] = {}
_CLIENTS_LOCK = threading.Lock()


def get_client(issuer: str) -> Zer0Client:
    issuer = _norm_issuer(issuer)
    with _CLIENTS_LOCK:
        client = _CLIENTS.get(issuer)
        if client is None:
            client = _CLIENTS[issuer] = Zer0Client(issuer)
        return client


def verify_identity_header(token: str, *, issuer: str, tenant: str) -> Identity:
    """Contract A: the ``X-Zer0-Identity`` on an MCP call, for scraper0 in this deployment's tenant."""
    return get_client(issuer).verify(token, audience=AGENT_NAME, tenant=tenant, nonce=None,
                                     max_lifetime_s=IDENTITY_MAX_LIFETIME_S, typ=IDENTITY_TYP)


def reset_clients() -> None:
    with _CLIENTS_LOCK:
        _CLIENTS.clear()
