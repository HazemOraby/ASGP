"""OpenAI Agents SDK adapter (ASGP-11).

Attaches ASGP governance to ``agents.FunctionTool`` instances via ``@tool_input_guardrail``
and optional ``@tool_output_guardrail``::

    guarded = guard_tools([read_email, send_email], guard, scan_results=True)
    agent = Agent(name="assistant", tools=guarded)

Behavior per tool call:
- ALLOW -> tool executes normally.
- BLOCK -> tool never executes; ``ToolGuardrailFunctionOutput.reject_content`` returns
  ``Blocked by ASGP: ...`` to the model.
- ESCALATE -> depends on ``approval_mode``:

  - ``"wait"`` (default): the guardrail blocks until a human resolves the approval or
    ``approval_timeout_seconds`` passes (fail closed on rejection/timeout).
  - ``"interrupt"``: the tool gets an ASGP ``needs_approval`` policy, so the run **pauses**
    with ``result.interruptions`` instead of holding a worker. After the human decides in the
    ASGP dashboard, settle the pause and resume::

        guarded = guard_tools(tools, guard, approval_mode="interrupt")
        result = await Runner.run(agent, prompt)
        while result.interruptions:
            state = result.to_state()
            settled = await resolve_asgp_approvals(state, guard)
            if settled.pending:
                ...  # nothing decided yet: keep ``state`` and try again later
            result = await Runner.run(agent, state)

    ASGP stays the authority: approving an item directly with ``RunState.approve`` does not
    run the tool unless the ASGP approval is also approved (it is checked and consumed exactly
    once when the tool is about to run). Keep the same ``ToolGuard`` between the pause and the
    resume; a new process verifies the call again and asks for a fresh approval. Needs
    openai-agents >= 0.8.0 and the default ``pre_approval_tool_input_guardrails=False``.

- RunTerminated -> raises ``ToolInputGuardrailTripwireTriggered`` via ``raise_exception`` so
  the agent run halts immediately after repeated blocked calls.

Tool guardrails apply to ``FunctionTool`` only (openai-agents >= 0.3.3). Hosted tools and
MCP servers attached directly to the agent bypass them; route MCP through ``asgp-gateway``.
"""

import inspect
import json
import threading
import weakref
from collections.abc import Awaitable, Callable, Iterable
from dataclasses import dataclass, fields, replace
from typing import Any, Literal

try:
    from agents import (
        FunctionTool,
        ToolGuardrailFunctionOutput,
        ToolInputGuardrail,
        ToolOutputGuardrail,
        tool_input_guardrail,
        tool_output_guardrail,
    )
    from agents.tool_guardrails import ToolInputGuardrailData, ToolOutputGuardrailData
except ImportError as error:  # pragma: no cover - optional dependency
    raise ImportError(
        "The OpenAI Agents SDK adapter needs `pip install 'asgp-sdk[openai]'`"
    ) from error

from asgp_sdk.contracts import DecisionOutcome
from asgp_sdk.coverage import CoverageReport, build_report, is_marked, mark
from asgp_sdk.exceptions import ContentQuarantined
from asgp_sdk.guard import BLOCK_PREFIX, SCAN_UNAVAILABLE, GuardDecision, RunTerminated, ToolGuard

# One content scan holds at most 100,000 characters (the backend limit).
_SCAN_CHUNK_SIZE = 100_000
_SCAN_OVERLAP = 2_000

ApprovalMode = Literal["wait", "interrupt"]
NeedsApproval = Callable[[Any, dict[str, Any], str], Awaitable[bool]]

# Per guard: tool names wrapped in interrupt mode, and call IDs whose ASGP approval was already
# consumed by ``resolve_asgp_approvals`` (one-shot: the guardrail takes each one exactly once).
_INTERRUPT_TOOLS: "weakref.WeakKeyDictionary[ToolGuard, set[str]]" = weakref.WeakKeyDictionary()
_APPROVED_CALLS: "weakref.WeakKeyDictionary[ToolGuard, set[str]]" = weakref.WeakKeyDictionary()
_REGISTRY_LOCK = threading.Lock()


