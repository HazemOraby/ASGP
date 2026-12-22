import logging
import math
from collections.abc import Iterator, Sequence
from contextlib import contextmanager
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import UUID, uuid4

from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey, Ed25519PublicKey
from sqlalchemy import and_, delete, func, or_, select
from sqlalchemy.exc import IntegrityError

from app.core.audit_export import (
    EXPORT_FORMAT,
    EXPORT_VERSION,
    GENESIS_HASH,
    PRUNE_VERSION,
    chain_problems,
    prune_problems,
    sign_prune,
    utc_text,
)
from app.core.canonical import audit_entry_hash, intent_anchor_digest
from app.core.metric_counters import MetricCounterStore
from app.db.models import (
    ActionRecord,
    AgentRecord,
    ApprovalBackupRecord,
    ApprovalRecord,
    AuditHeadRecord,
    AuditPruneRecord,
    AuditRecord,
    DecisionRecord,
    IntentAnchorRecord,
    IntentDraftRecord,
    NonceRecord,
    PolicyRecord,
    RiskChangeRecord,
    SecurityFindingRecord,
    SessionRecord,
    ToolRecord,
)
from app.db.session import Database
from app.domain.actions import ActionRequest
from app.domain.agents import AgentCreate, AgentIdentity, AgentStatus
from app.domain.approvals import (
    Approval,
    ApprovalBackup,
    ApprovalResolution,
    ApprovalStatus,
)
from app.domain.audit import AuditEvent, AuditVerification
from app.domain.decisions import DecisionType
from app.domain.intents import DraftStatus, IntentDraft, ScopeItem
from app.domain.policies import Policy, PolicyCreate
from app.domain.risk import RiskChange
from app.domain.security import FindingKind, FindingSeverity, SecurityFinding
from app.domain.sessions import IntentAnchorUpdate, Session, SessionCreate, SessionStatus
from app.domain.tools import (
    ToolCategory,
    ToolDefinition,
    ToolSensitivity,
    preapproval_permitted,
)
from app.services.behavior import Activity
from app.services.intent_tokens import RENEWABLE_TOKEN_CODES
from app.services.metric_counters import BufferedMetricCounterStore, DatabaseMetricCounterStore
from app.services.risk import DecisionLayer, RiskAssessment, RiskEngine


class VersionConflictError(ValueError):
    pass


class SessionNotFoundError(LookupError):
    pass


class ReplayError(ValueError):
    pass


logger = logging.getLogger(__name__)
LATENCY_BUCKETS_SECONDS = (
    0.005,
    0.01,
    0.025,
    0.05,
    0.1,
    0.25,
    0.5,
    1.0,
    2.5,
    5.0,
    10.0,
)


