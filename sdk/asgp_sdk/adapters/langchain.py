"""LangChain 1.x / LangGraph adapter (DESIGN.md §10.1).

LangChain ``create_agent``::

    agent = create_agent(model, tools, middleware=[ASGPMiddleware(guard)],
                         checkpointer=InMemorySaver())   # checkpointer needed for interrupts

LangGraph ``ToolNode``::

    ToolNode(tools, wrap_tool_call=asgp_wrap_tool_call(guard))

Behavior per tool call:

- ALLOW → the real tool runs; its result is returned unchanged (or scanned if
  ``scan_results=True``).
- BLOCK → the tool never runs; the model receives ``ToolMessage("Blocked by ASGP: …",
  status="error")`` and can continue.
- ESCALATE → ``approval_mode="interrupt"`` pauses the graph with ``interrupt()`` (resume with
  ``Command(resume=...)`` after the human decided in the ASGP dashboard; the resume value is
  ignored and the approval is re-checked on the gateway). ``approval_mode="wait"`` blocks the
  call until the approval resolves or times out.
- After ``max_blocks`` blocked calls (or ``max_unavailable`` calls in a row that ASGP could not
  verify), the next call raises ``RunTerminated`` and the run stops.

Custom graph nodes that call tools directly bypass this adapter (DESIGN.md §10.1). Two
advisory checks narrow that gap (ASGP-47); they reduce the risk, they don't remove it:

- ``check_coverage(graph)`` lists ``ToolNode`` tools that ASGP does not guard and the custom
  nodes it cannot see into (they may call tools themselves).
- ``ASGPMiddleware(guard, require_intent=True)`` stops the run in ``before_agent``, before the
  first model call, when the intent token is missing, unreadable, expired or for another
  session (``RunTerminated`` with an ``INTENT_TOKEN_*`` reason code).
"""

from collections.abc import Awaitable, Callable, Mapping
from typing import Any, Literal

try:
    from langchain.agents.middleware import AgentMiddleware
    from langchain_core.messages import ToolCall, ToolMessage
    from langgraph.prebuilt.tool_node import ToolCallRequest
    from langgraph.types import Command, interrupt
except ImportError as error:  # pragma: no cover - optional dependency
    raise ImportError("The LangChain adapter needs `pip install 'asgp-sdk[langchain]'`") from error

from asgp_sdk.contracts import DecisionOutcome, IntentPublicKeyResult
from asgp_sdk.coverage import CoverageReport, build_report
from asgp_sdk.guard import GuardDecision, ToolGuard

ApprovalMode = Literal["interrupt", "wait"]
Handler = Callable[[ToolCallRequest], ToolMessage | Command]
AsyncHandler = Callable[[ToolCallRequest], Awaitable[ToolMessage | Command]]