def _remember(store: "weakref.WeakKeyDictionary[ToolGuard, set[str]]", guard: ToolGuard, key: str):
    with _REGISTRY_LOCK:
        store.setdefault(guard, set()).add(key)


def _take_approved_call(guard: ToolGuard, call_id: str | None) -> bool:
    if not call_id:
        return False
    with _REGISTRY_LOCK:
        approved = _APPROVED_CALLS.get(guard)
        if approved is None or call_id not in approved:
            return False
        approved.discard(call_id)
        return True


def _supports_needs_approval() -> bool:
    return any(field.name == "needs_approval" for field in fields(FunctionTool))


def _parse_arguments(raw: Any) -> dict[str, Any] | None:
    if raw is None or raw == "":
        return {}
    if isinstance(raw, dict):
        return raw
    if isinstance(raw, str):
        try:
            parsed = json.loads(raw)
        except json.JSONDecodeError:
            return None
        return parsed if isinstance(parsed, dict) else None
    return None


def asgp_tool_input_guardrail(
    guard: ToolGuard,
    *,
    raise_on_terminate: bool = True,
    approval_mode: ApprovalMode = "wait",
    name: str = "asgp_tool_input_guardrail",
) -> ToolInputGuardrail[Any]:
    """Create a ``ToolInputGuardrail`` that enforces ASGP before a tool executes."""
    if approval_mode not in ("wait", "interrupt"):
        raise ValueError(f"approval_mode must be 'wait' or 'interrupt', not {approval_mode!r}")

    @tool_input_guardrail(name=name)
    async def guardrail(data: ToolInputGuardrailData) -> ToolGuardrailFunctionOutput:
        tool_name = data.context.tool_name
        call_id = data.context.tool_call_id
        arguments = _parse_arguments(data.context.tool_arguments)
        if arguments is None:
            return ToolGuardrailFunctionOutput.reject_content(
                f"{BLOCK_PREFIX}: INVALID_ARGUMENTS",
                output_info={"tool": tool_name, "reason_codes": ["INVALID_ARGUMENTS"]},
            )
        try:
            decision: GuardDecision = await guard.acheck(tool_name, arguments, call_id=call_id)
        except RunTerminated as error:
            info = {"tool": tool_name, "reason_codes": [error.reason_code], "error": str(error)}
            if raise_on_terminate:
                return ToolGuardrailFunctionOutput.raise_exception(output_info=info)
            return ToolGuardrailFunctionOutput.reject_content(
                f"{BLOCK_PREFIX}: {error.reason_code}",
                output_info=info,
            )

        if decision.outcome is DecisionOutcome.ESCALATE:
            message, reason_codes = decision.message, list(decision.reason_codes)
            if approval_mode == "interrupt":
                # The run paused and resumed: run only if the ASGP approval is approved, and
                # consume it exactly once (already consumed by resolve_asgp_approvals, or now).
                approved = _take_approved_call(guard, call_id)
                if not approved:
                    approval = await guard.acheck_approval(decision)
                    approved = approval.approved
                    if approval.status in ("denied", "unavailable"):
                        message, reason_codes = approval.message, [str(approval.reason_code)]
            else:
                approval = await guard.aresolve_approval(decision)
                approved = approval.approved
                if not approved:
                    message, reason_codes = approval.message, [str(approval.reason_code)]
            if not approved:
                return ToolGuardrailFunctionOutput.reject_content(
                    message,
                    output_info={
                        "action_id": str(decision.action_id),
                        "reason_codes": reason_codes,
                    },
                )
        elif decision.outcome is not DecisionOutcome.ALLOW:
            return ToolGuardrailFunctionOutput.reject_content(
                decision.message,
                output_info={
                    "action_id": str(decision.action_id),
                    "reason_codes": list(decision.reason_codes),
                },
            )

        return ToolGuardrailFunctionOutput.allow(
            output_info={
                "action_id": str(decision.action_id),
                "outcome": decision.outcome.value,
            }
        )

    return mark(guardrail)


