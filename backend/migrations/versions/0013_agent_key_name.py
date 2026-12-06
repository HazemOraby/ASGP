"""ASGP-76: tie a signing identity (Ed25519 key) to the agent API key that may use it.

``agents.key_name`` holds the name of that agent API key. Identities registered before this
migration have none; with authentication on, their signed requests are refused
(``SIGNER_NOT_BOUND``) until an administrator registers the key again with ``key_name``.
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0013_agent_key_name"
down_revision: str | None = "0012_browser_sessions"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column("agents", sa.Column("key_name", sa.String(120), nullable=True))


def downgrade() -> None:
    op.drop_column("agents", "key_name")
