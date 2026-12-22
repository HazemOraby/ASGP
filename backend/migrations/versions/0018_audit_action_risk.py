"""ASGP-96: the call's own risk score on each audit event.

``audit_events.action_risk`` is the score of the call itself (tool sensitivity plus signals), the
number a ``RISK_THRESHOLD_*`` decision is about; ``risk_before``/``risk_after`` are the session's.
It is part of the entry hash when present. Events written before this migration have NULL here and
their hashes, computed without it, still verify: nothing is back-filled.
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0018_audit_action_risk"
down_revision: str | None = "0017_decision_layers"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column("audit_events", sa.Column("action_risk", sa.Integer(), nullable=True))


def downgrade() -> None:
    op.drop_column("audit_events", "action_risk")