def asgp_tool_output_guardrail(
    guard: ToolGuard,
    *,
    name: str = "asgp_tool_output_guardrail",
) -> ToolOutputGuardrail[Any]:
    """Create a ``ToolOutputGuardrail`` that scans tool output through ASGP content ingress."""

    @tool_output_guardrail(name=name)
    async def guardrail(data: ToolOutputGuardrailData) -> ToolGuardrailFunctionOutput:
        tool_name = data.context.tool_name
        raw_output = data.output
        text = (
            raw_output
            if isinstance(raw_output, str)
            else json.dumps(raw_output, ensure_ascii=False, default=str)
        )
        # The SDK forwards the original output when this guardrail allows it, so every part of
        # it must be scanned: one scan request holds at most 100,000 characters. Overlapping
        # chunks keep a payload split across a boundary visible to the scanner (as the Claude
        # hook does). Anything other than the chunk coming back unchanged withholds the output.
        source = f"tool:{tool_name}"
        step = _SCAN_CHUNK_SIZE - _SCAN_OVERLAP
        for start in range(0, max(len(text), 1), step):
            chunk = text[start : start + _SCAN_CHUNK_SIZE]
            try:
                scanned = await guard.ascan_result(chunk, source=source)
            except ContentQuarantined as error:
                codes = ", ".join(error.finding_codes) or "CONTENT_QUARANTINED"
                return ToolGuardrailFunctionOutput.reject_content(
                    f"{BLOCK_PREFIX}: {codes}",
                    output_info={"tool": tool_name, "code": codes},
                )
            except Exception:
                scanned = SCAN_UNAVAILABLE
            if scanned != chunk:
                message = (
                    scanned
                    if isinstance(scanned, str)
                    and scanned.startswith(("[ASGP quarantined", "[ASGP withheld"))
                    else f"{BLOCK_PREFIX}: CONTENT_QUARANTINED"
                )
                return ToolGuardrailFunctionOutput.reject_content(
                    message,
                    output_info={"tool": tool_name, "code": "CONTENT_QUARANTINED"},
                )
            if start + _SCAN_CHUNK_SIZE >= len(text):
                break
        return ToolGuardrailFunctionOutput.allow()

    return guardrail


def asgp_needs_approval(guard: ToolGuard, tool_name: str) -> NeedsApproval:
    """``FunctionTool.needs_approval`` policy: pause the run only when ASGP says ESCALATE.

    The decision is cached by call ID, so the input guardrail that runs later reuses it instead
    of verifying the call a second time. BLOCK and ALLOW do not pause: the guardrail enforces
    them. If the guard has terminated the run, the guardrail raises when the tool is invoked.
    """

    async def needs_approval(_context: Any, arguments: dict[str, Any], call_id: str) -> bool:
        try:
            decision = await guard.acheck(tool_name, dict(arguments or {}), call_id=call_id or None)
        except RunTerminated:
            return False
        return decision.outcome is DecisionOutcome.ESCALATE

    return needs_approval


