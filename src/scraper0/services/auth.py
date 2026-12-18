"""Dashboard sessions, tenant API keys and members. People sign in with Google via Zer0 only
(services/zer0_login.py); there are no passwords and no invite links."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone

from sqlalchemy import select

from scraper0.core.crypto import sha256, token
from scraper0.db.models import ApiKey, Membership, Session, Tenant, User, now

API_KEY_PREFIX = "s0_"
TENANT_ROLES = ("admin", "member")


def _aware(dt: datetime) -> datetime:
    # SQLite returns naive datetimes; everything we store is UTC
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def normalise_email(email: str) -> str:
    return (email or "").strip().lower()


# ------------------------------------------------------------------ sessions

def create_session(s, user: User, days: int, zer0_role: str | None = None) -> str:
    raw = token()
    s.add(Session(id=sha256(raw), user_id=user.id, expires_at=now() + timedelta(days=days), zer0_role=zer0_role))
    return raw


def session_for(s, raw: str | None) -> tuple[User, Session] | None:
    if not raw:
        return None
    sess = s.get(Session, sha256(raw))
    if sess is None or _aware(sess.expires_at) < now():
        return None
    u = s.get(User, sess.user_id)
    return (u, sess) if u else None


def session_user(s, raw: str | None) -> User | None:
    found = session_for(s, raw)
    return found[0] if found else None


def end_session(s, raw: str | None) -> None:
    if raw:
        sess = s.get(Session, sha256(raw))
        if sess:
            s.delete(sess)


# ------------------------------------------------------------------ API keys

def create_api_key(s, tenant_id: str, name: str) -> tuple[ApiKey, str]:
    raw = API_KEY_PREFIX + token(30)
    k = ApiKey(tenant_id=tenant_id, name=name[:100] or "key", prefix=raw[:10], key_hash=sha256(raw))
    s.add(k)
    s.flush()
    return k, raw


def api_key_lookup(s, raw: str | None) -> tuple[Tenant, ApiKey] | None:
    """The tenant and the key row of a valid, unrevoked API key (None otherwise)."""
    if not raw or not raw.startswith(API_KEY_PREFIX):
        return None
    k = s.scalar(select(ApiKey).where(ApiKey.key_hash == sha256(raw)))
    if k is None or k.revoked_at is not None:
        return None
    if k.last_used_at is None or _aware(k.last_used_at) < now() - timedelta(minutes=5):
        k.last_used_at = now()      # throttled write
    return s.get(Tenant, k.tenant_id), k


def api_key_tenant(s, raw: str | None) -> Tenant | None:
    found = api_key_lookup(s, raw)
    return found[0] if found else None


# ------------------------------------------------------------------ members

def add_member(s, tenant_id: str, email: str, role: str = "member") -> tuple[User, str]:
    """Adds the person with this email to the tenant (or changes their role there). A person scraper0 has not seen
    yet gets a user row now; it is linked to their Zer0 identity when they first sign in with that (verified) email.
    They also need a scraper0 role in Zer0 to sign in."""
    email = normalise_email(email)
    if "@" not in email or len(email) > 320:
        raise ValueError("a valid email is required")
    if role not in TENANT_ROLES:
        raise ValueError("role must be admin or member")
    user = s.scalar(select(User).where(User.email == email))
    if user is None:
        user = User(email=email, name="", is_platform_admin=False)
        s.add(user)
        s.flush()
    m = s.get(Membership, (user.id, tenant_id))
    if m is None:
        s.add(Membership(user_id=user.id, tenant_id=tenant_id, role=role))
    else:
        m.role = role
    s.flush()
    return user, role


def memberships(s, user: User) -> list[tuple[Tenant, str]]:
    rows = s.execute(select(Tenant, Membership.role).join(Membership, Membership.tenant_id == Tenant.id)
                     .where(Membership.user_id == user.id).order_by(Tenant.name)).all()
    return [(t, r) for t, r in rows]
