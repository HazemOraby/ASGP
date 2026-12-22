"""Claude Agent SDK adapter (DESIGN.md §10.2).

Two integration points; use either (or both):

``can_use_tool`` permission callback — every tool use asks ASGP::

    options = ClaudeAgentOptions(can_use_tool=asgp_can_use_tool(guard))

``PreToolUse`` hook — also fires for tools the CLI would auto-approve::

    options = ClaudeAgentOptions(hooks=asgp_hooks(guard))

Opt in to scan results before the model sees them::

    options = ClaudeAgentOptions(hooks=asgp_hooks(guard, scan_results=True))

This requires a ``content_guard`` on ``guard``. MCP results can be replaced with an ASGP
quarantine notice; a flagged built-in result stops the run because its replacement schema
cannot be assumed. Scanner failures and unscannable results also stop the run.

Tool names are the SDK's names (``Bash``, ``Read``, ``mcp__<server>__<tool>`` …); register the
same names in the ASGP tool registry. On ALLOW the hook returns no opinion (``{}``) so the
SDK's normal permission rules still apply — ASGP can only make a decision stricter.
"""

import json
import re
from typing import Any

try:
    from claude_agent_sdk import HookMatcher
    from claude_agent_sdk.types import (
        PermissionResultAllow,
        PermissionResultDeny,
        ToolPermissionContext,
    )
except ImportError as error:  # pragma: no cover - optional dependency
    raise ImportError(
        "The Claude Agent SDK adapter needs `pip install 'asgp-sdk[claude]'`"
    ) from error

from asgp_sdk.contracts import DecisionOutcome
from asgp_sdk.coverage import CoverageReport, build_report, is_marked, mark
from asgp_sdk.guard import GuardDecision, ToolGuard

_SCAN_CHUNK_SIZE = 100_000
_SCAN_OVERLAP = 2_000


async def _decide(
    guard: ToolGuard, tool_name: str, tool_input: dict[str, Any], call_id: str | None
):
    """Return ``(message for a denial, allowed)``; waits for the human on ESCALATE."""
    decision: GuardDecision = await guard.acheck(tool_name, tool_input, call_id=call_id)
    if decision.outcome is DecisionOutcome.ESCALATE:
        approval = await guard.aresolve_approval(decision)
        return approval.message, approval.approved
    return decision.message, decision.outcome is DecisionOutcome.ALLOW


def asgp_can_use_tool(guard: ToolGuard):
    async def can_use_tool(
        tool_name: str, tool_input: dict[str, Any], context: ToolPermissionContext
    ) -> PermissionResultAllow | PermissionResultDeny:
        message, allowed = await _decide(guard, tool_name, tool_input, context.tool_use_id)
        if allowed:
            return PermissionResultAllow()  # never rewrites the input
        return PermissionResultDeny(message=message, interrupt=guard.terminated)

    return mark(can_use_tool)


def asgp_pre_tool_use_hook(guard: ToolGuard):
    async def hook(input_data: dict[str, Any], tool_use_id: str | None, context: Any) -> dict:
        if input_data.get("hook_event_name") != "PreToolUse":
            return {}
        message, allowed = await _decide(
            guard,
            input_data.get("tool_name", ""),
            input_data.get("tool_input") or {},
            tool_use_id or input_data.get("tool_use_id"),
        )
        if allowed:
            return {}
        output: dict[str, Any] = {
            "hookSpecificOutput": {
                "hookEventName": "PreToolUse",
                "permissionDecision": "deny",
                "permissionDecisionReason": message,
            }
        }
        if guard.terminated:
            output["continue_"] = False
            output["stopReason"] = "ASGP stopped the run after repeated blocked tool calls."
        return output

    return mark(hook)


def _unscannable(value: Any) -> bool:
    if isinstance(value, (bytes, bytearray)):
        return True
    if isinstance(value, dict):
        kind = value.get("type")
        if isinstance(kind, str) and kind in {"image", "audio", "resource", "blob"}:
            return True
        return any(_unscannable(item) for item in value.values())
    if isinstance(value, list):
        return any(_unscannable(item) for item in value)
    return False


def _stop_unscanned() -> dict[str, Any]:
    return {
        "continue_": False,
        "stopReason": "ASGP stopped the run: tool output could not be safely scanned.",
    }


_QUARANTINE_CODES = re.compile(
    r"\[ASGP quarantined this tool output: ([A-Z0-9_]+(?:, [A-Z0-9_]+)*)\]"
)


def _stop_quarantined(notice: str) -> dict[str, Any]:
    """The scan worked and found unsafe content (ASGP-100): say so, not that it failed.

    Only finding codes are copied from the notice, never any text of the tool output.
    """
    match = _QUARANTINE_CODES.search(notice)
    found = f": {match.group(1)}" if match else ""
    return {
        "continue_": False,
        "stopReason": (
            f"ASGP stopped the run: the tool output was quarantined{found}. It was withheld "
            "from the model."
        ),
    }