def guard_function_tool(
    tool: FunctionTool,
    guard: ToolGuard,
    *,
    scan_results: bool = False,
    raise_on_terminate: bool = True,
    approval_mode: ApprovalMode = "wait",
) -> FunctionTool:
    """Return a copy of ``tool`` with ASGP input (and optional output) guardrails prepended.

    With ``approval_mode="interrupt"`` the copy also gets an ASGP ``needs_approval`` policy, so
    an ESCALATE pauses the run (see the module docstring).
    """
    input_guardrail = asgp_tool_input_guardrail(
        guard, raise_on_terminate=raise_on_terminate, approval_mode=approval_mode
    )
    existing_in = list(tool.tool_input_guardrails or [])
    existing_out = list(tool.tool_output_guardrails or [])
    if scan_results:
        existing_out = [asgp_tool_output_guardrail(guard), *existing_out]
    changes: dict[str, Any] = {
        "tool_input_guardrails": [input_guardrail, *existing_in],
        "tool_output_guardrails": existing_out or None,
    }
    if approval_mode == "interrupt":
        if not _supports_needs_approval():
            raise RuntimeError("approval_mode='interrupt' needs openai-agents >= 0.8.0")
        if getattr(tool, "needs_approval", False) is not False:
            raise ValueError(
                f"Tool {tool.name!r} already has needs_approval; in interrupt mode ASGP decides "
                "which calls pause. Remove it or use approval_mode='wait'."
            )
        changes["needs_approval"] = asgp_needs_approval(guard, tool.name)
        _remember(_INTERRUPT_TOOLS, guard, tool.name)
    return replace(tool, **changes)


def guard_tools(
    tools: Iterable[FunctionTool],
    guard: ToolGuard,
    *,
    scan_results: bool = False,
    raise_on_terminate: bool = True,
    approval_mode: ApprovalMode = "wait",
) -> list[FunctionTool]:
    """Wrap an iterable of OpenAI Agents SDK ``FunctionTool`` objects with ASGP guardrails."""
    return [
        guard_function_tool(
            tool,
            guard,
            scan_results=scan_results,
            raise_on_terminate=raise_on_terminate,
            approval_mode=approval_mode,
        )
        for tool in tools
    ]


# --- pause / resume -------------------------------------------------------------------------


@dataclass(frozen=True)
class ApprovalResolution:
    """What ``resolve_asgp_approvals`` did with each paused call (by call ID)."""

    approved: tuple[str, ...] = ()
    rejected: tuple[str, ...] = ()
    pending: tuple[str, ...] = ()
    skipped: tuple[str, ...] = ()
    """Paused calls of tools not wrapped by this guard in interrupt mode; left to the app."""


def _item_call(item: Any) -> tuple[str | None, Any]:
    raw = getattr(item, "raw_item", None)
    if isinstance(raw, dict):
        return raw.get("call_id"), raw.get("arguments")
    return getattr(raw, "call_id", None), getattr(raw, "arguments", None)


def _reject(state: Any, item: Any, message: str) -> None:
    # ``rejection_message`` exists in newer openai-agents; older versions send their default.
    if "rejection_message" in inspect.signature(state.reject).parameters:
        state.reject(item, rejection_message=message)
    else:
        state.reject(item)


async def resolve_asgp_approvals(state: Any, guard: ToolGuard) -> ApprovalResolution:
    """Approve or reject the paused calls in ``state`` from their ASGP decisions.

    For each interruption of a tool wrapped with ``approval_mode="interrupt"``:

    - ASGP approved the call -> ``state.approve`` (the approval is consumed now, exactly once);
    - ASGP rejected it, it expired, it was already used, or its check fails ->
      ``state.reject`` with the reason (``APPROVAL_REJECTED``, ``APPROVAL_EXPIRED``, ...; fail
      closed);
    - still pending, or ASGP could not be reached to check it -> left paused and reported in
      ``pending`` (call this again later; the call never runs without an ASGP approval).

    Never approves calls of other tools (``skipped``). Call ``Runner.run(agent, state)`` after.
    """
    with _REGISTRY_LOCK:
        ours = set(_INTERRUPT_TOOLS.get(guard, set()))
    approved: list[str] = []
    rejected: list[str] = []
    pending: list[str] = []
    skipped: list[str] = []
    for item in state.get_interruptions():
        call_id, raw_arguments = _item_call(item)
        label = call_id or str(item.tool_name)
        if item.tool_name not in ours:
            skipped.append(label)
            continue
        arguments = _parse_arguments(raw_arguments)
        if arguments is None or not call_id:
            _reject(state, item, f"{BLOCK_PREFIX}: INVALID_ARGUMENTS")
            rejected.append(label)
            continue
        try:
            decision = await guard.acheck(item.tool_name, arguments, call_id=call_id)
        except RunTerminated as error:
            _reject(state, item, f"{BLOCK_PREFIX}: {error.reason_code}")
            rejected.append(label)
            continue
        if decision.outcome is DecisionOutcome.ALLOW:
            state.approve(item)
            approved.append(label)
            continue
        if decision.outcome is not DecisionOutcome.ESCALATE:
            _reject(state, item, decision.message)
            rejected.append(label)
            continue
        outcome = await guard.acheck_approval(decision)
        if outcome.approved:
            _remember(_APPROVED_CALLS, guard, call_id)
            state.approve(item)
            approved.append(label)
        elif outcome.status in ("pending", "unavailable"):
            # Not decided yet, or ASGP could not be asked right now: leave it paused, so a
            # brief outage does not refuse the call for good. Call this function again later.
            pending.append(label)
        else:
            _reject(state, item, outcome.message)  # the real reason: rejected, expired, ...
            rejected.append(label)
    return ApprovalResolution(
        approved=tuple(approved),
        rejected=tuple(rejected),
        pending=tuple(pending),
        skipped=tuple(skipped),
    )


