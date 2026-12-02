"""Encryption at rest (Fernet) for AI keys, connector state and job portal credentials, plus token hashing.

Key rotation: SCRAPER0_SECRET_KEY encrypts; SCRAPER0_SECRET_KEY_PREVIOUS (optional) still decrypts. With both set,
services/key_rotation.py re-encrypts every stored value under the current key."""
from __future__ import annotations

import base64
import hashlib
import hmac
import secrets
from functools import lru_cache

from cryptography.fernet import Fernet, InvalidToken, MultiFernet

from scraper0.config import REPO_ROOT, get_settings


class CryptoError(RuntimeError):
    pass


@lru_cache
def _keys() -> tuple[Fernet, Fernet | None]:
    """(current, previous). Encrypt with current; decrypt with either (SCRAPER0_SECRET_KEY_PREVIOUS is set only
    while a rotation is in progress — see docs/deploy.md, "Rotating SCRAPER0_SECRET_KEY")."""
    s = get_settings()
    previous = None
    if s.secret_key_previous is not None:
        previous = _load(s.secret_key_previous.get_secret_value(), "SCRAPER0_SECRET_KEY_PREVIOUS")
    if s.secret_key is not None:
        return _load(s.secret_key.get_secret_value(), "SCRAPER0_SECRET_KEY"), previous
    if s.env not in ("local", "test"):
        raise CryptoError("SCRAPER0_SECRET_KEY is required outside local/test (Fernet key: "
                          "python -c 'from cryptography.fernet import Fernet;print(Fernet.generate_key().decode())')")
    # local convenience: a key file next to the local SQLite database
    path = REPO_ROOT / "data" / ".secret_key"
    path.parent.mkdir(parents=True, exist_ok=True)
    if not path.exists():
        path.write_bytes(Fernet.generate_key())
        path.chmod(0o600)
    return Fernet(path.read_bytes().strip()), previous


def _load(key: str, name: str) -> Fernet:
    try:
        return Fernet(key.strip().encode())
    except (ValueError, TypeError):
        raise CryptoError(f"{name} is not a valid Fernet key") from None   # never echo the value


@lru_cache
def _fernet() -> MultiFernet:
    current, previous = _keys()
    return MultiFernet([current, previous] if previous is not None else [current])


@lru_cache
def derived_fernet(label: str) -> Fernet:
    """A Fernet key for one purpose only (e.g. the short-lived sign-in cookie), derived from the current
    SCRAPER0_SECRET_KEY, so values sealed with it can never be confused with data encrypted at rest."""
    current, _ = _keys()
    material = current._signing_key + current._encryption_key
    return Fernet(base64.urlsafe_b64encode(hmac.new(material, label.encode(), hashlib.sha256).digest()))


def has_previous_key() -> bool:
    return _keys()[1] is not None


def reset_keys() -> None:
    """Forget the cached keys (after the settings change: tests, the re-encryption CLI)."""
    _keys.cache_clear()
    _fernet.cache_clear()
    derived_fernet.cache_clear()


def encrypt(plain: str) -> str:
    return _fernet().encrypt(plain.encode()).decode()


def decrypt(token: str) -> str:
    try:
        return _fernet().decrypt(token.encode()).decode()
    except InvalidToken as e:
        raise CryptoError("cannot decrypt: wrong SCRAPER0_SECRET_KEY?") from e


def reencrypt(token: str) -> str | None:
    """`token` encrypted with the current key: None when it already is (nothing to write).
    Raises CryptoError when neither the current nor the previous key decrypts it."""
    current, _ = _keys()
    try:
        current.decrypt(token.encode())
        return None
    except InvalidToken:
        pass
    return encrypt(decrypt(token))


def sha256(value: str) -> str:
    return hashlib.sha256(value.encode()).hexdigest()


def token(nbytes: int = 32) -> str:
    return secrets.token_urlsafe(nbytes)


def hint(secret: str) -> str:
    return "…" + secret[-4:] if len(secret) >= 8 else "…"
