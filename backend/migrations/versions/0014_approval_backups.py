"""ASGP-85: a user may name one backup approver for the approvals of their sessions.

``approval_backups`` keeps every backup a user named: a row is active while ``revoked_at`` is
NULL, and revoking or replacing a backup sets it instead of deleting the row, so the history of
who could approve stays in the database.
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0014_approval_backups"
down_revision: str | None = "0013_agent_key_name"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "approval_backups",
        sa.Column("id", sa.String(36), primary_key=True),
        sa.Column("owner", sa.String(120), nullable=False),
        sa.Column("backup", sa.String(120), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("revoked_at", sa.DateTime(timezone=True), nullable=True),
    )
    op.create_index("ix_approval_backups_owner", "approval_backups", ["owner"])
    op.create_index("ix_approval_backups_backup", "approval_backups", ["backup"])


def downgrade() -> None:
    op.drop_index("ix_approval_backups_backup", table_name="approval_backups")
    op.drop_index("ix_approval_backups_owner", table_name="approval_backups")
    op.drop_table("approval_backups")
