from datetime import UTC, datetime
from typing import Any

from sqlalchemy import (
    JSON,
    BigInteger,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    String,
    Text,
    TypeDecorator,
    UniqueConstraint,
)
from sqlalchemy.engine import Dialect
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column


class UTCDateTime(TypeDecorator[datetime]):
    """A timezone-aware ``DateTime`` that always reads back as UTC-aware (ASGP-88).

    SQLite drops ``tzinfo``, so a ``DateTime(timezone=True)`` value stored as UTC comes back
    naive; the API then serialises it without an offset and the dashboard reads it as local
    time, shifting every timestamp by the host's UTC offset. This attaches UTC on load (and
    normalises any aware value to UTC), so what the API serialises always carries an offset.
    PostgreSQL already returns aware values, so its behaviour is unchanged.
    """

    impl = DateTime(timezone=True)
    cache_ok = True

    def process_bind_param(self, value: datetime | None, dialect: Dialect) -> datetime | None:
        if value is not None and value.tzinfo is not None:
            return value.astimezone(UTC)
        return value

    def process_result_value(self, value: datetime | None, dialect: Dialect) -> datetime | None:
        if value is None:
            return None
        return value.replace(tzinfo=UTC) if value.tzinfo is None else value.astimezone(UTC)


class Base(DeclarativeBase):
    pass


class SessionRecord(Base):
    __tablename__ = "sessions"

    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    status: Mapped[str] = mapped_column(String(20), nullable=False, index=True)
    created_at: Mapped[datetime] = mapped_column(UTCDateTime, nullable=False)
    risk_score: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    status_reason: Mapped[str | None] = mapped_column(String(120), nullable=True)
    requires_intent_token: Mapped[bool] = mapped_column(nullable=False, default=False)
    # Principal name of the user who created the session or confirmed its draft. NULL = no owner:
    # no caller matches it (legacy rows fail closed).
    owner: Mapped[str | None] = mapped_column(String(120), nullable=True, index=True)
    # Name of the agent API key bound to the session (ASGP-74). NULL = not bound: any agent key.
    agent: Mapped[str | None] = mapped_column(String(120), nullable=True)


class IntentAnchorRecord(Base):
    __tablename__ = "intent_anchors"
    __table_args__ = (UniqueConstraint("session_id", "version"),)

    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    session_id: Mapped[str] = mapped_column(
        ForeignKey("sessions.id", ondelete="CASCADE"), nullable=False, index=True
    )
    version: Mapped[int] = mapped_column(Integer, nullable=False)
    intent: Mapped[str] = mapped_column(Text, nullable=False)
    allowed_tools: Mapped[list[str]] = mapped_column(JSON, nullable=False)
    forbidden_tools: Mapped[list[str]] = mapped_column(JSON, nullable=False)
    allowed_paths: Mapped[list[str]] = mapped_column(JSON, nullable=False)
    allowed_destinations: Mapped[list[str]] = mapped_column(JSON, nullable=False)
    created_at: Mapped[datetime] = mapped_column(UTCDateTime, nullable=False)
    canonical_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    confirmed_by: Mapped[str | None] = mapped_column(String(120), nullable=True)


class ToolRecord(Base):
    __tablename__ = "tools"

    name: Mapped[str] = mapped_column(String(120), primary_key=True)
    description: Mapped[str] = mapped_column(String(500), nullable=False, default="")
    sensitivity: Mapped[str] = mapped_column(String(20), nullable=False, default="low")
    requires_signature: Mapped[bool] = mapped_column(nullable=False, default=False)
    category: Mapped[str] = mapped_column(String(20), nullable=False, default="other")
    path_parameters: Mapped[list[str] | None] = mapped_column(JSON, nullable=True)
    destination_parameters: Mapped[list[str] | None] = mapped_column(JSON, nullable=True)
    preapprovable: Mapped[bool] = mapped_column(nullable=False, default=False)


