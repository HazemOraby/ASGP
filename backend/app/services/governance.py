import logging
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from time import perf_counter
from uuid import UUID

import httpx

from app.core.canonical import action_digest
from app.core.logging import redact
from app.domain.actions import ActionRequest, ActionVerification
from app.domain.decisions import DecisionType
from app.domain.policies import Policy
from app.domain.security import FindingKind, FindingSeverity, SecurityFinding
from app.domain.sessions import Session, SessionStatus
from app.domain.tools import ToolDefinition
from app.services.ai import IntentAlignmentService
from app.services.behavior import BehavioralAnalyzer
from app.services.crypto import RequestCryptoVerifier
from app.services.injection import SCAN_GAPS as INJECTION_SCAN_GAPS
from app.services.injection import InjectionDetector
from app.services.intent_tokens import RENEWABLE_TOKEN_CODES, IntentTokenService
from app.services.judge import Judge, JudgeRequest, judge_available
from app.services.notify import ApprovalEvent, ApprovalNotifier
from app.services.policy import PermissionPolicy
from app.services.risk import DecisionLayer, RiskAssessment, RiskEngine
from app.services.store import DatabaseStore
from app.services.timing import PipelineTimer, decision_path, layer_timings

TERMINATION_REASON = "SESSION_TERMINATED_REPEATED_BLOCKS"
PREAPPROVED_REASON = "USER_PREAPPROVED"
logger = logging.getLogger(__name__)
# With any of these findings a pre-approval is not used and the human is asked as usual.
PREAPPROVAL_BLOCKING_FINDINGS = frozenset(
    {FindingKind.PROMPT_INJECTION, FindingKind.BEHAVIOR, FindingKind.PROVIDER_FAILURE}
)


