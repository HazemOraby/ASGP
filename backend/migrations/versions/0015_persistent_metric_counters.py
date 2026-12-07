"""Persist operational metric counters across workers and restarts (ASGP-80)."""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0015_persistent_metric_counters"
down_revision: str | None = "0014_approval_backups"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "metric_counters",
        sa.Column("name", sa.String(length=120), primary_key=True),
        sa.Column("value", sa.BigInteger(), nullable=False, server_default="0"),
    )


def downgrade() -> None:
    op.drop_table("metric_counters")