class ASGPMiddleware(AgentMiddleware):
    def __init__(
        self,
        guard: ToolGuard,
        *,
        approval_mode: ApprovalMode = "interrupt",
        scan_results: bool = False,
        require_intent: bool = False,
        intent_public_key: str | IntentPublicKeyResult | Mapping[str, str] | None = None,
    ) -> None:
        super().__init__()
        self.guard = guard
        self.approval_mode = approval_mode
        self.scan_results = scan_results
        self.require_intent = require_intent
        self.intent_public_key = intent_public_key

    # --- start of a run (ASGP-47) -----------------------------------------------------

    def before_agent(self, state: Any, runtime: Any) -> None:
        """With ``require_intent``, stop before the first model call if the token is unusable."""
        if self.require_intent:
            self.guard.require_intent(self.intent_public_key)
        return None

    async def abefore_agent(self, state: Any, runtime: Any) -> None:
        return self.before_agent(state, runtime)

    # --- sync -------------------------------------------------------------------------

    def wrap_tool_call(self, request: ToolCallRequest, handler: Handler) -> ToolMessage | Command:
        call = request.tool_call
        decision = self.guard.check(call["name"], call.get("args") or {}, call_id=call.get("id"))
        if decision.outcome is DecisionOutcome.ALLOW:
            return self._scan(handler(request), call)
        if decision.outcome is DecisionOutcome.ESCALATE:
            denied = self._wait(decision) if self.approval_mode == "wait" else self._pause(decision)
            if denied is None:
                return self._scan(handler(request), call)
            return self._blocked(call, denied)
        return self._blocked(call, decision.message)

    # --- async ------------------------------------------------------------------------

    async def awrap_tool_call(
        self, request: ToolCallRequest, handler: AsyncHandler
    ) -> ToolMessage | Command:
        """The async path holds no thread (ASGP-48): the guard is awaited throughout."""
        call = request.tool_call
        decision = await self.guard.acheck(
            call["name"], call.get("args") or {}, call_id=call.get("id")
        )
        if decision.outcome is DecisionOutcome.ALLOW:
            return await self._ascan(await handler(request), call)
        if decision.outcome is DecisionOutcome.ESCALATE:
            if self.approval_mode == "wait":
                approval = await self.guard.aresolve_approval(decision)
                denied = None if approval.approved else approval.message
            else:
                denied = await self._apause(decision)
            if denied is None:
                return await self._ascan(await handler(request), call)
            return self._blocked(call, denied)
        return self._blocked(call, decision.message)

    # --- helpers ----------------------------------------------------------------------

    def _wait(self, decision: GuardDecision) -> str | None:
        """Wait mode: None if approved, else the message for the model."""
        approval = self.guard.resolve_approval(decision)
        return None if approval.approved else approval.message

    def _pause(self, decision: GuardDecision) -> str | None:
        """Interrupt mode: None if approved, else the message for the model."""
        while True:
            # On first execution this pauses the graph. When the graph is resumed, LangGraph
            # re-runs this function from the top: the guard's call-ID cache returns the same
            # decision and interrupt() returns the resume value instead of pausing again.
            interrupt(self._interrupt_payload(decision))
            outcome = self.guard.check_approval(decision)
            if outcome.status in ("pending", "unavailable"):
                # Resumed before a human decided, or ASGP could not be asked: pause again (the
                # call never runs without an approval consumed for this exact action).
                continue
            # Rejected, expired, already used, ...: tell the model what happened, not the
            # original escalation reason.
            return None if outcome.approved else outcome.message

    async def _apause(self, decision: GuardDecision) -> str | None:
        """``_pause`` for the async path: the approval check is awaited."""
        while True:
            interrupt(self._interrupt_payload(decision))
            outcome = await self.guard.acheck_approval(decision)
            if outcome.status in ("pending", "unavailable"):
                continue
            return None if outcome.approved else outcome.message

    @staticmethod
    def _interrupt_payload(decision: GuardDecision) -> dict[str, Any]:
        return {
            "type": "asgp_approval",
            "approval_id": str(decision.approval_id),
            "action_id": str(decision.action_id),
            "tool": decision.tool_name,
            "reason_codes": list(decision.reason_codes),
            "message": "Approve or reject this action in ASGP, then resume the run.",
        }

    def _scan(self, result: ToolMessage | Command, call: ToolCall) -> ToolMessage | Command:
        if not self.scan_results or not isinstance(result, ToolMessage):
            return result
        if not isinstance(result.content, str):
            return result.model_copy(
                update={"content": "[ASGP withheld non-text tool output from scanning]"}
            )
        scanned = self.guard.scan_result(result.content, source=f"tool:{call['name']}")
        return result.model_copy(update={"content": scanned})

    async def _ascan(self, result: ToolMessage | Command, call: ToolCall) -> ToolMessage | Command:
        if not self.scan_results or not isinstance(result, ToolMessage):
            return result
        if not isinstance(result.content, str):
            return result.model_copy(
                update={"content": "[ASGP withheld non-text tool output from scanning]"}
            )
        scanned = await self.guard.ascan_result(result.content, source=f"tool:{call['name']}")
        return result.model_copy(update={"content": scanned})

    @staticmethod
    def _blocked(call: ToolCall, message: str) -> ToolMessage:
        return ToolMessage(
            content=message,
            tool_call_id=call.get("id") or "",
            name=call.get("name"),
            status="error",
        )