class GovernanceService:
    """Orchestrates the verification pipeline for one proposed tool call.

    Order: session → signed intent token → tool registry → request signature → rules (scope,
    boundaries, policies) → signals (alignment, injection, behavior) → risk score → floors
    (high impact, session) → owner pre-approval → local LLM judge (gray zone only) → human
    approval (ESCALATE).
    Hard-rule failures BLOCK and nothing later can override them; the judge can only tighten,
    or relax an ESCALATE to ALLOW for non-high-impact calls in a non-suspicious session. An
    owner pre-approval can only relax an ESCALATE that the high-impact floor alone caused.
    """

    def __init__(
        self,
        store: DatabaseStore,
        policy: PermissionPolicy,
        risk: RiskEngine,
        crypto: RequestCryptoVerifier,
        alignment: IntentAlignmentService,
        injection: InjectionDetector,
        behavior: BehavioralAnalyzer,
        approval_ttl_seconds: int,
        *,
        max_blocks_per_session: int = 5,
        intent_tokens: IntentTokenService | None = None,
        require_intent_token: bool = False,
        judge: Judge | None = None,
        notifier: ApprovalNotifier | None = None,
    ) -> None:
        self.store = store
        self.policy = policy
        self.risk = risk
        self.crypto = crypto
        self.alignment = alignment
        self.injection = injection
        self.behavior = behavior
        self.approval_ttl_seconds = approval_ttl_seconds
        self.max_blocks_per_session = max_blocks_per_session
        self.intent_tokens = intent_tokens
        self.require_intent_token = require_intent_token
        self.judge = judge
        self.notifier = notifier

    def verify(self, action: ActionRequest, *, actor: str | None = None) -> ActionVerification:
        timer = PipelineTimer()
        with timer.stage("session_validation"):
            session = self.store.get_session(action.session_id)
        if session is None:
            return self._hard_block(action, None, "UNKNOWN_SESSION", timer, actor)
        if session.status is not SessionStatus.ACTIVE:
            return self._hard_block(action, session, "SESSION_NOT_ACTIVE", timer, actor)
        if session.agent is not None and actor is not None and actor != session.agent:
            # Another agent key: it may never act in this session (ASGP-74).
            return self._hard_block(action, session, "SESSION_AGENT_MISMATCH", timer, actor)
        needs_token = (
            session.requires_intent_token
            or self.require_intent_token
            or action.intent_token is not None
        )
        if needs_token:
            with timer.stage("intent_token"):
                check = (
                    self.intent_tokens.verify(action.intent_token, session)
                    if self.intent_tokens is not None
                    else None
                )
            if check is None or not check.valid:
                code = check.code if check else "INTENT_TOKEN_UNVERIFIABLE"
                return self._hard_block(action, session, code, timer, actor)
        with timer.stage("tool_registry"):
            tool = self.store.get_tool(action.tool_name)
        if tool is None:
            return self._hard_block(action, session, "UNREGISTERED_TOOL", timer, actor)

        with timer.stage("cryptographic_verification"):
            crypto_result = self.crypto.verify(action, session, tool, actor)
        if not crypto_result.valid:
            return self._hard_block(action, session, crypto_result.code, timer, actor)

        with timer.stage("policy_evaluation"):
            policies = self.store.policies_for_session(session)
            policy_result = self.policy.evaluate(session, action, policies, tool)
        if not policy_result.allowed:
            return self._hard_block(action, session, policy_result.code, timer, actor)

        with timer.stage("intent_alignment"):
            alignment_score, alignment_findings = self.alignment.analyze(session, action, tool)
        with timer.stage("injection_analysis"):
            injection_findings = self.injection.analyze_parameters(action.parameters)
        with timer.stage("behavior_analysis"):
            behavior_findings = self.behavior.analyze(
                action, self.store.recent_activity(action.session_id), tool
            )
        findings = tuple((*alignment_findings, *injection_findings, *behavior_findings))
        with timer.stage("risk_evaluation"):
            assessment = self.risk.assess(
                session.risk_score,
                tool,
                signal_delta=sum(finding.risk_delta for finding in findings),
                signal_reasons=tuple(finding.code for finding in findings),
            )
        reason_codes = (
            (policy_result.code,)
            if assessment.outcome is DecisionType.ALLOW
            else (assessment.reason_code,)
        )
        # Owner pre-approval: after the floors, before the judge (FR-7.1, FR-7.10).
        with timer.stage("owner_preapproval"):
            preapproval = self._apply_preapproval(
                session, action, tool, assessment, policies, findings
            )
        if preapproval is not assessment:
            assessment = preapproval
            reason_codes = (assessment.reason_code,)
        # The judge decides the gray zone only (ASGP-97): an escalation it could relax. Any
        # other escalation (high impact, injection or behaviour evidence, an unfinished scan, a
        # suspicious session) stays with the person, who must not lose it to a model's block.
        if (
            assessment.outcome is DecisionType.ESCALATE
            and judge_available(self.judge)
            and self._in_gray_zone(session, tool, assessment, findings)
        ):
            assessment, reason_codes, judge_finding = self._consult_judge(
                session, action, tool, assessment, timer, findings
            )
            findings = (*findings, judge_finding)
        return self._record(
            action,
            session,
            assessment,
            reason_codes,
            intent_alignment=alignment_score,
            findings=findings,
            timer=timer,
            actor=actor,
        )

    def _notify_approver(
        self,
        approval_id: UUID,
        action: ActionRequest,
        session: Session | None,
        reason_codes: tuple[str, ...],
    ) -> None:
        """Queue the approval webhook (ASGP-87). It never changes or delays the decision."""
        try:
            assert self.notifier is not None
            self.notifier.notify(
                ApprovalEvent(
                    approval_id=str(approval_id),
                    session_id=str(action.session_id),
                    owner=session.owner if session else None,
                    tool_name=action.tool_name,
                    reason_codes=reason_codes,
                    expires_at=datetime.now(UTC) + timedelta(seconds=self.approval_ttl_seconds),
                )
            )
        except Exception:
            logger.warning("Approval webhook could not be queued; the approval still waits.")

    def _apply_preapproval(
        self,
        session: Session,
        action: ActionRequest,
        tool: ToolDefinition,
        assessment: RiskAssessment,
        policies: list[Policy],
        findings: tuple[SecurityFinding, ...],
    ) -> RiskAssessment:
        """A pre-approval of the session owner may turn a high-impact-only ESCALATE into ALLOW.

        Every condition must hold, otherwise the assessment is returned unchanged:

        - the only reason a human was asked is the high-impact floor (never a BLOCK, a score
          escalation or a suspicious session);
        - the administrator marked the tool pre-approvable;
        - session risk is below the review threshold, before and after this call;
        - there is no injection or behaviour finding, and no signal provider failed;
        - the owner has a live pre-approval for this tool whose pattern matches every
          destination of the call.
        """
        if (
            assessment.outcome is not DecisionType.ESCALATE
            or assessment.decided_by != DecisionLayer.HIGH_IMPACT
            or not tool.preapprovable
            or max(session.risk_score, assessment.current) >= self.risk.SESSION_REVIEW_AT
            or any(finding.kind in PREAPPROVAL_BLOCKING_FINDINGS for finding in findings)
        ):
            return assessment
        policy = self.policy.preapproved(session, action, tool, policies)
        if policy is None:
            return assessment
        return replace(
            assessment,
            outcome=DecisionType.ALLOW,
            reason_code=PREAPPROVED_REASON,
            reason=f"{assessment.reason}; pre-approved by the session owner ({policy.name})",
            decided_by=DecisionLayer.USER_POLICY,
        )

    def _consult_judge(
        self,
        session: Session,
        action: ActionRequest,
        tool: ToolDefinition,
        assessment: RiskAssessment,
        timer: PipelineTimer,
        findings: tuple[SecurityFinding, ...] = (),
    ) -> tuple[RiskAssessment, tuple[str, ...], SecurityFinding]:
        request = JudgeRequest(
            intent=session.intent,
            scope={
                "allowed_tools": sorted(session.allowed_tools),
                "forbidden_tools": sorted(session.forbidden_tools),
                "allowed_paths": list(session.allowed_paths),
                "allowed_destinations": sorted(session.allowed_destinations),
            },
            tool={
                "name": tool.name,
                "description": tool.description,
                "category": tool.category.value,
                "sensitivity": tool.sensitivity.value,
                "high_impact": tool.is_high_impact,
            },
            arguments=action.parameters,
            history=self.store.recent_calls(action.session_id),
        )
        try:
            with timer.stage("llm_judge"):
                verdict = self.judge.judge(request)
        except Exception as error:  # fail closed: any judge failure keeps the human in the loop
            detail = (
                f"HTTP {error.response.status_code}"
                if isinstance(error, httpx.HTTPStatusError)
                else type(error).__name__
            )
            logger.warning(
                "Local LLM judge '%s' unavailable (%s); failing closed to ESCALATE.",
                self.judge.name,
                detail,
            )
            return (
                assessment,
                (assessment.reason_code, "JUDGE_UNAVAILABLE"),
                self._judge_finding(
                    "JUDGE_UNAVAILABLE",
                    FindingSeverity.MEDIUM,
                    "Judge failed or returned invalid output; escalated to a human.",
                ),
            )
        evidence = verdict.reason[:500]
        if verdict.verdict == "block":
            blocked = replace(
                assessment,
                outcome=DecisionType.BLOCK,
                reason_code="JUDGE_BLOCK",
                decided_by=DecisionLayer.JUDGE,
            )
            return (
                blocked,
                ("JUDGE_BLOCK",),
                self._judge_finding("JUDGE_BLOCK", FindingSeverity.HIGH, evidence),
            )
        # Checked again here, so the judge can never relax a call outside the gray zone even if
        # a caller consults it directly.
        if verdict.verdict == "allow" and self._in_gray_zone(session, tool, assessment, findings):
            allowed = replace(
                assessment,
                outcome=DecisionType.ALLOW,
                reason_code="JUDGE_ALLOW",
                decided_by=DecisionLayer.JUDGE,
            )
            return (
                allowed,
                ("JUDGE_ALLOW",),
                self._judge_finding("JUDGE_ALLOW", FindingSeverity.LOW, evidence),
            )
        code = "JUDGE_ALLOW_NOT_PERMITTED" if verdict.verdict == "allow" else "JUDGE_ESCALATE"
        return (
            assessment,
            (assessment.reason_code, code),
            self._judge_finding(code, FindingSeverity.LOW, evidence),
        )

    def _in_gray_zone(
        self,
        session: Session,
        tool: ToolDefinition,
        assessment: RiskAssessment,
        findings: tuple[SecurityFinding, ...],
    ) -> bool:
        """A plain score-decided escalation the judge may relax.

        Injection or behaviour evidence, an injection scan that could not finish, high impact, or
        a suspicious session always keep the human in the loop. "Suspicious" counts this call
        too: a call whose own signals take the session to the review threshold is not relaxed
        (ASGP-90), the same condition as the owner pre-approval.
        """
        return (
            assessment.decided_by == DecisionLayer.SCORE
            and not tool.is_high_impact
            and max(session.risk_score, assessment.current) < self.risk.SESSION_REVIEW_AT
            and not any(
                finding.kind in {FindingKind.PROMPT_INJECTION, FindingKind.BEHAVIOR}
                or finding.code in INJECTION_SCAN_GAPS
                for finding in findings
            )
        )

    @staticmethod
    def _judge_finding(code: str, severity: FindingSeverity, evidence: str) -> SecurityFinding:
        return SecurityFinding(
            kind=FindingKind.JUDGE,
            code=code,
            severity=severity,
            confidence=0.5,
            evidence=evidence or "No reason given.",
            risk_delta=0,
        )

    def _hard_block(
        self,
        action: ActionRequest,
        session: Session | None,
        reason_code: str,
        timer: PipelineTimer,
        actor: str | None,
    ) -> ActionVerification:
        with timer.stage("risk_evaluation"):
            assessment = self.risk.hard_block(
                session.risk_score if session else 0,
                reason_code,
                suspicious=reason_code not in RENEWABLE_TOKEN_CODES,
            )
        return self._record(action, session, assessment, (reason_code,), timer=timer, actor=actor)

    def _record(
        self,
        action: ActionRequest,
        session: Session | None,
        assessment: RiskAssessment,
        reason_codes: tuple[str, ...],
        *,
        intent_alignment: float | None = None,
        findings: tuple[SecurityFinding, ...] = (),
        timer: PipelineTimer,
        actor: str | None,
    ) -> ActionVerification:
        digest = action_digest(
            session_id=str(action.session_id),
            action_id=str(action.action_id),
            tool_name=action.tool_name,
            parameters=action.parameters,
        )
        audit_started = perf_counter()
        approval_id, decision_created, assessment, reason_codes = self.store.record_decision(
            action,
            assessment,
            reason_codes,
            redact(action.parameters),
            action_digest=digest,
            approval_ttl_seconds=self.approval_ttl_seconds,
            intent_alignment=intent_alignment,
            findings=findings,
            stage_timings_ms=timer.timings_ms,
            total_latency_ms=timer.elapsed_ms,
            intent_anchor_version=session.anchor_version if session else None,
            intent_anchor_hash=session.intent_anchor_hash if session else None,
            actor=actor,
            max_blocks_per_session=self.max_blocks_per_session if session is not None else None,
            termination_reason=TERMINATION_REASON if session is not None else None,
        )
        # t_audit_db: the decision, audit event and approval written in one transaction.
        layers = layer_timings(timer.timings_ms, (perf_counter() - audit_started) * 1_000)
        path = decision_path(timer.timings_ms)
        if approval_id is not None and decision_created and self.notifier is not None:
            self._notify_approver(approval_id, action, session, reason_codes)
        total_latency_ms = timer.elapsed_ms
        if decision_created:
            self.store.update_decision_latency(
                action.action_id, total_latency_ms, layer_timings_ms=layers, path=path
            )
        deciding_layer = str(assessment.decided_by)
        safe_tool = action.tool_name.replace("\r", "").replace("\n", "")
        logger.info(
            "Action verified: tool=%s outcome=%s deciding_layer=%s",
            safe_tool,
            assessment.outcome.value,
            deciding_layer,
            extra={
                "session_id": str(action.session_id),
                "decision": assessment.outcome.value,
                "deciding_layer": deciding_layer,
            },
        )
        return ActionVerification(
            action_id=action.action_id,
            outcome=assessment.outcome.value,
            reason_codes=reason_codes,
            approval_id=approval_id,
            risk_before=assessment.previous,
            risk_delta=assessment.delta,
            risk_after=assessment.current,
            intent_alignment=intent_alignment,
            findings=findings,
            stage_timings_ms=timer.timings_ms,
            total_latency_ms=total_latency_ms,
            layer_timings_ms=layers,
            path=path,
            action_risk=assessment.action_risk,
            decided_by=assessment.decided_by,
            intent_anchor_version=session.anchor_version if session else None,
        )