class AgentRecord(Base):
    __tablename__ = "agents"

    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    name: Mapped[str] = mapped_column(String(120), nullable=False)
    public_key: Mapped[str] = mapped_column(String(100), nullable=False)
    # Name of the agent API key that may sign with this identity (ASGP-76). NULL = registered
    # before migration 0013: refused while authentication is on.
    key_name: Mapped[str | None] = mapped_column(String(120), nullable=True)
    status: Mapped[str] = mapped_column(String(20), nullable=False, index=True)
    last_sequence: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    created_at: Mapped[datetime] = mapped_column(UTCDateTime, nullable=False)


class NonceRecord(Base):
    __tablename__ = "request_nonces"
    __table_args__ = (UniqueConstraint("agent_id", "nonce"),)

    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    agent_id: Mapped[str] = mapped_column(
        ForeignKey("agents.id", ondelete="CASCADE"), nullable=False, index=True
    )
    nonce: Mapped[str] = mapped_column(String(120), nullable=False)
    action_id: Mapped[str] = mapped_column(String(36), nullable=False)
    expires_at: Mapped[datetime] = mapped_column(UTCDateTime, nullable=False)


class PolicyRecord(Base):
    __tablename__ = "policies"

    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    name: Mapped[str] = mapped_column(String(120), unique=True, nullable=False)
    enabled: Mapped[bool] = mapped_column(nullable=False, default=True)
    document: Mapped[dict[str, Any]] = mapped_column(JSON, nullable=False)
    # NULL = global policy (administrator). Otherwise the principal name of the owning user.
    owner: Mapped[str | None] = mapped_column(String(120), nullable=True)
    expires_at: Mapped[datetime | None] = mapped_column(UTCDateTime, nullable=True)


class ActionRecord(Base):
    __tablename__ = "actions"
    # A session's latest actions, newest first (recent_activity, recent_calls): ASGP-72.
    __table_args__ = (Index("ix_actions_session_created", "session_id", "created_at"),)

    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    session_id: Mapped[str] = mapped_column(String(36), nullable=False, index=True)
    tool_name: Mapped[str] = mapped_column(String(120), nullable=False)
    safe_parameters: Mapped[dict[str, Any]] = mapped_column(JSON, nullable=False)
    created_at: Mapped[datetime] = mapped_column(UTCDateTime, nullable=False)
    intent_anchor_version: Mapped[int | None] = mapped_column(Integer, nullable=True)
    intent_anchor_hash: Mapped[str | None] = mapped_column(String(64), nullable=True)
    actor: Mapped[str | None] = mapped_column(String(120), nullable=True)


class DecisionRecord(Base):
    __tablename__ = "decisions"

    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    action_id: Mapped[str] = mapped_column(
        ForeignKey("actions.id", ondelete="CASCADE"), unique=True, nullable=False
    )
    # count_blocks looks up a session's BLOCK decisions on every verify (ASGP-72).
    outcome: Mapped[str] = mapped_column(String(20), nullable=False, index=True)
    reason_codes: Mapped[list[str]] = mapped_column(JSON, nullable=False)
    risk_before: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    risk_delta: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    risk_after: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    approval_id: Mapped[str | None] = mapped_column(String(36), nullable=True)
    intent_alignment: Mapped[float | None] = mapped_column(nullable=True)
    stage_timings_ms: Mapped[dict[str, float]] = mapped_column(JSON, nullable=False, default=dict)
    total_latency_ms: Mapped[float] = mapped_column(nullable=False, default=0)
    # ASGP-7: the five layer totals (t_crypto, t_policy, t_tier1, t_tier2, t_audit_db) and
    # whether the judge was consulted ("fast" / "slow"). NULL on decisions made before 0017.
    layer_timings_ms: Mapped[dict[str, float] | None] = mapped_column(JSON, nullable=True)
    path: Mapped[str | None] = mapped_column(String(10), nullable=True)
    created_at: Mapped[datetime] = mapped_column(UTCDateTime, nullable=False)
    action_risk: Mapped[int | None] = mapped_column(Integer, nullable=True)
    decided_by: Mapped[str | None] = mapped_column(String(40), nullable=True)


