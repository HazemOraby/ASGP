"""OpenAI Agents SDK adapter (ASGP-11).

Attaches ASGP governance to ``agents.FunctionTool`` instances via ``@tool_input_guardrail``
and optional ``@tool_output_guardrail``::

    guarded = guard_tools([read_email, send_email], guard, scan_results=True)
    agent = Agent(name="assistant", tools=guarded)

Behavior per tool call:
- ALLOW -> tool executes normally.
- BLOCK -> tool never executes; ``ToolGuardrailFunctionOutput.reject_content`` returns
  ``Blocked by ASGP: ...`` to the model.
- ESCALATE -> waits for human approval (fail closed on rejection/timeout).
- RunTerminated -> raises ``ToolInputGuardrailTripwireTriggered`` via ``raise_exception`` so
  the agent run halts immediately after repeated blocked calls.

Tool guardrails apply to ``FunctionTool`` only (openai-agents >= 0.3.3). Hosted tools and
MCP servers attached directly to the agent bypass them; route MCP through ``asgp-gateway``.
"""

import asyncio
import json
from collections.abc import Iterable
from dataclasses import replace
from typing import Any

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
from asgp_sdk.exceptions import ContentQuarantined
from asgp_sdk.guard import BLOCK_PREFIX, GuardDecision, RunTerminated, ToolGuard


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
    name: str = "asgp_tool_input_guardrail",
) -> ToolInputGuardrail[Any]:
    """Create a ``ToolInputGuardrail`` that enforces ASGP before a tool executes."""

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
            decision: GuardDecision = await asyncio.to_thread(
                guard.check, tool_name, arguments, call_id=call_id
            )
        except RunTerminated as error:
            info = {"tool": tool_name, "reason_codes": ["RUN_TERMINATED"], "error": str(error)}
            if raise_on_terminate:
                return ToolGuardrailFunctionOutput.raise_exception(output_info=info)
            return ToolGuardrailFunctionOutput.reject_content(
                f"{BLOCK_PREFIX}: RUN_TERMINATED",
                output_info=info,
            )

        if decision.outcome is DecisionOutcome.ESCALATE:
            approved = await asyncio.to_thread(guard.wait_for_approval, decision)
            if not approved:
                return ToolGuardrailFunctionOutput.reject_content(
                    decision.message,
                    output_info={
                        "action_id": str(decision.action_id),
                        "reason_codes": list(decision.reason_codes),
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

    return guardrail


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
        text = raw_output if isinstance(raw_output, str) else json.dumps(raw_output, default=str)
        try:
            scanned = await asyncio.to_thread(guard.scan_result, text, source=f"tool:{tool_name}")
        except ContentQuarantined as error:
            return ToolGuardrailFunctionOutput.reject_content(
                f"{BLOCK_PREFIX}: {error.code}",
                output_info={"tool": tool_name, "code": error.code},
            )
        if scanned.startswith(("[ASGP quarantined", "[ASGP withheld")):
            return ToolGuardrailFunctionOutput.reject_content(
                scanned,
                output_info={"tool": tool_name, "code": "CONTENT_QUARANTINED"},
            )
        return ToolGuardrailFunctionOutput.allow()

    return guardrail


def guard_function_tool(
    tool: FunctionTool,
    guard: ToolGuard,
    *,
    scan_results: bool = False,
    raise_on_terminate: bool = True,
) -> FunctionTool:
    """Return a copy of ``tool`` with ASGP input (and optional output) guardrails prepended."""
    input_guardrail = asgp_tool_input_guardrail(guard, raise_on_terminate=raise_on_terminate)
    existing_in = list(tool.tool_input_guardrails or [])
    existing_out = list(tool.tool_output_guardrails or [])
    if scan_results:
        existing_out = [asgp_tool_output_guardrail(guard), *existing_out]
    return replace(
        tool,
        tool_input_guardrails=[input_guardrail, *existing_in],
        tool_output_guardrails=existing_out or None,
    )


def guard_tools(
    tools: Iterable[FunctionTool],
    guard: ToolGuard,
    *,
    scan_results: bool = False,
    raise_on_terminate: bool = True,
) -> list[FunctionTool]:
    """Wrap an iterable of OpenAI Agents SDK ``FunctionTool`` objects with ASGP guardrails."""
    return [
        guard_function_tool(
            tool,
            guard,
            scan_results=scan_results,
            raise_on_terminate=raise_on_terminate,
        )
        for tool in tools
    ]
