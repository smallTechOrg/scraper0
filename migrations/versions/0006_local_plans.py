"""Local runner Phase 2 (spec/local-runner.md P2.6): local plans, sign-in state and pacing.

- `sites` gains run_on (`cloud` | `local`, the default for actions created later; every existing site is
  `cloud`), and pace_min_interval_s / pace_daily_cap (NULL = the built-in pacing of services/pacing.py);
- new table `runner_pacing`: one row per (person, site) with the last local job queued and the day's count.

Revision ID: 0006
Revises: 0005
"""
import sqlalchemy as sa
from alembic import op

revision = '0006'
down_revision = '0005'
branch_labels = None
depends_on = None


def upgrade() -> None:
    with op.batch_alter_table('sites', schema=None) as batch_op:
        batch_op.add_column(sa.Column('run_on', sa.String(length=8), server_default='cloud', nullable=False))
        batch_op.add_column(sa.Column('pace_min_interval_s', sa.Integer(), nullable=True))
        batch_op.add_column(sa.Column('pace_daily_cap', sa.Integer(), nullable=True))

    op.create_table('runner_pacing',
    sa.Column('user_id', sa.String(length=32), nullable=False),
    sa.Column('site_id', sa.String(length=255), nullable=False),
    sa.Column('last_job_at', sa.DateTime(timezone=True), nullable=True),
    sa.Column('day', sa.String(length=10), server_default='', nullable=False),
    sa.Column('day_count', sa.Integer(), server_default='0', nullable=False),
    sa.ForeignKeyConstraint(['site_id'], ['sites.site_id'], ondelete='CASCADE'),
    sa.ForeignKeyConstraint(['user_id'], ['users.id'], ondelete='CASCADE'),
    sa.PrimaryKeyConstraint('user_id', 'site_id')
    )


def downgrade() -> None:
    op.drop_table('runner_pacing')

    with op.batch_alter_table('sites', schema=None) as batch_op:
        batch_op.drop_column('pace_daily_cap')
        batch_op.drop_column('pace_min_interval_s')
        batch_op.drop_column('run_on')
