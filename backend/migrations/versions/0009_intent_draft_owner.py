"""ASGP-54: every intent draft has an owner, the human who must confirm it.

Legacy rows fail closed. Drafts created before this migration keep ``owner`` NULL, which no
caller ever matches, so every key gets 404 on them. Every *pending* legacy draft is also marked
expired here, so it can never be confirmed into a session by anyone.

The downgrade drops the column; drafts expired by this migration stay expired.
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0009_draft_owner"
down_revision: str | None = "0008_owner_policies"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column("intent_drafts", sa.Column("owner", sa.String(120), nullable=True))
    op.create_index("ix_intent_drafts_owner", "intent_drafts", ["owner"])
    drafts = sa.table("intent_drafts", sa.column("owner"), sa.column("status"))
    op.execute(
        drafts.update()
        .where(drafts.c.owner.is_(None), drafts.c.status == "pending")
        .values(status="expired")
    )


def downgrade() -> None:
    op.drop_index("ix_intent_drafts_owner", table_name="intent_drafts")
    op.drop_column("intent_drafts", "owner")