def _mcp_quarantine(response: Any) -> Any | None:
    notice = "[ASGP quarantined this tool output]"
    block = {"type": "text", "text": notice}
    if isinstance(response, str):
        return notice
    if isinstance(response, list) and all(isinstance(item, dict) for item in response):
        return [block]
    if isinstance(response, dict) and isinstance(response.get("content"), list):
        # Never carry unscanned structured or metadata fields into the replacement.
        return {"content": [block], "isError": True}
    return None


def asgp_post_tool_use_hook(guard: ToolGuard):
    if guard.content_guard is None:
        raise ValueError("PostToolUse result scanning requires guard.content_guard")

    async def hook(input_data: dict[str, Any], tool_use_id: str | None, context: Any) -> dict:
        if input_data.get("hook_event_name") != "PostToolUse":
            return {}
        response = input_data.get("tool_response")
        if response is None or _unscannable(response):
            return _stop_unscanned()
        try:
            serialized = (
                response if isinstance(response, str) else json.dumps(response, ensure_ascii=False)
            )
            if not serialized:
                return _stop_unscanned()
            source = f"claude:{input_data.get('tool_name', '')}"
            step = _SCAN_CHUNK_SIZE - _SCAN_OVERLAP
            for start in range(0, len(serialized), step):
                chunk = serialized[start : start + _SCAN_CHUNK_SIZE]
                scanned = await guard.ascan_result(chunk, source=source)
                if not isinstance(scanned, str):
                    return _stop_unscanned()
                if scanned != chunk:
                    break
        except Exception:
            return _stop_unscanned()
        if scanned == chunk and start + _SCAN_CHUNK_SIZE >= len(serialized):
            return {}  # no opinion: the SDK passes the original result through
        name = input_data.get("tool_name", "")
        if isinstance(name, str) and name.startswith("mcp__"):
            replacement = _mcp_quarantine(response)
            if replacement is not None:
                return {
                    "hookSpecificOutput": {
                        "hookEventName": "PostToolUse",
                        "updatedToolOutput": replacement,
                    }
                }
        # Built-in tools require tool-specific output schemas, so the output cannot be replaced.
        return _stop_quarantined(scanned)

    return hook


def asgp_hooks(
    guard: ToolGuard, *, matcher: str | None = None, scan_results: bool = False
) -> dict[str, list[HookMatcher]]:
    hooks = {"PreToolUse": [HookMatcher(matcher=matcher, hooks=[asgp_pre_tool_use_hook(guard)])]}
    if scan_results:
        hooks["PostToolUse"] = [
            HookMatcher(matcher=matcher, hooks=[asgp_post_tool_use_hook(guard)], on_failure="block")
        ]
    return hooks


# --- coverage (ASGP-47) ---------------------------------------------------------------------

_ALL_TOOLS = (None, "", "*")


def check_coverage(options: Any) -> CoverageReport:
    """List what ASGP does not guard in ``ClaudeAgentOptions`` (advisory).

    The ``PreToolUse`` hook from ``asgp_hooks`` (no matcher) sees every tool call. The
    ``can_use_tool`` callback alone does not: the SDK asks it only when no rule has decided
    already, so tools in ``allowed_tools`` and modes such as ``bypassPermissions`` skip it.
    """
    hooks = getattr(options, "hooks", None) or {}
    matchers = [
        matcher
        for matcher in hooks.get("PreToolUse", [])
        if any(is_marked(hook) for hook in getattr(matcher, "hooks", []) or [])
    ]
    if any(getattr(matcher, "matcher", None) in _ALL_TOOLS for matcher in matchers):
        return build_report(["all tools (PreToolUse hook)"], [], [], [])

    guarded: list[str] = []
    unguarded: list[str] = []
    unchecked: list[str] = []
    notes: list[str] = []
    for matcher in matchers:
        guarded.append(f"tools matching {matcher.matcher!r} (PreToolUse hook)")
    if matchers:
        unchecked.append("tools not matching the PreToolUse matcher")
        notes.append(
            "The ASGP PreToolUse hook has a matcher, so other tools are not verified by it. "
            "Use asgp_hooks(guard) without a matcher."
        )
    if is_marked(getattr(options, "can_use_tool", None)):
        guarded.append("tools that ask for permission (can_use_tool)")
        mode = getattr(options, "permission_mode", None)
        allowed = list(getattr(options, "allowed_tools", None) or [])
        if mode == "bypassPermissions":
            unguarded.append("all tools (permission_mode='bypassPermissions')")
            notes.append(
                "permission_mode='bypassPermissions' never asks can_use_tool, so ASGP sees no "
                "call. Add the PreToolUse hook (asgp_hooks)."
            )
        elif mode == "acceptEdits":
            unchecked.append("file edits (permission_mode='acceptEdits')")
            notes.append(
                "permission_mode='acceptEdits' approves file edits without asking can_use_tool. "
                "Add the PreToolUse hook (asgp_hooks)."
            )
        if allowed:
            unguarded += allowed
            notes.append(
                f"allowed_tools ({', '.join(allowed)}) are approved without asking can_use_tool, "
                "so ASGP never sees them. Add the PreToolUse hook (asgp_hooks)."
            )
    if not guarded:
        unguarded.append("all tools")
        notes.append("No ASGP hook or callback is configured: no tool call is verified.")
    return build_report(guarded, unguarded, unchecked, notes)
