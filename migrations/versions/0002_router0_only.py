"""router0 only: AI providers that already call router0 become kind=router0; every other provider is disabled.

Groq, Anthropic and other OpenAI-compatible endpoints are no longer supported: every LLM call goes through router0.
Disabled rows (and their encrypted keys) are kept, never used.

Revision ID: 0002
Revises: 0001
"""
from alembic import op

revision = '0002'
down_revision = '0001'
branch_labels = None
depends_on = None

ROUTER0_URL = "https://api.router0.smalltech.in%"


def upgrade() -> None:
    op.execute(
        "UPDATE ai_providers SET kind = 'router0', base_url = NULL "
        f"WHERE kind = 'router0' OR (kind = 'openai_compat' AND base_url LIKE '{ROUTER0_URL}')"
    )
    op.execute("UPDATE ai_providers SET enabled = false, is_default = false WHERE kind <> 'router0'")


def downgrade() -> None:
    op.execute(
        "UPDATE ai_providers SET kind = 'openai_compat', base_url = 'https://api.router0.smalltech.in/v1' "
        "WHERE kind = 'router0'"
    )
