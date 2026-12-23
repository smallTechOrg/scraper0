"""Drop users.password_hash: sign-in is Google via Zer0 only, and 0003 already cleared every hash (agent standard,
SMA-176 / SMA-121: no password columns). No other table or column changes.

Revision ID: 0005
Revises: 0004
"""
import sqlalchemy as sa
from alembic import op

revision = '0005'
down_revision = '0004'
branch_labels = None
depends_on = None


def upgrade() -> None:
    with op.batch_alter_table('users', schema=None) as batch_op:
        batch_op.drop_column('password_hash')


def downgrade() -> None:
    # The column comes back empty (it held only NULLs since 0003).
    with op.batch_alter_table('users', schema=None) as batch_op:
        batch_op.add_column(sa.Column('password_hash', sa.String(length=255), nullable=True))
