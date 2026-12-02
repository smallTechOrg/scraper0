"""Sign in with Google via Zer0 only: users link to a Zer0 identity, passwords and invite links go.

- users: zer0_tenant + zer0_sub (unique pair, set at the first Zer0 sign-in; until then the verified email matches);
  password_hash becomes nullable and every stored hash is cleared (there is no password login any more).
- sessions: zer0_role (the person's scraper0 role in Zer0 when the session started); every existing session ends,
  so everyone signs in again through Zer0.
- Pending, unexpired invites become memberships (the person's user row is created when missing), so the invited
  person gets in at their first Zer0 sign-in. Invite rows are kept (marked accepted).

Tenants, memberships, AI providers, API keys and jobs are untouched.

Revision ID: 0003
Revises: 0002
"""
import uuid
from datetime import datetime, timezone

import sqlalchemy as sa
from alembic import op

revision = '0003'
down_revision = '0002'
branch_labels = None
depends_on = None


def _aware(dt):
    if dt is None:
        return None
    if isinstance(dt, str):
        dt = datetime.fromisoformat(dt)
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def upgrade() -> None:
    with op.batch_alter_table('users', schema=None) as batch_op:
        batch_op.add_column(sa.Column('zer0_tenant', sa.String(length=64), nullable=True))
        batch_op.add_column(sa.Column('zer0_sub', sa.String(length=128), nullable=True))
        batch_op.alter_column('password_hash', existing_type=sa.String(length=255), nullable=True)
        batch_op.create_unique_constraint('uq_users_zer0_identity', ['zer0_tenant', 'zer0_sub'])
    with op.batch_alter_table('sessions', schema=None) as batch_op:
        batch_op.add_column(sa.Column('zer0_role', sa.String(length=16), nullable=True))

    conn = op.get_bind()
    conn.execute(sa.text("UPDATE users SET password_hash = NULL"))
    conn.execute(sa.text("DELETE FROM sessions"))

    now = datetime.now(timezone.utc)
    pending = conn.execute(sa.text(
        "SELECT id, email, tenant_id, role, expires_at FROM invites WHERE accepted_at IS NULL")).fetchall()
    for inv_id, email, tenant_id, role, expires_at in pending:
        if _aware(expires_at) < now:
            continue
        email = email.strip().lower()
        user_id = conn.execute(sa.text("SELECT id FROM users WHERE email = :e"), {"e": email}).scalar()
        if user_id is None:
            user_id = uuid.uuid4().hex
            conn.execute(sa.text(
                "INSERT INTO users (id, email, name, is_platform_admin, created_at) "
                "VALUES (:id, :e, '', :f, :now)"), {"id": user_id, "e": email, "f": False, "now": now})
        exists = conn.execute(sa.text("SELECT 1 FROM memberships WHERE user_id = :u AND tenant_id = :t"),
                              {"u": user_id, "t": tenant_id}).scalar()
        if not exists:
            conn.execute(sa.text("INSERT INTO memberships (user_id, tenant_id, role) VALUES (:u, :t, :r)"),
                         {"u": user_id, "t": tenant_id, "r": role if role in ("admin", "member") else "member"})
        conn.execute(sa.text("UPDATE invites SET accepted_at = :now WHERE id = :id"), {"now": now, "id": inv_id})


def downgrade() -> None:
    # Hashes cleared by the upgrade cannot come back: the users table keeps a nullable password_hash.
    with op.batch_alter_table('sessions', schema=None) as batch_op:
        batch_op.drop_column('zer0_role')
    with op.batch_alter_table('users', schema=None) as batch_op:
        batch_op.drop_constraint('uq_users_zer0_identity', type_='unique')
        batch_op.drop_column('zer0_sub')
        batch_op.drop_column('zer0_tenant')
