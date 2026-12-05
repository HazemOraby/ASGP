"""ASGP-74: bind a session to the agent API key that may use it.

``sessions.agent`` holds the name of that agent key. Sessions created from an agent's draft get
the drafting agent; a human creating a session directly may name one. NULL means the session is
not bound, as every session was before this migration, so existing sessions keep working.
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0010_session_agent"
down_revision: str | None = "0009_draft_owner"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column("sessions", sa.Column("agent", sa.String(120), nullable=True))


def downgrade() -> None:
    op.drop_column("sessions", "agent")
