"""Map a verified Zer0 sign-in (contract v1 part B) to a scraper0 user.

1. The user already linked to this Zer0 identity (``zer0_tenant``, ``zer0_sub``), else
2. the user with the same verified email (an existing person keeps their tenant memberships, API keys and jobs),
   which is then linked, else
3. a new user (Zer0 already decided this person may use scraper0). They see no tenant until a tenant admin or a
   platform admin adds them.

Roles come from Zer0 (the person's role for scraper0 in this deployment's Zer0 tenant), applied at every sign-in:

- ``admin``  -> scraper0 platform admin (every tenant, shared AI providers, access requests, usage);
- ``editor`` -> their scraper0 tenant memberships, with the tenant role (admin / member) kept in scraper0;
- ``viewer`` -> the same, read-only (the session refuses every change; api/deps.py);
- no role    -> refused.
"""
from __future__ import annotations

import structlog
from sqlalchemy import select

from scraper0.core.zer0 import Identity
from scraper0.db.models import User, now
from scraper0.services.auth import normalise_email

log = structlog.get_logger("scraper0.zer0_login")


class SignInRefused(Exception):
    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code, self.message = code, message


def user_for_identity(s, identity: Identity) -> User:
    role = identity.role
    if role is None:
        raise SignInRefused("no_access", "You don't have access to scraper0. Ask a Zer0 admin for a scraper0 role.")
    email = normalise_email(identity.email)
    if not email or "@" not in email or len(email) > 320 or identity.email_verified is False:
        raise SignInRefused("email", "Zer0 did not send a verified email address for you.")

    user = s.scalar(select(User).where(User.zer0_tenant == identity.tenant, User.zer0_sub == identity.sub))
    created = False
    if user is None:
        user = s.scalar(select(User).where(User.email == email))
        if user is not None and user.zer0_sub and (user.zer0_tenant, user.zer0_sub) != (identity.tenant, identity.sub):
            log.warning("zer0_link_conflict", user_id=user.id, sub=identity.sub, tenant=identity.tenant)
            raise SignInRefused("conflict", "Your email is linked to a different Zer0 account in scraper0. "
                                            "Ask a scraper0 platform admin.")
        if user is None:
            user = User(email=email, name=" ".join((identity.name or email.split("@", 1)[0]).split())[:200])
            s.add(user)
            created = True
    elif user.email != email and s.scalar(select(User).where(User.email == email)) is None:
        user.email = email      # their verified Zer0 address changed; their data stays with them

    user.zer0_tenant, user.zer0_sub = identity.tenant, identity.sub
    if identity.name and not user.name:
        user.name = identity.name[:200]
    user.is_platform_admin = role == "admin"
    user.last_login_at = now()
    s.flush()
    log.info("zer0_user_resolved", user_id=user.id, created=created, sub=identity.sub, tenant=identity.tenant, role=role)
    return user
