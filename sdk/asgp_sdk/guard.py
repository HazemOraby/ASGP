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
- **An expired or stale intent token is not a policy block either:** ASGP blocks every call with
  ``INTENT_TOKEN_EXPIRED`` / ``INTENT_TOKEN_STALE`` until the session owner issues a new token.
  Those blocks (and ``INTENT_TOKEN_UNAVAILABLE`` when a token provider cannot read the token)
  tell the model what the user must do, are not counted toward ``max_blocks`` and are not
  cached. With a token provider (``intent_token=IntentTokenFile(...)`` or any callable) the
  next call picks up the new token without a restart. The backend checks the token before it
  looks at the tool or its arguments, so these blocks cannot be used to dodge ``max_blocks``.
- **Optional result scanning:** tool output can be passed through content ingress before the
  model sees it; a quarantined or unscannable result is withheld.
- **Measured overhead (KPI):** every decision carries the round trip the agent waited for
  (``client_latency_ms``: signing, HTTP and retries) next to the backend's own pipeline time
  (``server_latency_ms``), and every resolved approval carries how long the agent waited
  (``ApprovalOutcome.waited_ms``). ``on_decision`` / ``on_approval`` hooks let a harness collect
  them; a failing hook is logged and never changes a decision.
"""

import asyncio
import base64
import binascii
import inspect
import json
import logging
import threading
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field, replace
from typing import Any, Literal, Protocol
from uuid import UUID, uuid4

import httpx

from asgp_sdk.client import AsyncContentGuard, AsyncVerifier, ContentGuard, Verifier
from asgp_sdk.contracts import (
    ActionRequest,
    ApprovalResult,
    ApprovalState,
    ContentDisposition,
    ContentIngressRequest,
    ContentIngressResult,
    DecisionOutcome,
    IntentPublicKeyResult,
    VerificationResult,
)
from asgp_sdk.exceptions import (
    ActionBlocked,
    ApprovalTimeout,
    ASGPError,
    IntentTokenUnavailable,
    RateLimited,
    RequestRejected,
    VerificationUnavailable,
)
from asgp_sdk.tokens import (
    INTENT_TOKEN_UNAVAILABLE,
    RENEWABLE_TOKEN_CODES,
    TOKEN_RENEWAL_DETAILS,
    IntentTokenSource,
    resolve_intent_token,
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

    status: Literal["approved", "granted", "pending", "denied", "unavailable"]
    """``unavailable``: ASGP could not be asked (outage); the approval may still be granted, so a
    caller may look again. It never lets the call run on its own. ``granted``: a human approved,
    but the approval is not consumed yet (``check_approval(..., consume=False)``); only
    ``approved`` (granted and consumed) lets the call run."""
    reason_code: str | None = None
    """Why it was denied: ``APPROVAL_TIMEOUT``, ``APPROVAL_REJECTED``, ``APPROVAL_EXPIRED``,
    ``APPROVAL_CONSUMED``, ``APPROVAL_ACTION_MISMATCH`` or ``ASGP_UNAVAILABLE``."""
    detail: str = ""
    waited_ms: float | None = field(default=None, compare=False)
    """How long the agent waited for the human, as the agent saw it (set by the waiting calls)."""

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
    "INTENT_TOKEN_UNAVAILABLE",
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
            "INTENT_TOKEN_UNAVAILABLE": "the intent token could not be read (file or provider)",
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


def _elapsed_ms(started: float) -> float:
    return round((time.perf_counter() - started) * 1000, 3)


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
    needs_new_token: bool = False
    """True when the call was blocked only because the intent token must be renewed
    (expired, stale or unreadable). Not counted toward ``max_blocks``."""
    client_latency_ms: float | None = field(default=None, compare=False)
    """What the agent waited for this decision: signing, HTTP round trip and retries."""
    server_latency_ms: float | None = field(default=None, compare=False)
    """The backend's own pipeline time (``total_latency_ms``); None if it never answered."""

    @property
    def allowed(self) -> bool:
        return self.outcome is DecisionOutcome.ALLOW

    @property
    def message(self) -> str:
        """``Blocked by ASGP: <codes>``; token blocks add what the user must do next."""
        text = f"{BLOCK_PREFIX}: {', '.join(self.reason_codes) or 'BLOCKED'}"
        detail = (
            TOKEN_RENEWAL_DETAILS.get(self.reason_codes[0])
            if self.needs_new_token and self.reason_codes
            else None
        )
        return f"{text}. {detail}" if detail else text