class AuditRecord(Base):
    __tablename__ = "audit_events"
    __table_args__ = (UniqueConstraint("session_id", "sequence"),)

    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    action_id: Mapped[str] = mapped_column(String(36), nullable=False, index=True)
    session_id: Mapped[str] = mapped_column(String(36), nullable=False, index=True)
    tool_name: Mapped[str] = mapped_column(String(120), nullable=False)
    safe_parameters: Mapped[dict[str, Any]] = mapped_column(JSON, nullable=False)
    outcome: Mapped[str] = mapped_column(String(20), nullable=False)
    reason_codes: Mapped[list[str]] = mapped_column(JSON, nullable=False)
    sequence: Mapped[int] = mapped_column(Integer, nullable=False)
    previous_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    entry_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    risk_before: Mapped[int] = mapped_column(Integer, nullable=False)
    risk_after: Mapped[int] = mapped_column(Integer, nullable=False)
    finding_codes: Mapped[list[str]] = mapped_column(JSON, nullable=False)
    stage_timings_ms: Mapped[dict[str, float]] = mapped_column(JSON, nullable=False)
    created_at: Mapped[datetime] = mapped_column(UTCDateTime, nullable=False)
    intent_anchor_hash: Mapped[str | None] = mapped_column(String(64), nullable=True)
    decided_by: Mapped[str | None] = mapped_column(String(40), nullable=True)
    actor: Mapped[str | None] = mapped_column(String(120), nullable=True)
    # The call's own score (ASGP-96); NULL on events written before migration 0018.
    action_risk: Mapped[int | None] = mapped_column(Integer, nullable=True)


class AuditHeadRecord(Base):
    __tablename__ = "audit_heads"

    session_id: Mapped[str] = mapped_column(String(36), primary_key=True)
    last_sequence: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    last_hash: Mapped[str] = mapped_column(String(64), nullable=False, default="0" * 64)
    event_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0)


class AuditPruneRecord(Base):
    """Signed retention record (ASGP-86): events 1..through_sequence were removed."""

    __tablename__ = "audit_prunes"

    session_id: Mapped[str] = mapped_column(String(36), primary_key=True)
    through_sequence: Mapped[int] = mapped_column(Integer, nullable=False)
    last_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    event_count: Mapped[int] = mapped_column(Integer, nullable=False)
    # The signed UTC text, kept as signed so the signature checks byte for byte.
    pruned_at: Mapped[str] = mapped_column(String(40), nullable=False)
    public_key: Mapped[str] = mapped_column(String(100), nullable=False)
    signature: Mapped[str] = mapped_column(String(200), nullable=False)


class MetricCounterRecord(Base):
    """Durable process-independent counters used by operational metrics."""

    __tablename__ = "metric_counters"

    name: Mapped[str] = mapped_column(String(120), primary_key=True)
    value: Mapped[int] = mapped_column(BigInteger, nullable=False, default=0)


class SecurityFindingRecord(Base):
    __tablename__ = "security_findings"

    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    # NULL for a quarantined tool output, which is not a tool call (ASGP-98, migration 0019).
    action_id: Mapped[str | None] = mapped_column(String(36), nullable=True, index=True)
    session_id: Mapped[str] = mapped_column(String(36), nullable=False, index=True)
    kind: Mapped[str] = mapped_column(String(40), nullable=False)
    code: Mapped[str] = mapped_column(String(100), nullable=False)
    severity: Mapped[str] = mapped_column(String(20), nullable=False)
    confidence: Mapped[float] = mapped_column(nullable=False)
    evidence: Mapped[str] = mapped_column(String(500), nullable=False)
    risk_delta: Mapped[int] = mapped_column(Integer, nullable=False)
    created_at: Mapped[datetime] = mapped_column(UTCDateTime, nullable=False)
    # Where quarantined content came from, e.g. ``tool:read_email`` (ASGP-98).
    source: Mapped[str | None] = mapped_column(String(200), nullable=True)


