"""An Idempotency-Key on local reads (spec/local-runner.md P3.15): sending a read again never queues a second job.

- `jobs` gains idem_hash (NULL = sent without a key), unique per tenant. NULLs never collide, on SQLite or PostgreSQL.

Revision ID: 0012
Revises: 0011
"""
import sqlalchemy as sa
from alembic import op

revision = '0012'
down_revision = '0011'
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column('jobs', sa.Column('idem_hash', sa.String(length=64), nullable=True))
    op.create_index('uq_jobs_idem', 'jobs', ['tenant_id', 'idem_hash'], unique=True)


def downgrade() -> None:
    op.drop_index('uq_jobs_idem', table_name='jobs')
    op.drop_column('jobs', 'idem_hash')
