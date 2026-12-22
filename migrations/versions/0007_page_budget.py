"""Local runner Phase 3 (spec/local-runner.md P3.10): page budget, cool-downs and the error streak.

- `sites` gains pace_daily_page_loads (NULL = the built-in page loads per person per day of services/pacing.py);
- `runner_pacing` gains day_page_loads (page loads counted on `day`), cooldown_until / cooldown_kind (the pause
  after a LinkedIn safety stop or an error streak) and error_streak (consecutive site_http_error / job_timeout).

Revision ID: 0007
Revises: 0006
"""
import sqlalchemy as sa
from alembic import op

revision = '0007'
down_revision = '0006'
branch_labels = None
depends_on = None


def upgrade() -> None:
    with op.batch_alter_table('sites', schema=None) as batch_op:
        batch_op.add_column(sa.Column('pace_daily_page_loads', sa.Integer(), nullable=True))

    with op.batch_alter_table('runner_pacing', schema=None) as batch_op:
        batch_op.add_column(sa.Column('day_page_loads', sa.Integer(), server_default='0', nullable=False))
        batch_op.add_column(sa.Column('cooldown_until', sa.DateTime(timezone=True), nullable=True))
        batch_op.add_column(sa.Column('cooldown_kind', sa.String(length=32), nullable=True))
        batch_op.add_column(sa.Column('error_streak', sa.Integer(), server_default='0', nullable=False))


def downgrade() -> None:
    with op.batch_alter_table('runner_pacing', schema=None) as batch_op:
        batch_op.drop_column('error_streak')
        batch_op.drop_column('cooldown_kind')
        batch_op.drop_column('cooldown_until')
        batch_op.drop_column('day_page_loads')

    with op.batch_alter_table('sites', schema=None) as batch_op:
        batch_op.drop_column('pace_daily_page_loads')