class DatabaseStore:
    def __init__(
        self,
        database: Database,
        *,
        shared_metric_counter_store: MetricCounterStore | None = None,
        metric_counter_flush_interval_seconds: float = 5.0,
        audit_prune_public_key: Ed25519PublicKey | None = None,
    ) -> None:
        self.database = database
        # Trusted key for retention records (ASGP-86): ASGP_CHECKPOINT_PUBLIC_KEY.
        self.audit_prune_public_key = audit_prune_public_key
        self.metric_counter_store = BufferedMetricCounterStore(
            DatabaseMetricCounterStore(database, shared_store=shared_metric_counter_store),
            flush_interval_seconds=metric_counter_flush_interval_seconds,
        )

    def increment_metric_counter(self, name: str, amount: int = 1) -> None:
        self.metric_counter_store.increment_metric_counter(name, amount)

    def metric_counter_values(self, prefix: str) -> dict[str, int]:
        return self.metric_counter_store.metric_counter_values(prefix)

    def flush_metric_counters(self) -> bool:
        return self.metric_counter_store.flush()

    def close(self) -> bool:
        return self.metric_counter_store.close()

    def record_audit_check_failure(self) -> None:
        self.increment_metric_counter("audit_check_failures")

    def audit_check_failures(self) -> int:
        return self.metric_counter_values("audit_check_failures").get("audit_check_failures", 0)

    @contextmanager
    def _locked_session(self) -> Iterator[Any]:
        """Open a DB session ready for ``SELECT ... FOR UPDATE`` locking.

        PostgreSQL locks the selected rows; SQLite ignores ``FOR UPDATE`` and starts a deferred
        read transaction, so ``BEGIN IMMEDIATE`` acquires SQLite's write lock up front instead.
        """
        db = self.database.session()
        try:
            if self.database.engine.dialect.name == "sqlite":
                db.connection().exec_driver_sql("BEGIN IMMEDIATE")
            yield db
        finally:
            db.close()

    def create_session(
        self,
        request: SessionCreate,
        *,
        confirmed_by: str | None = None,
        requires_intent_token: bool = False,
        owner: str | None = None,
        agent: str | None = None,
    ) -> Session:
        """``owner`` is the principal name of the creating / confirming user (FR-3.2); ``agent``
        the agent key bound to the session (ASGP-74), ``None`` for any agent key."""
        now, session_id = datetime.now(UTC), uuid4()
        with self.database.session() as db:
            session_record = SessionRecord(
                id=str(session_id),
                status=SessionStatus.ACTIVE.value,
                created_at=now,
                risk_score=0,
                requires_intent_token=requires_intent_token,
                owner=owner,
                agent=agent,
            )
            db.add(session_record)
            db.flush()
            db.add(self._anchor_record(session_id, 1, request, now, confirmed_by))
            db.add(
                AuditHeadRecord(
                    session_id=str(session_id),
                    last_sequence=0,
                    last_hash="0" * 64,
                    event_count=0,
                )
            )
            db.commit()
        result = self.get_session(session_id)
        if result is None:
            raise RuntimeError("Created session could not be loaded")
        return result

    def get_session(self, session_id: UUID) -> Session | None:
        with self.database.session() as db:
            session = db.get(SessionRecord, str(session_id))
            if session is None:
                return None
            anchor = db.scalar(
                select(IntentAnchorRecord)
                .where(IntentAnchorRecord.session_id == str(session_id))
                .order_by(IntentAnchorRecord.version.desc())
                .limit(1)
            )
            if anchor is None:
                raise RuntimeError("Session has no intent anchor")
            return self._to_session(session, anchor)

    def list_sessions(self, owner: str) -> list[Session]:
        """Sessions owned by ``owner``. Unowned (legacy) sessions are never listed."""
        with self.database.session() as db:
            records = db.scalars(
                select(SessionRecord)
                .where(SessionRecord.owner == owner)
                .order_by(SessionRecord.created_at.desc())
            ).all()
            sessions: list[Session] = []
            for record in records:
                anchor = db.scalar(
                    select(IntentAnchorRecord)
                    .where(IntentAnchorRecord.session_id == record.id)
                    .order_by(IntentAnchorRecord.version.desc())
                    .limit(1)
                )
                if anchor is not None:
                    sessions.append(self._to_session(record, anchor))
            return sessions

    def update_intent(
        self, session_id: UUID, request: IntentAnchorUpdate, confirmed_by: str | None = None
    ) -> Session:
        with self._locked_session() as db:
            record = db.scalar(
                select(SessionRecord).where(SessionRecord.id == str(session_id)).with_for_update()
            )
            if record is None:
                raise SessionNotFoundError(str(session_id))
            anchor = db.scalar(
                select(IntentAnchorRecord)
                .where(IntentAnchorRecord.session_id == str(session_id))
                .order_by(IntentAnchorRecord.version.desc())
                .limit(1)
            )
            if anchor is None:
                raise RuntimeError("Session has no intent anchor")
            if anchor.version != request.expected_current_version:
                raise VersionConflictError("Intent anchor version is stale")
            new_anchor = self._anchor_record(
                session_id,
                anchor.version + 1,
                request,
                datetime.now(UTC),
                confirmed_by,
            )
            db.add(new_anchor)
            db.commit()
            return self._to_session(record, new_anchor)

    def revoke_session(self, session_id: UUID, reason: str | None = None) -> Session:
        with self.database.session() as db:
            record = db.get(SessionRecord, str(session_id))
            if record is None:
                raise SessionNotFoundError(str(session_id))
            record.status = SessionStatus.REVOKED.value
            record.status_reason = reason or "REVOKED_BY_USER"
            db.commit()
        result = self.get_session(session_id)
        if result is None:
            raise RuntimeError("Revoked session could not be loaded")
        return result

    # --- intent drafts (Phase 2.1) -------------------------------------------------------

    def create_draft(self, draft: IntentDraft) -> IntentDraft:
        with self.database.session() as db:
            db.add(
                IntentDraftRecord(
                    id=str(draft.draft_id),
                    intent=draft.intent,
                    status=draft.status.value,
                    proposal=self._draft_proposal(draft),
                    drafted_by=draft.drafted_by,
                    created_by=draft.created_by,
                    owner=draft.owner,
                    created_at=draft.created_at,
                    expires_at=draft.expires_at,
                )
            )
            db.commit()
        result = self.get_draft(draft.draft_id)
        if result is None:
            raise RuntimeError("Created draft could not be loaded")
        return result

    def get_draft(self, draft_id: UUID) -> IntentDraft | None:
        with self.database.session() as db:
            record = db.get(IntentDraftRecord, str(draft_id))
            if record is None:
                return None
            self._refresh_draft(record)
            db.commit()
            return self._to_draft(record)

    def list_drafts(self, owner: str) -> list[IntentDraft]:
        with self.database.session() as db:
            records = db.scalars(
                select(IntentDraftRecord)
                .where(IntentDraftRecord.owner == owner)
                .order_by(IntentDraftRecord.created_at.desc(), IntentDraftRecord.id)
            ).all()
            drafts = []
            for record in records:
                self._refresh_draft(record)
                drafts.append(self._to_draft(record))
            return drafts

    def resolve_draft(
        self,
        draft_id: UUID,
        status: DraftStatus,
        resolved_by: str,
        session_id: UUID | None = None,
    ) -> IntentDraft:
        with self._locked_session() as db:
            record = db.scalar(
                select(IntentDraftRecord)
                .where(IntentDraftRecord.id == str(draft_id))
                .with_for_update()
            )
            if record is None:
                raise LookupError("Draft not found")
            self._refresh_draft(record)
            if record.status != DraftStatus.PENDING.value:
                raise ValueError(f"Draft is {record.status}, not pending")
            record.status = status.value
            record.resolved_by = resolved_by
            record.resolved_at = datetime.now(UTC)
            record.session_id = str(session_id) if session_id else None
            db.commit()
            return self._to_draft(record)

    def link_draft_session(self, draft_id: UUID, session_id: UUID) -> None:
        with self.database.session() as db:
            record = db.get(IntentDraftRecord, str(draft_id))
            if record is not None:
                record.session_id = str(session_id)
                db.commit()

    @staticmethod
    def _draft_proposal(draft: IntentDraft) -> dict[str, object]:
        return {
            "allowed_tools": list(draft.allowed_tools),
            "forbidden_tools": list(draft.forbidden_tools),
            "approval_required_tools": list(draft.approval_required_tools),
            "allowed_paths": list(draft.allowed_paths),
            "allowed_destinations": list(draft.allowed_destinations),
            "items": [item.model_dump(mode="json") for item in draft.items],
            "summary": draft.summary,
        }

    @staticmethod
    def _refresh_draft(record: IntentDraftRecord) -> None:
        expires_at = record.expires_at
        if expires_at.tzinfo is None:
            expires_at = expires_at.replace(tzinfo=UTC)
        if record.status == DraftStatus.PENDING.value and expires_at <= datetime.now(UTC):
            record.status = DraftStatus.EXPIRED.value

    @staticmethod
    def _to_draft(record: IntentDraftRecord) -> IntentDraft:
        proposal = record.proposal

        def utc(value: datetime) -> datetime:
            # SQLite stores these UTC timestamps without their offset.
            return value.replace(tzinfo=UTC) if value.tzinfo is None else value

        return IntentDraft(
            draft_id=UUID(record.id),
            intent=record.intent,
            status=DraftStatus(record.status),
            allowed_tools=tuple(proposal["allowed_tools"]),
            forbidden_tools=tuple(proposal["forbidden_tools"]),
            approval_required_tools=tuple(proposal["approval_required_tools"]),
            allowed_paths=tuple(proposal["allowed_paths"]),
            allowed_destinations=tuple(proposal["allowed_destinations"]),
            items=tuple(ScopeItem.model_validate(item) for item in proposal["items"]),
            summary=proposal["summary"],
            drafted_by=record.drafted_by,
            created_by=record.created_by,
            owner=record.owner,
            created_at=utc(record.created_at),
            expires_at=utc(record.expires_at),
            session_id=UUID(record.session_id) if record.session_id else None,
            resolved_by=record.resolved_by,
            resolved_at=utc(record.resolved_at) if record.resolved_at is not None else None,
        )

    def register_tool(self, tool: ToolDefinition) -> ToolDefinition:
        persisted_tool = tool
        with self.database.session() as db:
            record = db.get(ToolRecord, tool.name)
            if record is None:
                db.add(
                    ToolRecord(
                        name=tool.name,
                        description=tool.description,
                        sensitivity=tool.sensitivity.value,
                        requires_signature=tool.requires_signature,
                        category=tool.category.value,
                        path_parameters=self._optional_list(tool.path_parameters),
                        destination_parameters=self._optional_list(tool.destination_parameters),
                        preapprovable=tool.preapprovable,
                    )
                )
            else:
                # Re-registering a tool for metadata refresh must not silently remove the
                # administrator's pre-approval decision. Explicit true/false still updates it.
                if "preapprovable" not in tool.model_fields_set:
                    persisted_tool = ToolDefinition.model_validate(
                        {
                            **tool.model_dump(),
                            "preapprovable": bool(record.preapprovable),
                        }
                    )
                record.description = tool.description
                record.sensitivity = tool.sensitivity.value
                record.requires_signature = tool.requires_signature
                record.category = tool.category.value
                record.path_parameters = self._optional_list(tool.path_parameters)
                record.destination_parameters = self._optional_list(tool.destination_parameters)
                record.preapprovable = persisted_tool.preapprovable
            db.commit()
        return persisted_tool

    def is_tool_registered(self, name: str) -> bool:
        with self.database.session() as db:
            return db.get(ToolRecord, name) is not None

    def get_tool(self, name: str) -> ToolDefinition | None:
        with self.database.session() as db:
            record = db.get(ToolRecord, name)
            if record is None:
                return None
            return self._to_tool(record)

    def list_tools(self) -> list[ToolDefinition]:
        with self.database.session() as db:
            records = db.scalars(select(ToolRecord).order_by(ToolRecord.name)).all()
            return [self._to_tool(record) for record in records]

    @staticmethod
    def _optional_list(values: tuple[str, ...] | None) -> list[str] | None:
        return None if values is None else list(values)

    @staticmethod
    def _to_tool(record: ToolRecord) -> ToolDefinition:
        sensitivity = ToolSensitivity(record.sensitivity)
        category = ToolCategory(record.category or ToolCategory.OTHER.value)
        return ToolDefinition(
            name=record.name,
            description=record.description,
            sensitivity=sensitivity,
            requires_signature=record.requires_signature,
            category=category,
            path_parameters=(
                None if record.path_parameters is None else tuple(record.path_parameters)
            ),
            destination_parameters=(
                None
                if record.destination_parameters is None
                else tuple(record.destination_parameters)
            ),
            # A stored flag counts only where the rule permits it (a bad row fails closed).
            preapprovable=bool(record.preapprovable)
            and preapproval_permitted(category, sensitivity),
        )

    def create_agent(self, request: AgentCreate) -> AgentIdentity:
        now, agent_id = datetime.now(UTC), uuid4()
        with self.database.session() as db:
            db.add(
                AgentRecord(
                    id=str(agent_id),
                    name=request.name,
                    public_key=request.public_key,
                    key_name=request.key_name,
                    status=AgentStatus.ACTIVE.value,
                    last_sequence=0,
                    created_at=now,
                )
            )
            db.commit()
        result = self.get_agent(agent_id)
        if result is None:
            raise RuntimeError("Created agent could not be loaded")
        return result

    def get_agent(self, agent_id: UUID) -> AgentIdentity | None:
        with self.database.session() as db:
            record = db.get(AgentRecord, str(agent_id))
            return self._to_agent(record) if record else None

    def revoke_agent(self, agent_id: UUID) -> AgentIdentity:
        with self.database.session() as db:
            record = db.scalar(
                select(AgentRecord).where(AgentRecord.id == str(agent_id)).with_for_update()
            )
            if record is None:
                raise LookupError("Agent not found")
            record.status = AgentStatus.REVOKED.value
            db.commit()
            return self._to_agent(record)

    def claim_signed_request(
        self,
        *,
        agent_id: UUID,
        nonce: str,
        sequence: int,
        action_id: UUID,
        expires_at: datetime,
    ) -> None:
        with self._locked_session() as db:
            agent = db.scalar(
                select(AgentRecord).where(AgentRecord.id == str(agent_id)).with_for_update()
            )
            if agent is None or agent.status != AgentStatus.ACTIVE.value:
                raise ReplayError("Agent is unknown or revoked")
            # Expired nonces can go: a request past its expiry is refused before this point,
            # and the agent's sequence number only grows, so they can never be replayed.
            db.execute(
                delete(NonceRecord).where(
                    NonceRecord.agent_id == str(agent_id),
                    NonceRecord.expires_at < datetime.now(UTC),
                )
            )
            existing = db.scalar(
                select(NonceRecord).where(
                    NonceRecord.agent_id == str(agent_id),
                    NonceRecord.nonce == nonce,
                )
            )
            if existing is not None:
                raise ReplayError("Nonce was already used")
            if sequence <= agent.last_sequence:
                raise ReplayError("Sequence is not greater than the last accepted sequence")
            agent.last_sequence = sequence
            db.add(
                NonceRecord(
                    id=str(uuid4()),
                    agent_id=str(agent_id),
                    nonce=nonce,
                    action_id=str(action_id),
                    expires_at=expires_at,
                )
            )
            db.commit()

    def create_policy(self, request: PolicyCreate, owner: str | None = None) -> Policy:
        """``owner`` None = global policy; otherwise it applies only to that user's sessions."""
        policy = Policy(**request.model_dump(), owner=owner)
        with self.database.session() as db:
            db.add(
                PolicyRecord(
                    id=str(policy.policy_id),
                    name=policy.name,
                    enabled=policy.enabled,
                    document=policy.model_dump(mode="json"),
                    owner=owner,
                    expires_at=policy.expires_at,
                )
            )
            db.commit()
        return policy

    def list_policies(self, owner: str | None = None) -> list[Policy]:
        """The global policies plus those owned by ``owner`` (global only when it is None)."""
        scope = PolicyRecord.owner.is_(None)
        if owner is not None:
            scope = or_(scope, PolicyRecord.owner == owner)
        with self.database.session() as db:
            records = db.scalars(select(PolicyRecord).where(scope)).all()
            # Global policies first, so a global deny is the one reported when both match.
            ordered = sorted(records, key=lambda record: (record.owner is not None, record.name))
            return [self._to_policy(record) for record in ordered]

    def set_policy_enabled(
        self, policy_id: UUID, enabled: bool, *, owner: str, allow_global: bool = False
    ) -> Policy | None:
        """Update a policy only when visible to its owner (or admin for global policies)."""
        with self.database.session() as db:
            record = db.get(PolicyRecord, str(policy_id))
            if record is None or not (
                record.owner == owner or (allow_global and record.owner is None)
            ):
                return None
            record.enabled = enabled
            db.commit()
            return self._to_policy(record)

    def delete_policy(self, policy_id: UUID, *, owner: str, allow_global: bool = False) -> bool:
        """Delete a policy only when visible to its owner (or admin for global policies)."""
        with self.database.session() as db:
            record = db.get(PolicyRecord, str(policy_id))
            if record is None or not (
                record.owner == owner or (allow_global and record.owner is None)
            ):
                return False
            db.delete(record)
            db.commit()
            return True

    def policies_for_session(self, session: Session) -> list[Policy]:
        """What governs a session: every global policy plus its owner's own rules (FR-6.3).

        An unowned (legacy) session gets the global policies only.
        """
        return self.list_policies(session.owner)

    @staticmethod
    def _to_policy(record: PolicyRecord) -> Policy:
        # The owner and expiry columns are the source of truth, not the stored document.
        expires_at = record.expires_at
        if expires_at is not None and expires_at.tzinfo is None:
            expires_at = expires_at.replace(tzinfo=UTC)
        return Policy.model_validate(
            {
                **record.document,
                "owner": record.owner,
                "expires_at": expires_at,
                "enabled": record.enabled,
            }
        )

    def record_decision(
        self,
        action: ActionRequest,
        assessment: RiskAssessment,
        reason_codes: tuple[str, ...],
        safe_parameters: dict[str, object],
        *,
        action_digest: str | None = None,
        approval_ttl_seconds: int = 300,
        intent_alignment: float | None = None,
        findings: tuple[SecurityFinding, ...] = (),
        stage_timings_ms: dict[str, float] | None = None,
        total_latency_ms: float = 0,
        intent_anchor_version: int | None = None,
        intent_anchor_hash: str | None = None,
        actor: str | None = None,
        max_blocks_per_session: int | None = None,
        termination_reason: str | None = None,
    ) -> tuple[UUID | None, bool, RiskAssessment, tuple[str, ...]]:
        now = datetime.now(UTC)
        timings = stage_timings_ms or {}
        with self._locked_session() as db:
            head = self._lock_or_create_audit_head(db, str(action.session_id))
            session = db.scalar(
                select(SessionRecord)
                .where(SessionRecord.id == str(action.session_id))
                .with_for_update()
            )
            risk_before = session.risk_score if session is not None else assessment.previous
            risk_after = min(100, max(risk_before, risk_before + max(0, assessment.delta)))
            effective_assessment = RiskAssessment(
                risk_before,
                risk_after - risk_before,
                risk_after,
                assessment.outcome,
                assessment.reason_code,
                assessment.reason,
                action_risk=assessment.action_risk,
                decided_by=assessment.decided_by,
            )
            effective_reasons = reason_codes
            # Another worker can change the session while the pipeline is running.
            # Reapply controls under the same lock as the committed decision.
            if session is not None and effective_assessment.outcome is not DecisionType.BLOCK:
                stale_code = None
                if session.status != SessionStatus.ACTIVE.value:
                    stale_code = "SESSION_NOT_ACTIVE"
                elif intent_anchor_version is not None:
                    latest_version = db.scalar(
                        select(func.max(IntentAnchorRecord.version)).where(
                            IntentAnchorRecord.session_id == str(action.session_id)
                        )
                    )
                    if latest_version != intent_anchor_version:
                        stale_code = "INTENT_TOKEN_STALE"
                if stale_code is not None:
                    effective_assessment = replace(
                        effective_assessment,
                        outcome=DecisionType.BLOCK,
                        reason_code=stale_code,
                        reason=stale_code,
                        decided_by=DecisionLayer.RULES,
                    )
                    effective_reasons = (stale_code,)
                elif effective_assessment.outcome is DecisionType.ALLOW and (
                    risk_before >= RiskEngine.SESSION_REVIEW_AT
                    or (
                        effective_assessment.decided_by == DecisionLayer.USER_POLICY
                        and risk_after >= RiskEngine.SESSION_REVIEW_AT
                    )
                ):
                    effective_assessment = replace(
                        effective_assessment,
                        outcome=DecisionType.ESCALATE,
                        reason_code="SESSION_RISK_REQUIRES_REVIEW",
                        reason="Session risk requires human review",
                        decided_by=DecisionLayer.SESSION,
                    )
                    effective_reasons = ("SESSION_RISK_REQUIRES_REVIEW",)
            approval_id = uuid4() if effective_assessment.outcome is DecisionType.ESCALATE else None
            existing_action = db.get(ActionRecord, str(action.action_id))
            terminate = (
                existing_action is None
                and max_blocks_per_session is not None
                and termination_reason is not None
                and effective_assessment.outcome is DecisionType.BLOCK
                and session is not None
                and session.status == SessionStatus.ACTIVE.value
                and not set(effective_reasons) <= RENEWABLE_TOKEN_CODES
                and self._count_blocks_in_tx(db, str(action.session_id)) + 1
                >= max_blocks_per_session
            )
            if terminate and termination_reason is not None:
                if termination_reason not in effective_reasons:
                    effective_reasons = (*effective_reasons, termination_reason)
                effective_assessment = RiskAssessment(
                    effective_assessment.previous,
                    effective_assessment.delta,
                    effective_assessment.current,
                    effective_assessment.outcome,
                    effective_assessment.reason_code,
                    f"{effective_assessment.reason}; {termination_reason}",
                    action_risk=effective_assessment.action_risk,
                    decided_by=effective_assessment.decided_by,
                )
            if existing_action is None:
                db.add(
                    ActionRecord(
                        id=str(action.action_id),
                        session_id=str(action.session_id),
                        tool_name=action.tool_name,
                        safe_parameters=safe_parameters,
                        created_at=now,
                        intent_anchor_version=intent_anchor_version,
                        intent_anchor_hash=intent_anchor_hash,
                        actor=actor,
                    )
                )
                db.add(
                    DecisionRecord(
                        id=str(uuid4()),
                        action_id=str(action.action_id),
                        outcome=effective_assessment.outcome.value,
                        reason_codes=list(effective_reasons),
                        risk_before=effective_assessment.previous,
                        risk_delta=effective_assessment.delta,
                        risk_after=effective_assessment.current,
                        approval_id=str(approval_id) if approval_id else None,
                        intent_alignment=intent_alignment,
                        stage_timings_ms=timings,
                        total_latency_ms=total_latency_ms,
                        created_at=now,
                        action_risk=effective_assessment.action_risk,
                        decided_by=effective_assessment.decided_by,
                    )
                )
            event_id = uuid4()
            sequence = head.last_sequence + 1
            finding_codes = [finding.code for finding in findings]
            entry_hash = audit_entry_hash(
                event_id=str(event_id),
                action_id=str(action.action_id),
                session_id=str(action.session_id),
                sequence=sequence,
                tool_name=action.tool_name,
                safe_parameters=safe_parameters,
                outcome=effective_assessment.outcome.value,
                reason_codes=list(effective_reasons),
                risk_before=effective_assessment.previous,
                risk_after=effective_assessment.current,
                finding_codes=finding_codes,
                stage_timings_ms=timings,
                previous_hash=head.last_hash,
                created_at=now,
                intent_anchor_hash=intent_anchor_hash,
                decided_by=effective_assessment.decided_by,
                actor=actor,
                action_risk=effective_assessment.action_risk,
            )
            db.add(
                AuditRecord(
                    id=str(event_id),
                    action_id=str(action.action_id),
                    session_id=str(action.session_id),
                    tool_name=action.tool_name,
                    safe_parameters=safe_parameters,
                    outcome=effective_assessment.outcome.value,
                    reason_codes=list(effective_reasons),
                    sequence=sequence,
                    previous_hash=head.last_hash,
                    entry_hash=entry_hash,
                    risk_before=effective_assessment.previous,
                    risk_after=effective_assessment.current,
                    finding_codes=finding_codes,
                    stage_timings_ms=timings,
                    created_at=now,
                    intent_anchor_hash=intent_anchor_hash,
                    decided_by=effective_assessment.decided_by,
                    actor=actor,
                    action_risk=effective_assessment.action_risk,
                )
            )
            head.last_sequence = sequence
            head.last_hash = entry_hash
            head.event_count += 1
            db.add(
                RiskChangeRecord(
                    id=str(uuid4()),
                    action_id=str(action.action_id),
                    session_id=str(action.session_id),
                    previous_score=effective_assessment.previous,
                    delta=effective_assessment.delta,
                    new_score=effective_assessment.current,
                    reason=effective_assessment.reason,
                    created_at=now,
                )
            )
            for finding in findings:
                db.add(
                    SecurityFindingRecord(
                        id=str(finding.finding_id),
                        action_id=str(action.action_id),
                        session_id=str(action.session_id),
                        kind=finding.kind.value,
                        code=finding.code,
                        severity=finding.severity.value,
                        confidence=finding.confidence,
                        evidence=finding.evidence,
                        risk_delta=finding.risk_delta,
                        created_at=now,
                    )
                )
            if session is not None:
                session.risk_score = effective_assessment.current
                if terminate and termination_reason is not None:
                    session.status = SessionStatus.REVOKED.value
                    session.status_reason = termination_reason
            if approval_id is not None and existing_action is None:
                if action_digest is None:
                    raise ValueError("Escalated decisions require an action digest")
                db.add(
                    ApprovalRecord(
                        id=str(approval_id),
                        action_id=str(action.action_id),
                        session_id=str(action.session_id),
                        tool_name=action.tool_name,
                        action_digest=action_digest,
                        status=ApprovalStatus.PENDING.value,
                        expires_at=now + timedelta(seconds=approval_ttl_seconds),
                        created_at=now,
                        reason_codes=list(effective_reasons),
                    )
                )
            db.commit()
        created = existing_action is None
        return (approval_id if created else None, created, effective_assessment, effective_reasons)

    @staticmethod
    def _lock_or_create_audit_head(db: Any, session_id: str) -> AuditHeadRecord:
        """Lock the session's audit head row, creating it atomically if missing."""
        query = (
            select(AuditHeadRecord)
            .where(AuditHeadRecord.session_id == session_id)
            .with_for_update()
        )
        head = db.scalar(query)
        if head is not None:
            return head
        try:
            with db.begin_nested():
                db.add(
                    AuditHeadRecord(
                        session_id=session_id,
                        last_sequence=0,
                        last_hash="0" * 64,
                        event_count=0,
                    )
                )
                db.flush()
        except IntegrityError:
            pass
        head = db.scalar(query)
        if head is None:
            raise RuntimeError("Audit head could not be locked")
        return head

    @staticmethod
    def _count_blocks_in_tx(db: Any, session_id: str) -> int:
        reason_lists = db.scalars(
            select(DecisionRecord.reason_codes)
            .join(ActionRecord, ActionRecord.id == DecisionRecord.action_id)
            .where(
                ActionRecord.session_id == session_id,
                DecisionRecord.outcome == DecisionType.BLOCK.value,
            )
        )
        return sum(
            1 for codes in reason_lists if not codes or not set(codes) <= RENEWABLE_TOKEN_CODES
        )

    def list_pending_approvals(self, owner: str) -> list[Approval]:
        """Pending approvals of the sessions owned by ``owner``, and of the users who named
        ``owner`` as their backup approver (ASGP-85)."""
        with self.database.session() as db:
            owners = {owner, *self._backed_up_owners(db, owner)}
            records = db.scalars(
                select(ApprovalRecord)
                .join(SessionRecord, SessionRecord.id == ApprovalRecord.session_id)
                .where(
                    ApprovalRecord.status == ApprovalStatus.PENDING.value,
                    SessionRecord.owner.in_(owners),
                )
            ).all()
            approvals = [self._refresh_approval(db, record) for record in records]
            db.commit()
            return [
                self._to_approval(record)
                for record in approvals
                if record.status == ApprovalStatus.PENDING.value
            ]

    @staticmethod
    def _backed_up_owners(db: Any, backup: str) -> list[str]:
        return list(
            db.scalars(
                select(ApprovalBackupRecord.owner).where(
                    ApprovalBackupRecord.backup == backup,
                    ApprovalBackupRecord.revoked_at.is_(None),
                )
            ).all()
        )

    def is_backup_approver(self, owner: str, backup: str) -> bool:
        """True while ``owner`` has named ``backup`` as their backup approver (ASGP-85)."""
        with self.database.session() as db:
            return owner in self._backed_up_owners(db, backup)

    def get_approval_backup(self, owner: str) -> ApprovalBackup | None:
        with self.database.session() as db:
            record = db.scalar(
                select(ApprovalBackupRecord).where(
                    ApprovalBackupRecord.owner == owner,
                    ApprovalBackupRecord.revoked_at.is_(None),
                )
            )
            return self._to_backup(record) if record else None

    def approval_backup_history(self, owner: str) -> list[ApprovalBackup]:
        with self.database.session() as db:
            records = db.scalars(
                select(ApprovalBackupRecord)
                .where(ApprovalBackupRecord.owner == owner)
                .order_by(ApprovalBackupRecord.created_at, ApprovalBackupRecord.id)
            ).all()
            return [self._to_backup(record) for record in records]

    def set_approval_backup(self, owner: str, backup: str) -> ApprovalBackup:
        """Name ``backup``; an earlier backup is revoked, not deleted."""
        now = datetime.now(UTC)
        with self.database.session() as db:
            for record in db.scalars(
                select(ApprovalBackupRecord)
                .where(
                    ApprovalBackupRecord.owner == owner,
                    ApprovalBackupRecord.revoked_at.is_(None),
                )
                .with_for_update()
            ).all():
                record.revoked_at = now
            record = ApprovalBackupRecord(
                id=str(uuid4()), owner=owner, backup=backup, created_at=now, revoked_at=None
            )
            db.add(record)
            db.commit()
            return self._to_backup(record)

    def revoke_approval_backup(self, owner: str) -> ApprovalBackup:
        now = datetime.now(UTC)
        with self.database.session() as db:
            records = db.scalars(
                select(ApprovalBackupRecord)
                .where(
                    ApprovalBackupRecord.owner == owner,
                    ApprovalBackupRecord.revoked_at.is_(None),
                )
                .with_for_update()
            ).all()
            if not records:
                raise LookupError("No backup approver")
            for record in records:
                record.revoked_at = now
            db.commit()
            return self._to_backup(records[-1])

    @staticmethod
    def _to_backup(record: ApprovalBackupRecord) -> ApprovalBackup:
        return ApprovalBackup(
            owner=record.owner,
            backup=record.backup,
            created_at=record.created_at,
            revoked_at=record.revoked_at,
        )

    def escalated_call(self, session_id: UUID, action_id: UUID) -> AuditRecord | None:
        """The audit entry of an escalated call (its redacted arguments and reasons)."""
        with self.database.session() as db:
            return db.scalar(
                select(AuditRecord).where(
                    AuditRecord.session_id == str(session_id),
                    AuditRecord.action_id == str(action_id),
                    AuditRecord.outcome == DecisionType.ESCALATE.value,
                )
            )

    def update_decision_latency(
        self,
        action_id: UUID,
        total_latency_ms: float,
        *,
        layer_timings_ms: dict[str, float] | None = None,
        path: str | None = None,
    ) -> None:
        with self.database.session() as db:
            record = db.scalar(
                select(DecisionRecord).where(DecisionRecord.action_id == str(action_id))
            )
            if record is not None:
                record.total_latency_ms = total_latency_ms
                if layer_timings_ms is not None:
                    record.layer_timings_ms = layer_timings_ms
                if path is not None:
                    record.path = path
                db.commit()

    def get_approval(self, approval_id: UUID) -> Approval | None:
        with self.database.session() as db:
            record = db.get(ApprovalRecord, str(approval_id))
            if record is None:
                return None
            record = self._refresh_approval(db, record)
            db.commit()
            return self._to_approval(record)

    def resolve_approval(
        self,
        approval_id: UUID,
        resolution: ApprovalResolution,
        resolved_by: str | None = None,
    ) -> Approval:
        with self._locked_session() as db:
            record = db.scalar(
                select(ApprovalRecord)
                .where(ApprovalRecord.id == str(approval_id))
                .with_for_update()
            )
            if record is None:
                raise LookupError("Approval not found")
            record = self._refresh_approval(db, record)
            if record.status != ApprovalStatus.PENDING.value:
                raise ValueError("Approval is no longer pending")
            record.status = resolution.value
            record.resolved_at = datetime.now(UTC)
            record.resolved_by = resolved_by
            db.commit()
            return self._to_approval(record)

    def consume_approval(self, approval_id: UUID, action_id: UUID) -> Approval:
        with self._locked_session() as db:
            record = db.scalar(
                select(ApprovalRecord)
                .where(ApprovalRecord.id == str(approval_id))
                .with_for_update()
            )
            if record is None:
                raise LookupError("Approval not found")
            record = self._refresh_approval(db, record)
            if record.status == ApprovalStatus.EXPIRED.value:
                db.commit()  # keep the expiry even though the call is refused
                raise ValueError("Approval has expired")
            if record.action_id != str(action_id):
                raise ValueError("Approval is bound to another action")
            if record.status != ApprovalStatus.APPROVED.value:
                raise ValueError("Approval is not approved or was already consumed")
            record.status = ApprovalStatus.CONSUMED.value
            db.commit()
            return self._to_approval(record)

    @staticmethod
    def _refresh_approval(db: object, record: ApprovalRecord) -> ApprovalRecord:
        """An approval that was not used by ``expires_at`` expires, whether it is still pending
        or already approved. Rejected, consumed and expired approvals do not change."""
        expires_at = record.expires_at
        if expires_at.tzinfo is None:
            expires_at = expires_at.replace(tzinfo=UTC)
        live = {ApprovalStatus.PENDING.value, ApprovalStatus.APPROVED.value}
        if record.status in live and expires_at <= datetime.now(UTC):
            record.status = ApprovalStatus.EXPIRED.value
        return record

    @staticmethod
    def _to_approval(record: ApprovalRecord) -> Approval:
        return Approval(
            approval_id=UUID(record.id),
            action_id=UUID(record.action_id),
            session_id=UUID(record.session_id),
            tool_name=record.tool_name,
            status=ApprovalStatus(record.status),
            expires_at=record.expires_at,
            created_at=record.created_at,
            resolved_at=record.resolved_at,
            resolved_by=record.resolved_by,
            reason_codes=tuple(record.reason_codes or ()),
        )

    def audit_for_session(self, session_id: UUID) -> list[AuditEvent]:
        with self.database.session() as db:
            records = db.scalars(
                select(AuditRecord)
                .where(AuditRecord.session_id == str(session_id))
                .order_by(AuditRecord.sequence, AuditRecord.id)
            ).all()
            return [
                AuditEvent(
                    event_id=UUID(record.id),
                    action_id=UUID(record.action_id),
                    session_id=UUID(record.session_id),
                    tool_name=record.tool_name,
                    safe_parameters=record.safe_parameters,
                    outcome=DecisionType(record.outcome),
                    reason_codes=tuple(record.reason_codes),
                    sequence=record.sequence,
                    previous_hash=record.previous_hash,
                    entry_hash=record.entry_hash,
                    risk_before=record.risk_before,
                    risk_after=record.risk_after,
                    finding_codes=tuple(record.finding_codes),
                    stage_timings_ms=record.stage_timings_ms,
                    created_at=record.created_at,
                    intent_anchor_hash=record.intent_anchor_hash,
                    decided_by=record.decided_by,
                    actor=record.actor,
                    action_risk=record.action_risk,
                )
                for record in records
            ]

    def audit_prune(self, session_id: UUID) -> dict[str, Any] | None:
        """The signed retention record of a session whose oldest events were removed."""
        with self.database.session() as db:
            record = db.get(AuditPruneRecord, str(session_id))
            return self._prune_dict(record) if record else None

    @staticmethod
    def _prune_dict(record: AuditPruneRecord) -> dict[str, Any]:
        return {
            "version": PRUNE_VERSION,
            "session_id": record.session_id,
            "through_sequence": record.through_sequence,
            "last_hash": record.last_hash,
            "event_count": record.event_count,
            "pruned_at": record.pruned_at,
            "public_key": record.public_key,
            "signature": record.signature,
        }

    def verify_audit_chain(self, session_id: UUID) -> AuditVerification:
        events = self.audit_for_session(session_id)
        errors: list[str] = []
        start_sequence, start_hash, removed = 1, GENESIS_HASH, 0
        prune = self.audit_prune(session_id)
        if prune is not None:
            # Events 1..through were removed by retention (ASGP-86): the chain continues from
            # the signed record, which only the audit checkpoint key can make.
            errors += prune_problems(prune, str(session_id), self.audit_prune_public_key)
            start_sequence = prune["through_sequence"] + 1
            start_hash = prune["last_hash"]
            removed = prune["event_count"]
        chain, expected_previous = chain_problems(
            [event.model_dump() for event in events],
            start_sequence=start_sequence,
            start_hash=start_hash,
        )
        errors += chain
        with self.database.session() as db:
            head = db.get(AuditHeadRecord, str(session_id))
            if head is None:
                if events or prune is not None:
                    errors.append("Audit head is missing")
                head_count, head_hash = 0, GENESIS_HASH
            else:
                head_count, head_hash = head.event_count, head.last_hash
        if head_count != removed + len(events):
            errors.append("Audit head event count mismatch")
        if head_hash != expected_previous:
            errors.append("Audit head hash mismatch")
        if errors:
            try:
                self.record_audit_check_failure()
            except Exception:
                logger.exception("Could not persist failed audit verification metric")
            logger.warning(
                "Audit chain verification failed: error_count=%d",
                len(errors),
                extra={"session_id": str(session_id)},
            )
        return AuditVerification(
            session_id=session_id,
            valid=not errors,
            event_count=len(events),
            verified_hash=expected_previous,
            errors=tuple(errors),
        )

    def audit_export_document(self, session_id: UUID) -> dict[str, Any]:
        """One session's audit trail for export (unsigned), read in one transaction."""
        with self.database.session() as db:
            records = db.scalars(
                select(AuditRecord)
                .where(AuditRecord.session_id == str(session_id))
                .order_by(AuditRecord.sequence, AuditRecord.id)
            ).all()
            head = db.get(AuditHeadRecord, str(session_id))
            prune = db.get(AuditPruneRecord, str(session_id))
            events = [
                {
                    "event_id": record.id,
                    "action_id": record.action_id,
                    "session_id": record.session_id,
                    "sequence": record.sequence,
                    "tool_name": record.tool_name,
                    "safe_parameters": record.safe_parameters,
                    "outcome": record.outcome,
                    "reason_codes": list(record.reason_codes),
                    "risk_before": record.risk_before,
                    "risk_after": record.risk_after,
                    "finding_codes": list(record.finding_codes),
                    "stage_timings_ms": record.stage_timings_ms,
                    "previous_hash": record.previous_hash,
                    "entry_hash": record.entry_hash,
                    "created_at": utc_text(record.created_at),
                    "intent_anchor_hash": record.intent_anchor_hash,
                    "decided_by": record.decided_by,
                    "actor": record.actor,
                    "action_risk": record.action_risk,
                }
                for record in records
            ]
            return {
                "format": EXPORT_FORMAT,
                "version": EXPORT_VERSION,
                "session_id": str(session_id),
                "exported_at": utc_text(datetime.now(UTC)),
                "head": {
                    "last_sequence": head.last_sequence if head else 0,
                    "last_hash": head.last_hash if head else GENESIS_HASH,
                    "event_count": head.event_count if head else 0,
                },
                "pruned": self._prune_dict(prune) if prune else None,
                "events": events,
            }

    def ended_audited_sessions(self) -> list[UUID]:
        """Sessions that have ended (revoked) and still keep audit events: retention candidates."""
        with self.database.session() as db:
            ids = db.scalars(
                select(SessionRecord.id)
                .where(SessionRecord.status != SessionStatus.ACTIVE.value)
                .where(
                    select(AuditRecord.id)
                    .where(AuditRecord.session_id == SessionRecord.id)
                    .exists()
                )
            ).all()
        return sorted(UUID(value) for value in ids)

    def prune_audit(
        self, session_id: UUID, *, older_than: datetime, key: Ed25519PrivateKey
    ) -> dict[str, Any] | None:
        """Remove an ended session's audit events created before ``older_than`` (ASGP-86).

        Only a prefix of the chain is removed (events are in time order, and the first newer
        event stops it), and in the same transaction a signed retention record says where the
        remaining chain starts, so it still verifies. Returns the new record, or None when
        nothing was removed. Callers verify the chain first (``python -m app.ops prune``).
        """
        with self._locked_session() as db:
            head = db.scalar(
                select(AuditHeadRecord)
                .where(AuditHeadRecord.session_id == str(session_id))
                .with_for_update()
            )
            session = db.get(SessionRecord, str(session_id))
            if head is None or session is None or session.status == SessionStatus.ACTIVE.value:
                return None
            cutoff = older_than if older_than.tzinfo else older_than.replace(tzinfo=UTC)
            records = db.scalars(
                select(AuditRecord)
                .where(AuditRecord.session_id == str(session_id))
                .order_by(AuditRecord.sequence)
            ).all()
            removable = []
            for record in records:
                created = record.created_at
                created = created if created.tzinfo else created.replace(tzinfo=UTC)
                if created >= cutoff:
                    break
                removable.append(record)
            if not removable:
                return None
            existing = db.get(AuditPruneRecord, str(session_id))
            first_expected = existing.through_sequence + 1 if existing else 1
            if removable[0].sequence != first_expected:
                raise RuntimeError("Audit chain does not start where retention expects")
            last = removable[-1]
            signed = sign_prune(
                key,
                session_id=str(session_id),
                through_sequence=last.sequence,
                last_hash=last.entry_hash,
                event_count=(existing.event_count if existing else 0) + len(removable),
                pruned_at=datetime.now(UTC),
            )
            if existing is None:
                existing = AuditPruneRecord(session_id=str(session_id))
                db.add(existing)
            existing.through_sequence = signed["through_sequence"]
            existing.last_hash = signed["last_hash"]
            existing.event_count = signed["event_count"]
            existing.pruned_at = signed["pruned_at"]
            existing.public_key = signed["public_key"]
            existing.signature = signed["signature"]
            db.execute(
                delete(AuditRecord).where(
                    AuditRecord.session_id == str(session_id),
                    AuditRecord.sequence <= last.sequence,
                )
            )
            db.commit()
            return signed

    def pipeline_metrics(self) -> dict[str, object]:
        with self.database.session() as db:
            records = db.scalars(select(DecisionRecord)).all()
            approvals = db.execute(
                select(ApprovalRecord.status, ApprovalRecord.created_at, ApprovalRecord.resolved_at)
            ).all()
        waits = self._approval_waits(approvals)
        if not records:
            return {
                "decision_count": 0,
                "average_total_latency_ms": 0,
                "stage_averages_ms": {},
                "approval_wait_ms": waits,
            }
        stages: dict[str, list[float]] = {}
        for record in records:
            for name, duration in record.stage_timings_ms.items():
                stages.setdefault(name, []).append(duration)
        return {
            "decision_count": len(records),
            "average_total_latency_ms": round(
                sum(record.total_latency_ms for record in records) / len(records), 6
            ),
            "stage_averages_ms": {
                name: round(sum(values) / len(values), 6) for name, values in stages.items()
            },
            "approval_wait_ms": waits,
        }

    @staticmethod
    def _approval_waits(rows: Sequence[Any]) -> dict[str, object]:
        """How long escalated calls waited for a human, from request to decision (ASGP-50).

        Aggregate only: counts and percentiles across every approval, no names or sessions.
        Only approvals a human resolved count toward the percentiles; expired and still-pending
        ones are counted separately, since they never got a human decision.
        """
        waits: list[float] = []
        counts = {"pending": 0, "expired": 0}
        for status, created_at, resolved_at in rows:
            if status in counts:
                counts[status] += 1
                continue
            if resolved_at is None:
                continue
            created = created_at if created_at.tzinfo else created_at.replace(tzinfo=UTC)
            resolved = resolved_at if resolved_at.tzinfo else resolved_at.replace(tzinfo=UTC)
            waits.append(max(0.0, (resolved - created).total_seconds() * 1000))
        waits.sort()

        def percentile(share: float) -> float | None:
            if not waits:
                return None
            index = max(0, min(len(waits) - 1, math.ceil(share * len(waits)) - 1))
            return round(waits[index], 3)

        return {
            "resolved_count": len(waits),
            "pending_count": counts["pending"],
            "expired_count": counts["expired"],
            "median": percentile(0.5),
            "p95": percentile(0.95),
            "max": round(waits[-1], 3) if waits else None,
        }

    def prometheus_metrics_snapshot(self) -> dict[str, object]:
        """Aggregates for /metrics, counted in the database so a scrape reads no rows."""
        now = datetime.now(UTC)
        latency = DecisionRecord.total_latency_ms
        bucket_columns = [
            func.count().filter(latency <= bound * 1000.0) for bound in LATENCY_BUCKETS_SECONDS
        ]
        live = (ApprovalStatus.PENDING.value, ApprovalStatus.APPROVED.value)
        with self.database.session() as db:
            outcome_rows = db.execute(
                select(DecisionRecord.outcome, func.count()).group_by(DecisionRecord.outcome)
            ).all()
            totals = db.execute(
                select(func.count(), func.coalesce(func.sum(latency), 0.0), *bucket_columns)
            ).one()
            pending, expired = db.execute(
                select(
                    func.count().filter(
                        ApprovalRecord.status == ApprovalStatus.PENDING.value,
                        ApprovalRecord.expires_at > now,
                    ),
                    func.count().filter(
                        or_(
                            ApprovalRecord.status == ApprovalStatus.EXPIRED.value,
                            and_(
                                ApprovalRecord.status.in_(live),
                                ApprovalRecord.expires_at <= now,
                            ),
                        )
                    ),
                )
            ).one()

        decisions_by_outcome: dict[str, int] = {"allow": 0, "block": 0, "escalate": 0}
        for outcome, count in outcome_rows:
            key = str(outcome).lower()
            decisions_by_outcome[key] = decisions_by_outcome.get(key, 0) + int(count)
        latency_count, latency_sum_ms, *bucket_values = totals
        return {
            "decisions_by_outcome": decisions_by_outcome,
            "latency_buckets": {
                bound: int(value)
                for bound, value in zip(LATENCY_BUCKETS_SECONDS, bucket_values, strict=True)
            },
            "latency_sum_seconds": max(0.0, float(latency_sum_ms)) / 1000.0,
            "latency_count": int(latency_count),
            "pending_approvals": int(pending),
            "expired_approvals": int(expired),
            "audit_check_failures": self.audit_check_failures(),
        }

    def risk_for_session(self, session_id: UUID) -> list[RiskChange]:
        with self.database.session() as db:
            records = db.scalars(
                select(RiskChangeRecord)
                .where(RiskChangeRecord.session_id == str(session_id))
                .order_by(RiskChangeRecord.created_at, RiskChangeRecord.id)
            ).all()
            return [
                RiskChange(
                    action_id=UUID(record.action_id),
                    session_id=UUID(record.session_id),
                    previous_score=record.previous_score,
                    delta=record.delta,
                    new_score=record.new_score,
                    reason=record.reason,
                    created_at=record.created_at,
                )
                for record in records
            ]

    def recent_activity(self, session_id: UUID, limit: int = 20) -> list[Activity]:
        with self.database.session() as db:
            rows = db.execute(
                select(ActionRecord.tool_name, DecisionRecord.outcome, ToolRecord.category)
                .join(DecisionRecord, DecisionRecord.action_id == ActionRecord.id)
                .outerjoin(ToolRecord, ToolRecord.name == ActionRecord.tool_name)
                .where(ActionRecord.session_id == str(session_id))
                .order_by(ActionRecord.created_at.desc())
                .limit(limit)
            ).all()
            return [
                Activity(
                    tool_name=row.tool_name,
                    outcome=row.outcome,
                    category=row.category or ToolCategory.OTHER.value,
                )
                for row in reversed(rows)
            ]

    def recent_calls(self, session_id: UUID, limit: int = 10) -> list[dict[str, object]]:
        """Tool names + redacted arguments of recent calls (for the LLM judge's context)."""
        with self.database.session() as db:
            rows = db.execute(
                select(ActionRecord.tool_name, ActionRecord.safe_parameters, DecisionRecord.outcome)
                .join(DecisionRecord, DecisionRecord.action_id == ActionRecord.id)
                .where(ActionRecord.session_id == str(session_id))
                .order_by(ActionRecord.created_at.desc())
                .limit(limit)
            ).all()
            return [
                {"tool": row.tool_name, "arguments": row.safe_parameters, "outcome": row.outcome}
                for row in reversed(rows)
            ]

    def count_blocks(self, session_id: UUID) -> int:
        """Blocks that count toward ending the session: every BLOCK except those caused only
        by an expired or stale intent token (``RENEWABLE_TOKEN_CODES``)."""
        with self.database.session() as db:
            return self._count_blocks_in_tx(db, str(session_id))

    def findings_for_session(self, session_id: UUID) -> list[SecurityFinding]:
        with self.database.session() as db:
            records = db.scalars(
                select(SecurityFindingRecord)
                .where(SecurityFindingRecord.session_id == str(session_id))
                .order_by(SecurityFindingRecord.created_at, SecurityFindingRecord.id)
            ).all()
            return [
                SecurityFinding(
                    finding_id=UUID(record.id),
                    kind=FindingKind(record.kind),
                    code=record.code,
                    severity=FindingSeverity(record.severity),
                    confidence=record.confidence,
                    evidence=record.evidence,
                    risk_delta=record.risk_delta,
                    source=record.source,
                    created_at=record.created_at,
                )
                for record in records
            ]

    def record_quarantine(
        self, session_id: UUID, source: str, findings: tuple[SecurityFinding, ...]
    ) -> None:
        """Keep a content-ingress quarantine as session findings (ASGP-98).

        Only the findings are stored (codes, severity, confidence, content-free evidence) and the
        source; never the content. A quarantine has no tool call, so ``action_id`` stays NULL.
        """
        now = datetime.now(UTC)
        with self.database.session() as db:
            for finding in findings:
                db.add(
                    SecurityFindingRecord(
                        id=str(uuid4()),
                        action_id=None,
                        session_id=str(session_id),
                        kind=finding.kind.value,
                        code=finding.code,
                        severity=finding.severity.value,
                        confidence=finding.confidence,
                        evidence=finding.evidence,
                        risk_delta=finding.risk_delta,
                        created_at=now,
                        source=source[:200],
                    )
                )
            db.commit()

    @staticmethod
    def _anchor_record(
        session_id: UUID,
        version: int,
        request: SessionCreate,
        created_at: datetime,
        confirmed_by: str | None = None,
    ) -> IntentAnchorRecord:
        allowed_tools = sorted(request.allowed_tools)
        forbidden_tools = sorted(request.forbidden_tools)
        allowed_paths = list(request.allowed_paths)
        allowed_destinations = sorted(request.allowed_destinations)
        return IntentAnchorRecord(
            id=str(uuid4()),
            session_id=str(session_id),
            version=version,
            intent=request.intent,
            allowed_tools=allowed_tools,
            forbidden_tools=forbidden_tools,
            allowed_paths=allowed_paths,
            allowed_destinations=allowed_destinations,
            canonical_hash=intent_anchor_digest(
                session_id=str(session_id),
                version=version,
                intent=request.intent,
                allowed_tools=allowed_tools,
                forbidden_tools=forbidden_tools,
                allowed_paths=allowed_paths,
                allowed_destinations=allowed_destinations,
            ),
            created_at=created_at,
            confirmed_by=confirmed_by,
        )

    @staticmethod
    def _to_session(record: SessionRecord, anchor: IntentAnchorRecord) -> Session:
        return Session(
            session_id=UUID(record.id),
            intent=anchor.intent,
            allowed_tools=frozenset(anchor.allowed_tools),
            forbidden_tools=frozenset(anchor.forbidden_tools),
            allowed_paths=tuple(anchor.allowed_paths),
            allowed_destinations=frozenset(anchor.allowed_destinations),
            anchor_version=anchor.version,
            risk_score=record.risk_score,
            intent_anchor_hash=anchor.canonical_hash,
            status=SessionStatus(record.status),
            status_reason=record.status_reason,
            requires_intent_token=bool(record.requires_intent_token),
            confirmed_by=anchor.confirmed_by,
            owner=record.owner,
            agent=record.agent,
            created_at=record.created_at,
        )

    @staticmethod
    def _to_agent(record: AgentRecord) -> AgentIdentity:
        return AgentIdentity(
            agent_id=UUID(record.id),
            name=record.name,
            public_key=record.public_key,
            key_name=record.key_name,
            status=AgentStatus(record.status),
            last_sequence=record.last_sequence,
            created_at=record.created_at,
        )