def asgp_wrap_tool_call(
    guard: ToolGuard,
    *,
    approval_mode: ApprovalMode = "interrupt",
    scan_results: bool = False,
) -> Callable[[ToolCallRequest, Handler], ToolMessage | Command]:
    """Wrapper for ``langgraph.prebuilt.ToolNode(tools, wrap_tool_call=...)``."""
    middleware = ASGPMiddleware(guard, approval_mode=approval_mode, scan_results=scan_results)
    return middleware.wrap_tool_call


# --- coverage (ASGP-47) ---------------------------------------------------------------------

_INTERNAL_NODES = {"__start__", "__end__"}


def _wrappers(fn: Any, depth: int = 0, seen: set[int] | None = None) -> list[Any]:
    """Every callable reachable from a tool-call wrapper (LangChain chains middleware wrappers
    in closures). Used only to look for an ``ASGPMiddleware``; nothing is called."""
    seen = seen if seen is not None else set()
    if fn is None or id(fn) in seen or depth > 12:
        return []
    seen.add(id(fn))
    found = [fn]
    for attr in ("__self__", "__wrapped__", "func"):
        inner = getattr(fn, attr, None)
        if inner is not None and inner is not fn:
            found += _wrappers(inner, depth + 1, seen)
    for cell in getattr(fn, "__closure__", None) or ():
        try:
            value = cell.cell_contents
        except ValueError:
            continue
        if callable(value) or isinstance(value, AgentMiddleware):
            found += _wrappers(value, depth + 1, seen)
    return found


def _guarded_by_asgp(tool_node: Any) -> bool:
    return any(
        isinstance(item, ASGPMiddleware)
        for item in _wrappers(getattr(tool_node, "_wrap_tool_call", None))
    )


def _is_agent_internal(node: Any) -> bool:
    """Nodes that ``create_agent`` builds itself: the model call and middleware hooks."""
    func = getattr(node, "func", None) or getattr(node, "afunc", None)
    if isinstance(getattr(func, "__self__", None), AgentMiddleware):
        return True
    module = getattr(func, "__module__", "") or ""
    return module.startswith("langchain.agents")


def check_coverage(graph: Any, *, trusted_nodes: tuple[str, ...] = ()) -> CoverageReport:
    """List what ASGP does not guard in a compiled LangGraph graph (or ``create_agent`` agent).

    - ``unguarded``: tools of a ``ToolNode`` that has no ASGP wrapper (``ASGPMiddleware`` or
      ``asgp_wrap_tool_call``).
    - ``unchecked``: custom nodes the check cannot see into; they may call tools directly. Name
      the ones you have reviewed (for example your model node) in ``trusted_nodes``.

    Advisory: it inspects the compiled graph's configuration, not the nodes' code.
    """
    from langgraph.prebuilt import ToolNode

    guarded: list[str] = []
    unguarded: list[str] = []
    unchecked: list[str] = []
    notes: list[str] = []
    for name, spec in getattr(graph, "nodes", {}).items():
        if name in _INTERNAL_NODES:
            continue
        node = getattr(spec, "bound", spec)
        if isinstance(node, ToolNode):
            tools = sorted(getattr(node, "_tools_by_name", {}) or {})
            if _guarded_by_asgp(node):
                guarded += tools
            else:
                unguarded += tools
                notes.append(
                    f"ToolNode {name!r} has no ASGP wrapper: {', '.join(tools) or 'no tools'} "
                    "run without verification. Use ASGPMiddleware or asgp_wrap_tool_call."
                )
        elif name in trusted_nodes or _is_agent_internal(node):
            continue
        else:
            unchecked.append(name)
            notes.append(
                f"Node {name!r} is custom code: if it calls tools itself, those calls bypass "
                "ASGP. Route its tool calls through a guarded ToolNode, or list it in "
                "trusted_nodes once reviewed."
            )
    return build_report(guarded, unguarded, unchecked, notes)
