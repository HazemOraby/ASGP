"""Framework-agnostic interception core used by every adapter (DESIGN.md §9).

``ToolGuard`` turns "the agent wants to call tool X with arguments Y" into an ASGP decision and
enforces the rules adapters must not break:

- **Fail closed:** if the gateway is unreachable or answers badly, the decision is BLOCK.
- **Never edit arguments:** the guard only allows a call as-is or refuses it.
- **Decision cache by call ID:** frameworks that re-run interceptors (LangGraph resume) get the
  same decision back instead of a second verification, audit entry and judge call.
- **Repeated blocks end the run:** after ``max_blocks`` blocks, ``RunTerminated`` is raised on
  the next call (repeated blocks usually mean the agent is being steered by an injection).
- **Outages are not policy blocks:** when ASGP is unreachable or rate limiting, the call is still
  blocked, but with ``ASGP_UNAVAILABLE`` / ``ASGP_RATE_LIMITED`` and counted separately. Only
  ``max_unavailable`` *consecutive* failures end the run; one successful verification resets
  the count. A request ASGP refuses outright (``4xx``) or an unexpected error is not an outage:
  it counts toward ``max_blocks``.
- **Optional result scanning:** tool output can be passed through content ingress before the
  model sees it; a quarantined or unscannable result is withheld.
"""

import base64
import binascii
import json
import logging
import threading
import time
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any, Literal, Protocol
from uuid import UUID, uuid4

import httpx

from asgp_sdk.client import ContentGuard, Verifier
from asgp_sdk.contracts import (
    ActionRequest,
    ApprovalResult,
    ApprovalState,
    ContentDisposition,
    ContentIngressRequest,
    DecisionOutcome,
)
from asgp_sdk.exceptions import (
    ActionBlocked,
    ApprovalTimeout,
    ASGPError,
    RateLimited,
    RequestRejected,
    VerificationUnavailable,
)

logger = logging.getLogger("asgp_sdk")

BLOCK_PREFIX = "Blocked by ASGP"
ApprovalPoll = Literal["approved", "rejected", "pending"]

UNAVAILABLE = "ASGP_UNAVAILABLE"
RATE_LIMITED = "ASGP_RATE_LIMITED"
REQUEST_REJECTED = "ASGP_REQUEST_REJECTED"
VERIFICATION_ERROR = "ASGP_VERIFICATION_ERROR"
RUN_TERMINATED = "RUN_TERMINATED"
RUN_TERMINATED_UNAVAILABLE = "RUN_TERMINATED_ASGP_UNAVAILABLE"

APPROVAL_TIMEOUT = "APPROVAL_TIMEOUT"
APPROVAL_REJECTED = "APPROVAL_REJECTED"
APPROVAL_EXPIRED = "APPROVAL_EXPIRED"


@dataclass(frozen=True)
class ApprovalOutcome:
    """How the human approval of an escalated call ended (or that it is still pending)."""

    status: Literal["approved", "pending", "denied"]
    reason_code: str | None = None
    """Why it was denied: ``APPROVAL_TIMEOUT``, ``APPROVAL_REJECTED``, ``APPROVAL_EXPIRED``,
    ``APPROVAL_CONSUMED``, ``APPROVAL_ACTION_MISMATCH`` or ``ASGP_UNAVAILABLE``."""
    detail: str = ""

    @property
    def approved(self) -> bool:
        return self.status == "approved"

    @property
    def message(self) -> str:
        """``Blocked by ASGP: <code>``, followed by what happened and what to do next."""
        text = f"{BLOCK_PREFIX}: {self.reason_code or 'APPROVAL_PENDING'}"
        return f"{text}. {self.detail}" if self.detail else text


INTENT_TOKEN_CODES = (
    "INTENT_TOKEN_MISSING",
    "INTENT_TOKEN_MALFORMED",
    "INTENT_TOKEN_INVALID_SIGNATURE",
    "INTENT_TOKEN_SESSION_MISMATCH",
    "INTENT_TOKEN_EXPIRED",
)
"""Reason codes of ``ToolGuard.check_intent``; the same codes the backend uses per call."""


