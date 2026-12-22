"""ASGP-98: quarantined tool outputs are recorded as session findings.

A content-ingress quarantine is not a tool call, so its findings have no ``action_id``: the column
becomes nullable and ``source`` names where the content came from (for example
``tool:read_email``). Findings never hold the content itself (their evidence omits it).
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0019_quarantine_findings"
down_revision: str | None = "0018_audit_action_risk"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    with op.batch_alter_table("security_findings") as batch:
        batch.alter_column("action_id", existing_type=sa.String(36), nullable=True)
        batch.add_column(sa.Column("source", sa.String(200), nullable=True))


def downgrade() -> None:
    op.execute("DELETE FROM security_findings WHERE action_id IS NULL")
    with op.batch_alter_table("security_findings") as batch:
        batch.drop_column("source")
        batch.alter_column("action_id", existing_type=sa.String(36), nullable=False)