# --- coverage (ASGP-47) ---------------------------------------------------------------------


def check_coverage(agent: Any) -> CoverageReport:
    """List what ASGP does not guard on an OpenAI Agents SDK ``Agent`` (and its handoffs).

    - ``guarded``: ``FunctionTool``s with an ASGP input guardrail (``guard_function_tool`` /
      ``guard_tools``).
    - ``unguarded``: function tools without one, and hosted tools (web search, file search,
      code interpreter, …), which the provider runs and ASGP never sees.
    - ``unchecked``: MCP servers attached to the agent: the SDK calls their tools directly. Put
      ``asgp-gateway`` in front of them instead.

    Advisory: it inspects the configuration, not tool code.
    """
    guarded: list[str] = []
    unguarded: list[str] = []
    unchecked: list[str] = []
    notes: list[str] = []
    seen: set[int] = set()
    pending = [agent]
    while pending:
        current = pending.pop()
        if id(current) in seen:
            continue
        seen.add(id(current))
        label = getattr(current, "name", "agent")
        for tool in getattr(current, "tools", None) or []:
            name = getattr(tool, "name", type(tool).__name__)
            if isinstance(tool, FunctionTool):
                if any(is_marked(item) for item in tool.tool_input_guardrails or []):
                    guarded.append(name)
                else:
                    unguarded.append(name)
                    notes.append(
                        f"Tool {name!r} of agent {label!r} has no ASGP input guardrail; wrap it "
                        "with guard_function_tool or guard_tools."
                    )
            else:
                unguarded.append(name)
                notes.append(
                    f"Tool {name!r} of agent {label!r} is a hosted tool ({type(tool).__name__}): "
                    "the provider runs it and ASGP never sees the call."
                )
        for server in getattr(current, "mcp_servers", None) or []:
            server_name = getattr(server, "name", type(server).__name__)
            unchecked.append(f"mcp:{server_name}")
            notes.append(
                f"MCP server {server_name!r} on agent {label!r}: the SDK calls its tools "
                "directly. Connect it through asgp-gateway instead."
            )
        for handoff in getattr(current, "handoffs", None) or []:
            target = getattr(handoff, "agent", handoff)
            if hasattr(target, "tools"):
                pending.append(target)
            else:
                unchecked.append(f"handoff:{getattr(handoff, 'agent_name', handoff)!s}")
                notes.append(
                    f"Handoff {getattr(handoff, 'agent_name', handoff)!s} on agent {label!r}: its "
                    "target agent is built at run time, so its tools could not be checked."
                )
    return build_report(guarded, unguarded, unchecked, notes)
