"""Revocable browser sessions (ASGP-61)."""

import sqlalchemy as sa
from alembic import op

revision = "0012_browser_sessions"
down_revision = "0011_load_indexes"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        "browser_sessions",
        sa.Column("id", sa.String(64), primary_key=True),
        sa.Column("key_digest", sa.String(64), nullable=False),
        sa.Column("principal_name", sa.String(120), nullable=False),
        sa.Column("principal_role", sa.String(20), nullable=False),
        sa.Column("expires_at", sa.Integer(), nullable=False),
    )
    op.create_index("ix_browser_sessions_expires_at", "browser_sessions", ["expires_at"])


def downgrade():
    op.drop_table("browser_sessions")
