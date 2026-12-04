import asyncio
import inspect
import json
from collections.abc import Callable
from functools import wraps
from typing import Any, ParamSpec, TypeVar, cast
from uuid import UUID, uuid4

from asgp_sdk.client import ContentGuard, Verifier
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
from asgp_sdk.guard import GuardDecision, ToolGuard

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
    *, session_id: UUID, verifier: Verifier, name: str | None = None
) -> Callable[[Callable[P, R]], Callable[P, R]]:
    """Verify a registered tool call with ``ToolGuard`` before invoking its function."""

    def decorator(function: Callable[P, R]) -> Callable[P, R]:
        tool_name = name or function.__name__
        signature = inspect.signature(function)
        guard = ToolGuard(verifier, session_id=session_id)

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

        def verify(parameters: dict[str, Any]) -> GuardDecision:
            return guard.check(tool_name, parameters, call_id=str(uuid4()))

        def reject_block(decision: GuardDecision) -> None:
            if decision.outcome is DecisionOutcome.BLOCK:
                if decision.unavailable:
                    raise VerificationUnavailable(decision.message)
                raise ActionBlocked(decision.reason_codes)

        def resolve_escalation(
            decision: GuardDecision, parameters: dict[str, Any], parameter_snapshot: str
        ) -> None:
            approval = guard.resolve_approval(decision)
            if not approval.approved:
                raise ApprovalRequired(
                    approval.message or "Action requires an external approval workflow"
                )
            if parameter_snapshot != json.dumps(
                parameters, sort_keys=True, separators=(",", ":"), ensure_ascii=False
            ):
                raise ApprovalRequired("Action parameters changed while awaiting approval")

        if inspect.iscoroutinefunction(function):

            @wraps(function)
            async def async_wrapped(*args: P.args, **kwargs: P.kwargs) -> Any:
                parameters, parameter_snapshot = parameters_for(args, kwargs)
                decision = await asyncio.to_thread(verify, parameters)
                reject_block(decision)
                if decision.outcome is DecisionOutcome.ESCALATE:
                    await asyncio.to_thread(
                        resolve_escalation, decision, parameters, parameter_snapshot
                    )
                return await function(*args, **kwargs)

            return cast(Callable[P, R], async_wrapped)

        @wraps(function)
        def wrapped(*args: P.args, **kwargs: P.kwargs) -> R:
            parameters, parameter_snapshot = parameters_for(args, kwargs)
            decision = verify(parameters)
            reject_block(decision)
            if decision.outcome is DecisionOutcome.ESCALATE:
                resolve_escalation(decision, parameters, parameter_snapshot)
            return function(*args, **kwargs)

        return wrapped

    return decorator