@dataclass
class _PendingCheck:
    """A check between "decided to ask ASGP" and "got the answer" (shared by sync and async)."""

    tool_name: str
    call_id: str | None
    action_id: UUID
    started: float
    request: ActionRequest | None = None


async def _call(function: Callable[..., Any], *args: Any) -> Any:
    """Await ``function`` if it is async; run a sync one in a worker thread."""
    if inspect.iscoroutinefunction(function):
        return await function(*args)
    return await asyncio.to_thread(function, *args)


def _request_of(step: _PendingCheck) -> ActionRequest:
    if step.request is None:  # fail closed; _begin_check always builds one
        raise RuntimeError("no action request to verify")
    return step.request


def _discard(value: object) -> None:
    """Close a coroutine that will never be awaited (an async client used from sync code)."""
    close = getattr(value, "close", None)
    if callable(close):
        close()


class ToolGuard:
    def __init__(
        self,
        verifier: Verifier | AsyncVerifier,
        *,
        session_id: UUID | str,
        intent_token: IntentTokenSource = None,
        content_guard: ContentGuard | AsyncContentGuard | None = None,
        max_blocks: int = 5,
        max_unavailable: int = 10,
        approval_timeout_seconds: float = 300,
        on_decision: Callable[[GuardDecision], None] | None = None,
        on_approval: Callable[[GuardDecision, ApprovalOutcome], None] | None = None,
    ) -> None:
        self.verifier = verifier
        self.session_id = UUID(str(session_id))
        self.intent_token = intent_token
        """A fixed token, or a provider called before every verification (``IntentTokenFile``)."""
        self.content_guard = content_guard
        self.max_blocks = max_blocks
        self.max_unavailable = max_unavailable
        self.approval_timeout_seconds = approval_timeout_seconds
        self.on_decision = on_decision
        self.on_approval = on_approval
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
        self,
        public_key: str | IntentPublicKeyResult | Mapping[str, str] | None = None,
        *,
        now: float | None = None,
    ) -> IntentCheck:
        """Check, without calling ASGP, that the intent token can authorize calls (ASGP-47).

        Catches a missing, unreadable, expired or other-session token before the model starts,
        instead of one blocked call at a time. With ``public_key`` (base64, a ``kid`` mapping, or
        ``IntentPublicKeyResult`` from ``GET /intents/public-key``) the Ed25519 signature is
        verified as well, selecting the key by ``kid`` when multiple keys are supplied. The
        backend still checks every call, including whether the token matches the session's
        current intent.
        """
        try:
            token = resolve_intent_token(self.intent_token)  # a fixed token or a provider
        except IntentTokenUnavailable:
            return IntentCheck(False, INTENT_TOKEN_UNAVAILABLE)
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

            # Keys this token may be signed with. A token without a kid predates key rotation
            # (ASGP-65): the backend checks it against its current key; with a plain mapping of
            # kid -> key there is no "current", so every listed key is tried and only a valid
            # signature passes.
            candidates: list[str]
            raw_kid = payload.get("kid")
            kid = raw_kid if isinstance(raw_kid, str) and raw_kid else None
            if isinstance(public_key, IntentPublicKeyResult):
                found = public_key.key_for(kid) if kid else public_key.public_key
                if found is None:
                    return IntentCheck(False, "INTENT_TOKEN_UNKNOWN_KEY", False, expires_at)
                candidates = [found]
            elif isinstance(public_key, Mapping):
                if kid:
                    found = public_key.get(kid)
                    candidates = [found] if found else []
                else:
                    candidates = [value for value in public_key.values() if value]
                if not candidates:
                    return IntentCheck(False, "INTENT_TOKEN_UNKNOWN_KEY", False, expires_at)
            else:
                candidates = [public_key]

            def _signed_by(key_b64: str) -> bool:
                try:
                    key = Ed25519PublicKey.from_public_bytes(base64.b64decode(key_b64))
                    key.verify(signature, b"v1." + body)
                except (InvalidSignature, ValueError, binascii.Error):
                    return False
                return True

            if not any(_signed_by(candidate) for candidate in candidates):
                return IntentCheck(False, "INTENT_TOKEN_INVALID_SIGNATURE", False, expires_at)
            checked = True
        if payload.get("sid") != str(self.session_id):
            return IntentCheck(False, "INTENT_TOKEN_SESSION_MISMATCH", checked, expires_at)
        current = time.time() if now is None else now
        if expires_at is None or expires_at <= int(current):
            return IntentCheck(False, "INTENT_TOKEN_EXPIRED", checked, expires_at)
        return IntentCheck(True, "INTENT_TOKEN_VALID", checked, expires_at)

    def require_intent(
        self, public_key: str | IntentPublicKeyResult | Mapping[str, str] | None = None
    ) -> IntentCheck:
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
        step = self._begin_check(tool_name, arguments, call_id)
        if isinstance(step, GuardDecision):
            return step
        try:
            result = self.verifier.verify(_request_of(step))
            if not isinstance(result, VerificationResult):  # an async verifier: use acheck
                _discard(result)
                raise TypeError("this verifier is async; call ToolGuard.acheck")
        except Exception as error:  # fail closed on any verification problem
            return self._finish_check(step, error=error)
        return self._finish_check(step, result=result)

    async def acheck(
        self, tool_name: str, arguments: Mapping[str, Any] | None, *, call_id: str | None = None
    ) -> GuardDecision:
        """``check`` for async code (ASGP-48): awaits an async verifier (``AsyncASGPClient``).

        A sync verifier is run in a worker thread, so existing verifiers keep working.
        """
        step = self._begin_check(tool_name, arguments, call_id)
        if isinstance(step, GuardDecision):
            return step
        try:
            result = await _call(self.verifier.verify, _request_of(step))
        except Exception as error:  # fail closed on any verification problem
            return self._finish_check(step, error=error)
        return self._finish_check(step, result=result)

    def _begin_check(
        self, tool_name: str, arguments: Mapping[str, Any] | None, call_id: str | None
    ) -> "GuardDecision | _PendingCheck":
        """Everything before the verifier is asked: cache, run limits, token, request."""
        if call_id is not None:
            with self._lock:
                cached = self._cache.get(call_id)
            if cached is not None:
                return cached
        self.ensure_running()
        action_id = uuid4()
        started = time.perf_counter()
        pending = _PendingCheck(tool_name, call_id, action_id, started)
        try:
            token = resolve_intent_token(self.intent_token)
        except Exception as error:  # fail closed: without a readable token nothing is sent
            logger.warning("Tool call %s blocked: intent token unavailable (%s)", tool_name, error)
            # Not sent to ASGP, so neither counter changes, and it is not cached: the same call
            # ID is verified again once the token can be read.
            return self._token_unavailable(pending)
        try:
            parameters = json.loads(json.dumps(dict(arguments or {}), default=str))
            pending.request = ActionRequest(
                action_id=action_id,
                session_id=self.session_id,
                tool_name=tool_name,
                parameters=parameters,
                intent_token=token,
            )
        except Exception as error:  # fail closed: a call that cannot be described is blocked
            return self._finish_check(pending, error=error)
        return pending

    def _token_unavailable(self, pending: "_PendingCheck") -> GuardDecision:
        decision = GuardDecision(
            outcome=DecisionOutcome.BLOCK,
            reason_codes=(INTENT_TOKEN_UNAVAILABLE,),
            action_id=pending.action_id,
            tool_name=pending.tool_name,
            call_id=pending.call_id,
            needs_new_token=True,
            client_latency_ms=_elapsed_ms(pending.started),
        )
        self._notify(self.on_decision, decision)
        return decision

    def _finish_check(
        self,
        pending: "_PendingCheck",
        *,
        result: Any = None,
        error: Exception | None = None,
    ) -> GuardDecision:
        """Turn the verifier's answer (or failure) into a decision and update the counters."""
        if isinstance(error, IntentTokenUnavailable):  # a token provider failed: nothing sent
            return self._token_unavailable(pending)
        if error is not None:
            reason, outage = classify_failure(error)
            decision = GuardDecision(
                outcome=DecisionOutcome.BLOCK,
                reason_codes=(reason,),
                action_id=pending.action_id,
                tool_name=pending.tool_name,
                call_id=pending.call_id,
                unavailable=outage,
                client_latency_ms=_elapsed_ms(pending.started),
            )
        else:
            decision = GuardDecision(
                outcome=result.outcome,
                reason_codes=result.reason_codes,
                action_id=result.action_id,
                tool_name=pending.tool_name,
                approval_id=result.approval_id,
                call_id=pending.call_id,
                needs_new_token=(
                    result.outcome is DecisionOutcome.BLOCK
                    and bool(result.reason_codes)
                    and set(result.reason_codes) <= RENEWABLE_TOKEN_CODES
                ),
                client_latency_ms=_elapsed_ms(pending.started),
                server_latency_ms=result.total_latency_ms,
            )
        if decision.needs_new_token:
            logger.warning(
                "Tool call %s blocked with %s: the session owner must issue a new intent token",
                pending.tool_name,
                decision.reason_codes[0],
            )
        with self._lock:
            if decision.unavailable:
                self.unavailable += 1
            else:
                self.unavailable = 0
                if decision.outcome is DecisionOutcome.BLOCK and not decision.needs_new_token:
                    self.blocks += 1
            # A token block is not cached, so the same call can succeed once the token is renewed.
            if pending.call_id is not None and not decision.needs_new_token:
                self._cache[pending.call_id] = decision
        self._notify(self.on_decision, decision)
        return decision

    @staticmethod
    def _notify(hook: Callable[..., None] | None, *args: Any) -> None:
        """Call a measurement hook; it can never change or break a decision."""
        if hook is None:
            return
        try:
            hook(*args)
        except Exception:
            logger.warning("ASGP measurement hook failed", exc_info=True)

    def record_approval(
        self, decision: GuardDecision, outcome: ApprovalOutcome, started: float
    ) -> ApprovalOutcome:
        """Stamp ``outcome`` with the wait since ``started`` (a ``perf_counter``) and report it.

        Used by every waiting caller (``resolve_approval``, the MCP gateway's polling loop), so
        the approval wait is measured the same way wherever the agent waits.
        """
        timed = replace(outcome, waited_ms=_elapsed_ms(started))
        self._notify(self.on_approval, decision, timed)
        return timed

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

        Approved only if the approval was granted and consumed for this exact action. The outcome
        carries ``waited_ms``, the time the agent spent waiting here.
        """
        started = time.perf_counter()
        waiter = self._waiter(decision)
        if waiter is None:
            outcome = self.approval_denied("ASGP_UNAVAILABLE")
        else:
            try:
                waiter(
                    decision.approval_id,
                    decision.action_id,
                    max_wait_seconds=self.approval_timeout_seconds,
                )
            except Exception as error:
                outcome = self._wait_failed(error)
            else:
                outcome = ApprovalOutcome("approved")
        return self.record_approval(decision, outcome, started)

    async def aresolve_approval(self, decision: GuardDecision) -> ApprovalOutcome:
        """``resolve_approval`` for async code (ASGP-48).

        With an async verifier (``AsyncASGPClient``) the wait holds no thread, and cancelling the
        awaiting task stops it: a cancelled wait never goes on to consume the approval. A sync
        verifier's wait runs in a worker thread, as before.
        """
        started = time.perf_counter()
        waiter = self._waiter(decision)
        if waiter is None:
            outcome = self.approval_denied("ASGP_UNAVAILABLE")
        else:
            try:
                if inspect.iscoroutinefunction(waiter):
                    await waiter(
                        decision.approval_id,
                        decision.action_id,
                        max_wait_seconds=self.approval_timeout_seconds,
                    )
                else:
                    await asyncio.to_thread(
                        waiter,
                        decision.approval_id,
                        decision.action_id,
                        max_wait_seconds=self.approval_timeout_seconds,
                    )
            except Exception as error:  # CancelledError is not an Exception: it propagates
                outcome = self._wait_failed(error)
            else:
                outcome = ApprovalOutcome("approved")
        return self.record_approval(decision, outcome, started)

    def _waiter(self, decision: GuardDecision) -> Callable[..., Any] | None:
        waiter = getattr(self.verifier, "wait_for_approval", None)
        if decision.approval_id is None or waiter is None:
            return None
        logger.info(
            "Tool call %s waits up to %g s for human approval %s (action %s)",
            decision.tool_name,
            self.approval_timeout_seconds,
            decision.approval_id,
            decision.action_id,
        )
        return waiter

    def _wait_failed(self, error: Exception) -> ApprovalOutcome:
        if isinstance(error, ApprovalTimeout):
            return self.approval_denied(APPROVAL_TIMEOUT)
        if isinstance(error, ActionBlocked):  # rejected, expired or already consumed
            return self.approval_denied(
                error.reason_codes[0] if error.reason_codes else APPROVAL_REJECTED
            )
        return self.approval_denied("ASGP_UNAVAILABLE")  # gateway failure or binding mismatch

    def wait_for_approval(self, decision: GuardDecision) -> bool:
        """Block until a human resolves the approval. True only if approved and consumed."""
        return self.resolve_approval(decision).approved

    def check_approval(self, decision: GuardDecision, *, consume: bool = True) -> ApprovalOutcome:
        """One non-blocking look at the approval; consumes it if approved.

        A lookup that failed because ASGP could not be reached returns ``unavailable``: the
        approval may still be granted, so the caller may look again (within its own limits).
        A refused lookup, a failed consumption or a binding mismatch is a final ``denied``: an
        approval is never consumed twice and never for another action.

        With ``consume=False`` a granted approval is only reported (``granted``, which is not
        ``approved``); call ``consume_approval`` when the call is about to run. A caller that
        may give up between the two (the MCP gateway, when its client cancels) then leaves the
        approval unused.
        """
        access = self._approval_access(decision)
        if isinstance(access, ApprovalOutcome):
            return access
        getter, consumer = access
        try:
            approval = getter(decision.approval_id)
        except Exception as error:
            return self._lookup_failed(error)
        verdict = self._lookup_verdict(decision, approval)
        if verdict is not None:
            return verdict
        if not consume:
            return ApprovalOutcome("granted")
        return self.consume_approval(decision)

    async def acheck_approval(
        self, decision: GuardDecision, *, consume: bool = True
    ) -> ApprovalOutcome:
        """``check_approval`` for async code (ASGP-48); cancellable before it consumes."""
        access = self._approval_access(decision)
        if isinstance(access, ApprovalOutcome):
            return access
        getter, consumer = access
        try:
            approval = await _call(getter, decision.approval_id)
        except Exception as error:
            return self._lookup_failed(error)
        verdict = self._lookup_verdict(decision, approval)
        if verdict is not None:
            return verdict
        if not consume:
            return ApprovalOutcome("granted")
        return await self.aconsume_approval(decision)

    def _approval_access(
        self, decision: GuardDecision
    ) -> "tuple[Callable[..., Any], Callable[..., Any]] | ApprovalOutcome":
        getter = getattr(self.verifier, "get_approval", None)
        consumer = getattr(self.verifier, "consume_approval", None)
        if decision.approval_id is None or getter is None or consumer is None:
            return self.approval_denied("ASGP_UNAVAILABLE")
        return getter, consumer

    def _lookup_failed(self, error: Exception) -> ApprovalOutcome:
        _, outage = classify_failure(error)
        if outage:
            return ApprovalOutcome(
                "unavailable",
                UNAVAILABLE,
                "ASGP could not be reached to check the human approval, so the call did not "
                "run. Retry the call once ASGP is reachable.",
            )
        return self.approval_denied("ASGP_UNAVAILABLE")

    def _lookup_verdict(self, decision: GuardDecision, approval: Any) -> ApprovalOutcome | None:
        """The outcome of a looked-up approval, or None when it is approved: consume it next."""
        if approval.action_id != decision.action_id:
            return self.approval_denied("APPROVAL_ACTION_MISMATCH")
        if approval.status is ApprovalState.PENDING:
            return ApprovalOutcome("pending")
        if approval.status is not ApprovalState.APPROVED:
            return self.approval_denied(f"APPROVAL_{approval.status.value.upper()}")
        return None

    def consume_approval(self, decision: GuardDecision) -> ApprovalOutcome:
        """Use up a granted approval for this exact action: ``approved``, or a final ``denied``."""
        consumer = getattr(self.verifier, "consume_approval", None)
        if decision.approval_id is None or consumer is None:
            return self.approval_denied("ASGP_UNAVAILABLE")
        try:
            consumer(decision.approval_id, decision.action_id)
        except Exception:
            return self.approval_denied("ASGP_UNAVAILABLE")
        return ApprovalOutcome("approved")

    async def aconsume_approval(self, decision: GuardDecision) -> ApprovalOutcome:
        """``consume_approval`` for async code (ASGP-48)."""
        consumer = getattr(self.verifier, "consume_approval", None)
        if decision.approval_id is None or consumer is None:
            return self.approval_denied("ASGP_UNAVAILABLE")
        try:
            await _call(consumer, decision.approval_id, decision.action_id)
        except Exception:
            return self.approval_denied("ASGP_UNAVAILABLE")
        return ApprovalOutcome("approved")

    def poll_approval(self, decision: GuardDecision) -> ApprovalPoll:
        """One non-blocking look at the approval; consumes it if approved.

        ``pending`` also covers a lookup that failed because ASGP was unreachable (the approval
        may still be granted). Use ``check_approval`` for the reason.
        """
        outcome = self.check_approval(decision)
        if outcome.status == "approved":
            return "approved"
        if outcome.status == "denied":
            return "rejected"
        return "pending"  # also "unavailable"; "granted" cannot occur here

    # --- results ----------------------------------------------------------------------

    def scan_result(self, text: str, *, source: str) -> str:
        if self.content_guard is None or not text:
            return text
        try:
            result = self.content_guard.ingest_content(self._scan_request(text, source))
        except Exception:
            return SCAN_UNAVAILABLE
        if not isinstance(result, ContentIngressResult):  # an async guard: use ascan_result
            _discard(result)
            return SCAN_UNAVAILABLE
        return _scanned(result)

    async def ascan_result(self, text: str, *, source: str) -> str:
        """``scan_result`` for async code (ASGP-48)."""
        if self.content_guard is None or not text:
            return text
        try:
            request = self._scan_request(text, source)
            result = await _call(self.content_guard.ingest_content, request)
        except Exception:
            return SCAN_UNAVAILABLE
        return _scanned(result)

    def _scan_request(self, text: str, source: str) -> ContentIngressRequest:
        return ContentIngressRequest(
            session_id=self.session_id, content=text[:100_000], source=source[:120]
        )


SCAN_UNAVAILABLE = "[ASGP withheld this tool output: content scanning unavailable]"


def _scanned(result: Any) -> str:
    if result.disposition is ContentDisposition.QUARANTINED or result.safe_content is None:
        codes = ", ".join(finding.code for finding in result.findings) or "SUSPICIOUS"
        return f"[ASGP quarantined this tool output: {codes}]"
    return result.safe_content
