"""Local runners (spec/local-runner.md): browser jobs on a person's own machine.

- new table `runners`: one installed agent per (tenant, person); only hashes of its pairing code and token;
- `jobs` gains runner_user_id (set = a local job), runner_id, claim_deadline_at and error_code, all NULL for
  existing rows and for cloud jobs, and the index ix_jobs_runner_queue the claim query uses;
- `site_actions` gains run_on (`cloud` | `local`); every existing action is `cloud`.

Revision ID: 0009
Revises: 0008
"""
import sqlalchemy as sa
from alembic import op

revision = '0009'
down_revision = '0008'
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table('runners',
    sa.Column('id', sa.String(length=32), nullable=False),
    sa.Column('tenant_id', sa.String(length=32), nullable=False),
    sa.Column('user_id', sa.String(length=32), nullable=False),
    sa.Column('name', sa.String(length=100), nullable=False),
    sa.Column('pairing_code_hash', sa.String(length=64), nullable=True),
    sa.Column('pairing_expires_at', sa.DateTime(timezone=True), nullable=True),
    sa.Column('token_hash', sa.String(length=64), nullable=True),
    sa.Column('token_prefix', sa.String(length=16), nullable=True),
    sa.Column('platform', sa.String(length=64), nullable=False),
    sa.Column('agent_version', sa.String(length=32), nullable=False),
    sa.Column('sessions', sa.JSON(), nullable=False),
    sa.Column('created_at', sa.DateTime(timezone=True), nullable=False),
    sa.Column('paired_at', sa.DateTime(timezone=True), nullable=True),
    sa.Column('last_seen_at', sa.DateTime(timezone=True), nullable=True),
    sa.Column('revoked_at', sa.DateTime(timezone=True), nullable=True),
    sa.ForeignKeyConstraint(['tenant_id'], ['tenants.id'], ondelete='CASCADE'),
    sa.ForeignKeyConstraint(['user_id'], ['users.id'], ondelete='CASCADE'),
    sa.PrimaryKeyConstraint('id'),
    sa.UniqueConstraint('pairing_code_hash'),
    sa.UniqueConstraint('token_hash')
    )
    with op.batch_alter_table('runners', schema=None) as batch_op:
        batch_op.create_index(batch_op.f('ix_runners_tenant_id'), ['tenant_id'], unique=False)
        batch_op.create_index(batch_op.f('ix_runners_user_id'), ['user_id'], unique=False)

    with op.batch_alter_table('jobs', schema=None) as batch_op:
        batch_op.add_column(sa.Column('runner_user_id', sa.String(length=32), nullable=True))
        batch_op.add_column(sa.Column('runner_id', sa.String(length=32), nullable=True))
        batch_op.add_column(sa.Column('claim_deadline_at', sa.DateTime(timezone=True), nullable=True))
        batch_op.add_column(sa.Column('error_code', sa.String(length=64), nullable=True))
        batch_op.create_index('ix_jobs_runner_queue', ['runner_user_id', 'status'], unique=False)

    with op.batch_alter_table('site_actions', schema=None) as batch_op:
        batch_op.add_column(sa.Column('run_on', sa.String(length=8), server_default='cloud', nullable=False))


def downgrade() -> None:
    with op.batch_alter_table('site_actions', schema=None) as batch_op:
        batch_op.drop_column('run_on')

    with op.batch_alter_table('jobs', schema=None) as batch_op:
        batch_op.drop_index('ix_jobs_runner_queue')
        batch_op.drop_column('error_code')
        batch_op.drop_column('claim_deadline_at')
        batch_op.drop_column('runner_id')
        batch_op.drop_column('runner_user_id')

    with op.batch_alter_table('runners', schema=None) as batch_op:
        batch_op.drop_index(batch_op.f('ix_runners_user_id'))
        batch_op.drop_index(batch_op.f('ix_runners_tenant_id'))
    op.drop_table('runners')