class RiskChangeRecord(Base):
    __tablename__ = "risk_changes"

    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    action_id: Mapped[str] = mapped_column(String(36), nullable=False, index=True)
    session_id: Mapped[str] = mapped_column(String(36), nullable=False, index=True)
    previous_score: Mapped[int] = mapped_column(Integer, nullable=False)
    delta: Mapped[int] = mapped_column(Integer, nullable=False)
    new_score: Mapped[int] = mapped_column(Integer, nullable=False)
    reason: Mapped[str] = mapped_column(String(200), nullable=False)
    created_at: Mapped[datetime] = mapped_column(UTCDateTime, nullable=False)


class ApprovalRecord(Base):
    __tablename__ = "approvals"
    # Matches migration 0002: a unique constraint plus a separate (non-unique) index. The
    # constraint is named as PostgreSQL names it so `alembic check` sees no difference.
    __table_args__ = (UniqueConstraint("action_id", name="approvals_action_id_key"),)

    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    action_id: Mapped[str] = mapped_column(String(36), nullable=False, index=True)
    session_id: Mapped[str] = mapped_column(String(36), nullable=False, index=True)
    tool_name: Mapped[str] = mapped_column(String(120), nullable=False)
    action_digest: Mapped[str] = mapped_column(String(64), nullable=False)
    status: Mapped[str] = mapped_column(String(20), nullable=False, index=True)
    expires_at: Mapped[datetime] = mapped_column(UTCDateTime, nullable=False)
    created_at: Mapped[datetime] = mapped_column(UTCDateTime, nullable=False)
    resolved_at: Mapped[datetime | None] = mapped_column(UTCDateTime, nullable=True)
    resolved_by: Mapped[str | None] = mapped_column(String(120), nullable=True)
    reason_codes: Mapped[list[str] | None] = mapped_column(JSON, nullable=True)


class ApprovalBackupRecord(Base):
    """A backup approver a user named (ASGP-85). Active while ``revoked_at`` is NULL."""

    __tablename__ = "approval_backups"

    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    owner: Mapped[str] = mapped_column(String(120), nullable=False, index=True)
    backup: Mapped[str] = mapped_column(String(120), nullable=False, index=True)
    created_at: Mapped[datetime] = mapped_column(UTCDateTime, nullable=False)
    revoked_at: Mapped[datetime | None] = mapped_column(UTCDateTime, nullable=True)


class IntentDraftRecord(Base):
    __tablename__ = "intent_drafts"

    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    intent: Mapped[str] = mapped_column(Text, nullable=False)
    status: Mapped[str] = mapped_column(String(20), nullable=False, index=True)
    proposal: Mapped[dict[str, Any]] = mapped_column(JSON, nullable=False)
    drafted_by: Mapped[str] = mapped_column(String(120), nullable=False)
    created_by: Mapped[str] = mapped_column(String(120), nullable=False)
    # The human who must confirm the draft. NULL only for drafts created before ASGP-54, which no
    # caller matches (every key gets 404).
    owner: Mapped[str | None] = mapped_column(String(120), nullable=True, index=True)
    created_at: Mapped[datetime] = mapped_column(UTCDateTime, nullable=False)
    expires_at: Mapped[datetime] = mapped_column(UTCDateTime, nullable=False)
    session_id: Mapped[str | None] = mapped_column(String(36), nullable=True)
    resolved_by: Mapped[str | None] = mapped_column(String(120), nullable=True)
    resolved_at: Mapped[datetime | None] = mapped_column(UTCDateTime, nullable=True)


class BrowserSessionRecord(Base):
    __tablename__ = "browser_sessions"
    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    key_digest: Mapped[str] = mapped_column(String(64), nullable=False)
    principal_name: Mapped[str] = mapped_column(String(120), nullable=False)
    principal_role: Mapped[str] = mapped_column(String(20), nullable=False)
    expires_at: Mapped[int] = mapped_column(Integer, nullable=False, index=True)
