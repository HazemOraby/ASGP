"""ASGP-72: indexes the load test showed missing.

Every verify reads the session's latest actions (``recent_activity``, ``recent_calls``) and
counts its BLOCK decisions (``count_blocks``). Without these indexes PostgreSQL read the whole
``decisions`` table for each of them, so a verify got slower as the database grew.
"""

from collections.abc import Sequence

from alembic import op

revision: str = "0011_load_indexes"
down_revision: str | None = "0010_session_agent"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_index("ix_actions_session_created", "actions", ["session_id", "created_at"])
    op.create_index("ix_decisions_outcome", "decisions", ["outcome"])


def downgrade() -> None:
    op.drop_index("ix_decisions_outcome", table_name="decisions")
    op.drop_index("ix_actions_session_created", table_name="actions")
