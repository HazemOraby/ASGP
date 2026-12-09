"""ASGP-7: per-layer timings and the path of each decision.

``decisions.layer_timings_ms`` holds the five layer totals of the latency breakdown (t_crypto,
t_policy, t_tier1, t_tier2, t_audit_db) and ``decisions.path`` is ``fast`` (decided without the
LLM judge) or ``slow`` (judge consulted). Both are NULL on decisions made before this migration:
their audit write was never timed, so nothing is back-filled.
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0017_decision_layers"
down_revision: str | None = "0016_audit_prunes"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column("decisions", sa.Column("layer_timings_ms", sa.JSON(), nullable=True))
    op.add_column("decisions", sa.Column("path", sa.String(10), nullable=True))


def downgrade() -> None:
    op.drop_column("decisions", "path")
    op.drop_column("decisions", "layer_timings_ms")
