"""Design v4: session owner, per-user policies with expiry, pre-approvable tools.

Legacy rows fail closed. Existing sessions keep ``owner`` NULL, which no caller ever matches, so
no API key can list, read or act on them. Every *active* unowned session is also revoked here:
otherwise an agent holding an old intent token could keep calling tools in a session that no
human can see, approve or revoke. Existing policies keep ``owner`` NULL, which means global.

The downgrade drops the columns; sessions revoked by this migration stay revoked.
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0008_owner_policies"
down_revision: str | None = "0007_intents"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

LEGACY_REASON = "LEGACY_UNOWNED_SESSION"


def upgrade() -> None:
    op.add_column("sessions", sa.Column("owner", sa.String(120), nullable=True))
    op.create_index("ix_sessions_owner", "sessions", ["owner"])
    op.add_column("policies", sa.Column("owner", sa.String(120), nullable=True))
    op.add_column(
        "policies", sa.Column("expires_at", sa.DateTime(timezone=True), nullable=True)
    )
    op.add_column(
        "tools",
        sa.Column("preapprovable", sa.Boolean(), nullable=False, server_default=sa.false()),
    )
    sessions = sa.table(
        "sessions", sa.column("owner"), sa.column("status"), sa.column("status_reason")
    )
    op.execute(
        sessions.update()
        .where(sessions.c.owner.is_(None), sessions.c.status == "active")
        .values(status="revoked", status_reason=LEGACY_REASON)
    )


def downgrade() -> None:
    op.drop_column("tools", "preapprovable")
    op.drop_column("policies", "expires_at")
    op.drop_column("policies", "owner")
    op.drop_index("ix_sessions_owner", table_name="sessions")
    op.drop_column("sessions", "owner")