@dataclass(frozen=True)
class IntentCheck:
    """Whether the guard holds a usable intent token, checked locally before a run starts."""

    valid: bool
    reason_code: str
    """``INTENT_TOKEN_VALID`` or one of ``INTENT_TOKEN_CODES``."""
    signature_checked: bool = False
    expires_at: int | None = None
    """Unix time the token expires (from its payload), when it could be read."""

    @property
    def message(self) -> str:
        explain = {
            "INTENT_TOKEN_MISSING": "no intent token: a human must confirm the intent first",
            "INTENT_TOKEN_MALFORMED": "the intent token cannot be read",
            "INTENT_TOKEN_INVALID_SIGNATURE": "the intent token was not signed by this ASGP",
            "INTENT_TOKEN_SESSION_MISMATCH": "the intent token belongs to another session",
            "INTENT_TOKEN_EXPIRED": "the intent token has expired: request a new one",
        }
        return (
            f"{BLOCK_PREFIX}: {self.reason_code}. "
            f"{explain.get(self.reason_code, 'the intent token is not usable')}; "
            "the run did not start."
        )


def _b64url(text: str) -> bytes:
    return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))


class RunTerminated(ASGPError):
    """The run hit a limit; the agent must stop.

    ``reason_code`` is ``RUN_TERMINATED`` after too many blocks, or
    ``RUN_TERMINATED_ASGP_UNAVAILABLE`` after too many consecutive outages.
    """

    def __init__(self, message: str, reason_code: str = RUN_TERMINATED) -> None:
        self.reason_code = reason_code
        super().__init__(message)


def classify_failure(error: Exception) -> tuple[str, bool]:
    """Map a verification failure to ``(reason_code, is_outage)``."""
    if isinstance(error, RateLimited):
        return RATE_LIMITED, True
    if isinstance(error, RequestRejected):
        return REQUEST_REJECTED, False
    if isinstance(error, httpx.HTTPStatusError):  # verifiers that raise httpx errors directly
        status = error.response.status_code
        if status == 429:
            return RATE_LIMITED, True
        return (UNAVAILABLE, True) if status >= 500 else (REQUEST_REJECTED, False)
    if isinstance(error, VerificationUnavailable | httpx.TransportError | OSError):
        return UNAVAILABLE, True
    return VERIFICATION_ERROR, False


class ApprovalClient(Protocol):
    def get_approval(self, approval_id: UUID) -> ApprovalResult: ...

    def consume_approval(self, approval_id: UUID, action_id: UUID) -> None: ...

    def wait_for_approval(
        self, approval_id: UUID, action_id: UUID, *, max_wait_seconds: float = ...
    ) -> None: ...


@dataclass(frozen=True)
class GuardDecision:
    outcome: DecisionOutcome
    reason_codes: tuple[str, ...]
    action_id: UUID
    tool_name: str
    approval_id: UUID | None = None
    call_id: str | None = None
    unavailable: bool = False
    """True when ASGP could not decide (outage or rate limit), not a policy decision."""

    @property
    def allowed(self) -> bool:
        return self.outcome is DecisionOutcome.ALLOW

    @property
    def message(self) -> str:
        return f"{BLOCK_PREFIX}: {', '.join(self.reason_codes) or 'BLOCKED'}"


