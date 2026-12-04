import inspect
import json
from collections.abc import Callable
from functools import wraps
from typing import Any, ParamSpec, TypeVar, cast
from uuid import UUID, uuid4

from asgp_sdk.client import AsyncVerifier, ContentGuard, Verifier
from asgp_sdk.contracts import (
    ContentDisposition,
    ContentIngressRequest,
    DecisionOutcome,
)
from asgp_sdk.exceptions import (
    ActionBlocked,
    ApprovalRequired,
    ContentQuarantined,
    VerificationUnavailable,
)
from asgp_sdk.guard import ApprovalOutcome, GuardDecision, ToolGuard

P = ParamSpec("P")
R = TypeVar("R")


def guard_content(
    *, session_id: UUID, guard: ContentGuard, content: str, source: str = "unknown"
) -> str:
    """Return clean external content or fail closed before agent consumption."""

    result = guard.ingest_content(
        ContentIngressRequest(session_id=session_id, content=content, source=source)
    )
    if result.disposition is ContentDisposition.QUARANTINED or result.safe_content is None:
        raise ContentQuarantined(tuple(finding.code for finding in result.findings))
    return result.safe_content


def protect_tool(
    *,
    session_id: UUID,
    verifier: Verifier | AsyncVerifier,
    name: str | None = None,
    guard: ToolGuard | None = None,
) -> Callable[[Callable[P, R]], Callable[P, R]]:
    """Verify a tool call with ``ToolGuard`` before invoking its function.

    Pass the same ``guard`` to every tool in one agent run so block limits and call-ID caching
    are shared across those tools.
    """

    session_uuid = UUID(str(session_id))
    tool_guard = guard or ToolGuard(verifier, session_id=session_uuid)
    if tool_guard.session_id != session_uuid:
        raise ValueError("The shared ToolGuard must use the same session_id")

    def decorator(function: Callable[P, R]) -> Callable[P, R]:
        tool_name = name or function.__name__
        signature = inspect.signature(function)

        def parameters_for(
            args: tuple[Any, ...], kwargs: dict[str, Any]
        ) -> tuple[dict[str, Any], str]:
            bound = signature.bind(*args, **kwargs)
            bound.apply_defaults()
            parameters = cast(dict[str, Any], dict(bound.arguments))
            parameter_snapshot = json.dumps(
                parameters, sort_keys=True, separators=(",", ":"), ensure_ascii=False
            )
            return parameters, parameter_snapshot

        def reject_block(decision: GuardDecision) -> None:
            if decision.outcome is DecisionOutcome.BLOCK:
                if decision.unavailable:
                    raise VerificationUnavailable(decision.message)
                raise ActionBlocked(decision.reason_codes)

        def require_approval(
            approval: ApprovalOutcome,
            parameters: dict[str, Any],
            parameter_snapshot: str,
        ) -> None:
            if not approval.approved:
                raise ApprovalRequired(
                    approval.message or "Action requires an external approval workflow"
                )
            if parameter_snapshot != json.dumps(
                parameters, sort_keys=True, separators=(",", ":"), ensure_ascii=False
            ):
                raise ApprovalRequired("Action parameters changed while awaiting approval")

        def resolve_escalation(
            decision: GuardDecision, parameters: dict[str, Any], parameter_snapshot: str
        ) -> None:
            require_approval(tool_guard.resolve_approval(decision), parameters, parameter_snapshot)

        async def resolve_escalation_async(
            decision: GuardDecision, parameters: dict[str, Any], parameter_snapshot: str
        ) -> None:
            approval = await tool_guard.aresolve_approval(decision)
            require_approval(approval, parameters, parameter_snapshot)

        if inspect.iscoroutinefunction(function):

            @wraps(function)
            async def async_wrapped(*args: P.args, **kwargs: P.kwargs) -> Any:
                parameters, parameter_snapshot = parameters_for(args, kwargs)
                decision = await tool_guard.acheck(tool_name, parameters, call_id=str(uuid4()))
                reject_block(decision)
                if decision.outcome is DecisionOutcome.ESCALATE:
                    await resolve_escalation_async(decision, parameters, parameter_snapshot)
                return await function(*args, **kwargs)

            return cast(Callable[P, R], async_wrapped)

        @wraps(function)
        def wrapped(*args: P.args, **kwargs: P.kwargs) -> R:
            parameters, parameter_snapshot = parameters_for(args, kwargs)
            decision = tool_guard.check(tool_name, parameters, call_id=str(uuid4()))
            reject_block(decision)
            if decision.outcome is DecisionOutcome.ESCALATE:
                resolve_escalation(decision, parameters, parameter_snapshot)
            return function(*args, **kwargs)

        return wrapped

    return decorator
