"""A fake Zer0 issuer (discovery, JWKS, authorize, token) behind httpx.MockTransport, and a helper that signs a test
client in through the real /auth/zer0/start + /auth/zer0/callback routes."""
from __future__ import annotations

import base64
import hashlib
import json
import secrets
import time
from urllib.parse import parse_qs, urlparse

import httpx
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric import padding, rsa
from fastapi.testclient import TestClient

ISSUER = "https://zer0.test"
CLIENT_ID = "scraper0"
CLIENT_SECRET = "test-client-secret-of-at-least-32-chars"
TENANT = "smalltech"

_KEY = rsa.generate_private_key(public_exponent=65537, key_size=2048)


def b64(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).decode().rstrip("=")


def _int(n: int) -> str:
    return b64(n.to_bytes((n.bit_length() + 7) // 8, "big"))


def sign(claims: dict, kid: str = "k1", key=None, alg: str = "RS256") -> str:
    key = key or _KEY
    head = b64(json.dumps({"alg": alg, "kid": kid}).encode())
    body = b64(json.dumps(claims).encode())
    sig = key.sign(f"{head}.{body}".encode(), padding.PKCS1v15(), hashes.SHA256())
    return f"{head}.{body}.{b64(sig)}"


class FakeZer0:
    def __init__(self):
        self.kid = "k1"
        self.codes: dict[str, dict] = {}
        self.jwks_fetches = 0
        self.token_requests = 0
        self.override: dict | None = None     # claims to merge into the next ID token
        self.raw_token: str | None = None     # return this id_token verbatim

    def jwk(self) -> dict:
        n = _KEY.public_key().public_numbers()
        return {"kty": "RSA", "kid": self.kid, "use": "sig", "alg": "RS256", "n": _int(n.n), "e": _int(n.e)}

    def handler(self, request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path == "/.well-known/openid-configuration":
            return httpx.Response(200, json={"issuer": ISSUER, "authorization_endpoint": f"{ISSUER}/oauth2/authorize",
                                             "token_endpoint": f"{ISSUER}/oauth2/token",
                                             "jwks_uri": f"{ISSUER}/.well-known/jwks.json"})
        if path == "/.well-known/jwks.json":
            self.jwks_fetches += 1
            return httpx.Response(200, json={"keys": [self.jwk()]})
        if path == "/oauth2/token" and request.method == "POST":
            self.token_requests += 1
            auth = request.headers.get("authorization", "")
            if auth != "Basic " + base64.b64encode(f"{CLIENT_ID}:{CLIENT_SECRET}".encode()).decode():
                return httpx.Response(401, json={"error": "invalid_client"})
            form = parse_qs(request.content.decode())
            grant = self.codes.pop(form.get("code", [""])[0], None)
            if grant is None or form.get("grant_type") != ["authorization_code"]:
                return httpx.Response(400, json={"error": "invalid_grant"})
            verifier = form.get("code_verifier", [""])[0]
            if b64(hashlib.sha256(verifier.encode()).digest()) != grant["challenge"] \
                    or form.get("redirect_uri", [""])[0] != grant["redirect_uri"]:
                return httpx.Response(400, json={"error": "invalid_grant"})
            if self.raw_token:
                return httpx.Response(200, json={"id_token": self.raw_token, "token_type": "Bearer"})
            now = int(time.time())
            claims = {"iss": ISSUER, "aud": CLIENT_ID, "sub": grant["sub"], "email": grant["email"],
                      "email_verified": True, "name": grant["name"], "tenant": TENANT, "nonce": grant["nonce"],
                      "roles": [grant["role"]] if grant["role"] else [], "iat": now, "exp": now + 300}
            claims.update(self.override or {})
            return httpx.Response(200, json={"id_token": sign(claims, self.kid), "token_type": "Bearer"})
        return httpx.Response(404, json={"error": "not_found"})

    def issue_code(self, authorize_url: str, *, email: str, role: str | None, sub: str | None = None,
                   name: str = "") -> tuple[str, str]:
        """What Zer0's authorize endpoint does after the person signed in: a one-time code. Returns (code, state)."""
        q = {k: v[0] for k, v in parse_qs(urlparse(authorize_url).query).items()}
        code = secrets.token_urlsafe(16)
        self.codes[code] = {"challenge": q["code_challenge"], "redirect_uri": q["redirect_uri"], "nonce": q["nonce"],
                            "email": email, "role": role, "sub": sub or "u_" + hashlib.sha1(email.encode()).hexdigest()[:12],
                            "name": name}
        return code, q["state"]


CURRENT: FakeZer0 | None = None   # the issuer of the running test (conftest.zer0)


def sign_in(app, email: str, role: str | None = "admin", *, sub: str | None = None, name: str = "",
            client: TestClient | None = None, next_path: str = "/app") -> TestClient:
    """Signs a test client in through the real routes. Asserts the sign-in worked."""
    c = client or TestClient(app)
    c, r = start_and_callback(c, CURRENT, email, role, sub=sub, name=name, next_path=next_path)
    assert r.status_code == 303 and r.headers["location"] == next_path, (r.status_code, r.headers.get("location"))
    return c


def start_and_callback(c: TestClient, fake: FakeZer0, email: str, role: str | None, *, sub: str | None = None,
                       name: str = "", next_path: str = "/app"):
    r = c.get("/auth/zer0/start", params={"next": next_path}, follow_redirects=False)
    assert r.status_code == 303, r.text
    code, state = fake.issue_code(r.headers["location"], email=email, role=role, sub=sub, name=name)
    return c, c.get("/auth/zer0/callback", params={"code": code, "state": state}, follow_redirects=False)