class ToolGuard:
    def __init__(
        self,
        verifier: Verifier,
        *,
        session_id: UUID | str,
        intent_token: str | None = None,
        content_guard: ContentGuard | None = None,
        max_blocks: int = 5,
        max_unavailable: int = 10,
        approval_timeout_seconds: float = 300,
    ) -> None:
        self.verifier = verifier
        self.session_id = UUID(str(session_id))
        self.intent_token = intent_token
        self.content_guard = content_guard
        self.max_blocks = max_blocks
        self.max_unavailable = max_unavailable
        self.approval_timeout_seconds = approval_timeout_seconds
        self.blocks = 0
        self.unavailable = 0
        """Consecutive calls ASGP could not decide; reset by any decision ASGP makes."""
        self._cache: dict[str, GuardDecision] = {}
        self._lock = threading.Lock()

    @property
    def terminated(self) -> bool:
        return self.blocks >= self.max_blocks or self.unavailable >= self.max_unavailable

    def ensure_running(self) -> None:
        if self.blocks >= self.max_blocks:
            raise RunTerminated(f"ASGP stopped this run after {self.blocks} blocked tool calls")
        if self.unavailable >= self.max_unavailable:
            raise RunTerminated(
                f"ASGP is unavailable: stopped this run after {self.unavailable} tool calls in a "
                "row could not be verified (none of them ran)",
                RUN_TERMINATED_UNAVAILABLE,
            )

    # --- start of a run ---------------------------------------------------------------------

    def check_intent(
        self, public_key: str | None = None, *, now: float | None = None
    ) -> IntentCheck:
        """Check, without calling ASGP, that the intent token can authorize calls (ASGP-47).

        Catches a missing, unreadable, expired or other-session token before the model starts,
        instead of one blocked call at a time. With ``public_key`` (base64, from
        ``GET /intents/public-key``) the Ed25519 signature is verified as well. The backend still
        checks every call, including whether the token matches the session's current intent.
        """
        token = self.intent_token
        if not token:
            return IntentCheck(False, "INTENT_TOKEN_MISSING")
        parts = token.split(".")
        if len(parts) != 3 or parts[0] != "v1":
            return IntentCheck(False, "INTENT_TOKEN_MALFORMED")
        try:
            body, signature = _b64url(parts[1]), _b64url(parts[2])
            payload = json.loads(body)
        except (binascii.Error, ValueError):
            return IntentCheck(False, "INTENT_TOKEN_MALFORMED")
        if not isinstance(payload, dict):
            return IntentCheck(False, "INTENT_TOKEN_MALFORMED")
        expires = payload.get("exp")
        expires_at = expires if isinstance(expires, int) else None
        checked = False
        if public_key is not None:
            from cryptography.exceptions import InvalidSignature
            from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey

            try:
                key = Ed25519PublicKey.from_public_bytes(base64.b64decode(public_key))
                key.verify(signature, b"v1." + body)
            except (InvalidSignature, ValueError, binascii.Error):
                return IntentCheck(False, "INTENT_TOKEN_INVALID_SIGNATURE", False, expires_at)
            checked = True
        if payload.get("sid") != str(self.session_id):
            return IntentCheck(False, "INTENT_TOKEN_SESSION_MISMATCH", checked, expires_at)
        current = time.time() if now is None else now
        if expires_at is None or expires_at <= int(current):
            return IntentCheck(False, "INTENT_TOKEN_EXPIRED", checked, expires_at)
        return IntentCheck(True, "INTENT_TOKEN_VALID", checked, expires_at)

    def require_intent(self, public_key: str | None = None) -> IntentCheck:
        """``check_intent``, raising ``RunTerminated`` (with the reason code) if not usable.

        Call it before starting an agent run; the LangChain middleware does this for you with
        ``require_intent=True``.
        """
        result = self.check_intent(public_key)
        if not result.valid:
            raise RunTerminated(result.message, result.reason_code)
        return result

    def check(
        self, tool_name: str, arguments: Mapping[str, Any] | None, *, call_id: str | None = None
    ) -> GuardDecision:
        """Return the gateway decision for one proposed call (cached per call ID)."""
        if call_id is not None:
            with self._lock:
                cached = self._cache.get(call_id)
            if cached is not None:
                return cached
        self.ensure_running()
        action_id = uuid4()
        try:
            parameters = json.loads(json.dumps(dict(arguments or {}), default=str))
            result = self.verifier.verify(
                ActionRequest(
                    action_id=action_id,
                    session_id=self.session_id,
                    tool_name=tool_name,
                    parameters=parameters,
                    intent_token=self.intent_token,
                )
            )
            decision = GuardDecision(
                outcome=result.outcome,
                reason_codes=result.reason_codes,
                action_id=result.action_id,
                tool_name=tool_name,
                approval_id=result.approval_id,
                call_id=call_id,
            )
        except Exception as error:  # fail closed on any verification problem
            reason, outage = classify_failure(error)
            decision = GuardDecision(
                outcome=DecisionOutcome.BLOCK,
                reason_codes=(reason,),
                action_id=action_id,
                tool_name=tool_name,
                call_id=call_id,
                unavailable=outage,
            )
        with self._lock:
            if decision.unavailable:
                self.unavailable += 1
            else:
                self.unavailable = 0
                if decision.outcome is DecisionOutcome.BLOCK:
                    self.blocks += 1
            if call_id is not None:
                self._cache[call_id] = decision
        return decision

    # --- approvals --------------------------------------------------------------------

    def approval_denied(self, reason_code: str) -> ApprovalOutcome:
        """A denied outcome whose message says what happened and how to proceed."""
        details = {
            APPROVAL_TIMEOUT: (
                "A human approval was requested, but nobody approved it within "
                f"{self.approval_timeout_seconds:g} s, so the call did not run. Open Approvals "
                "in the ASGP dashboard, retry the call, and approve the new request while it "
                "waits."
            ),
            APPROVAL_REJECTED: "A human rejected this call in the ASGP dashboard; it did not run.",
            APPROVAL_EXPIRED: (
                "The approval request expired in ASGP before anyone approved it; the call did "
                "not run. Retry the call to request approval again."
            ),
        }
        return ApprovalOutcome("denied", reason_code, details.get(reason_code, ""))

    def resolve_approval(self, decision: GuardDecision) -> ApprovalOutcome:
        """Block until a human resolves the approval (or the wait times out).

        Approved only if the approval was granted and consumed for this exact action.
        """
        waiter = getattr(self.verifier, "wait_for_approval", None)
        if decision.approval_id is None or waiter is None:
            return self.approval_denied("ASGP_UNAVAILABLE")
        logger.info(
            "Tool call %s waits up to %g s for human approval %s (action %s)",
            decision.tool_name,
            self.approval_timeout_seconds,
            decision.approval_id,
            decision.action_id,
        )
        try:
            waiter(
                decision.approval_id,
                decision.action_id,
                max_wait_seconds=self.approval_timeout_seconds,
            )
        except ApprovalTimeout:
            return self.approval_denied(APPROVAL_TIMEOUT)
        except ActionBlocked as error:  # rejected, expired or already consumed
            return self.approval_denied(
                error.reason_codes[0] if error.reason_codes else APPROVAL_REJECTED
            )
        except Exception:  # gateway failure or binding mismatch -> do not run
            return self.approval_denied("ASGP_UNAVAILABLE")
        return ApprovalOutcome("approved")

    def wait_for_approval(self, decision: GuardDecision) -> bool:
        """Block until a human resolves the approval. True only if approved and consumed."""
        return self.resolve_approval(decision).approved

    def check_approval(self, decision: GuardDecision) -> ApprovalOutcome:
        """One non-blocking look at the approval; consumes it if approved."""
        getter = getattr(self.verifier, "get_approval", None)
        consumer = getattr(self.verifier, "consume_approval", None)
        if decision.approval_id is None or getter is None or consumer is None:
            return self.approval_denied("ASGP_UNAVAILABLE")
        try:
            approval = getter(decision.approval_id)
        except Exception:
            return self.approval_denied("ASGP_UNAVAILABLE")
        if approval.action_id != decision.action_id:
            return self.approval_denied("APPROVAL_ACTION_MISMATCH")
        if approval.status is ApprovalState.PENDING:
            return ApprovalOutcome("pending")
        if approval.status is not ApprovalState.APPROVED:
            return self.approval_denied(f"APPROVAL_{approval.status.value.upper()}")
        try:
            consumer(decision.approval_id, decision.action_id)
        except Exception:
            return self.approval_denied("ASGP_UNAVAILABLE")
        return ApprovalOutcome("approved")

    def poll_approval(self, decision: GuardDecision) -> ApprovalPoll:
        """One non-blocking look at the approval; consumes it if approved."""
        outcome = self.check_approval(decision)
        return "rejected" if outcome.status == "denied" else outcome.status

    # --- results ----------------------------------------------------------------------

    def scan_result(self, text: str, *, source: str) -> str:
        if self.content_guard is None or not text:
            return text
        try:
            result = self.content_guard.ingest_content(
                ContentIngressRequest(
                    session_id=self.session_id, content=text[:100_000], source=source[:120]
                )
            )
        except Exception:
            return "[ASGP withheld this tool output: content scanning unavailable]"
        if result.disposition is ContentDisposition.QUARANTINED or result.safe_content is None:
            codes = ", ".join(finding.code for finding in result.findings) or "SUSPICIOUS"
            return f"[ASGP quarantined this tool output: {codes}]"
        return result.safe_content
