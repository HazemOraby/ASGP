"""ASGP-86: signed retention records for audit chains whose oldest events were removed.

One row per session: the remaining chain starts after ``through_sequence``, whose entry hash
was ``last_hash``; ``event_count`` events were removed. The row is signed with the audit
checkpoint key (kept outside the database), so it can't be forged to hide removed events.
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0016_audit_prunes"
down_revision: str | None = "0015_persistent_metric_counters"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "audit_prunes",
        sa.Column("session_id", sa.String(36), primary_key=True),
        sa.Column("through_sequence", sa.Integer(), nullable=False),
        sa.Column("last_hash", sa.String(64), nullable=False),
        sa.Column("event_count", sa.Integer(), nullable=False),
        sa.Column("pruned_at", sa.String(40), nullable=False),
        sa.Column("public_key", sa.String(100), nullable=False),
        sa.Column("signature", sa.String(200), nullable=False),
    )


def downgrade() -> None:
    op.drop_table("audit_prunes")
