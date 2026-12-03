"""OpenAI Agents SDK adapter: ESCALATE pauses the run and resumes after the ASGP decision (ASGP-22).

Real ``Runner`` runs with a scripted model against the real ASGP backend pipeline.
"""

import inspect
import json
from pathlib import Path
from typing import Any

import anyio
import pytest
from agents import Agent, FunctionTool, Runner, function_tool, set_tracing_disabled
from agents.items import ModelResponse
from agents.models.interface import Model
from agents.run_state import RunState
from agents.usage import Usage
from asgp_sdk import ToolGuard
from asgp_sdk.adapters.openai_agents import (
    guard_function_tool,
    guard_tools,
    resolve_asgp_approvals,
)
from openai.types.responses import (
    ResponseFunctionToolCall,
    ResponseOutputMessage,
    ResponseOutputText,
)

from tests_support.harness import InProcessClient, expire, gateway, resolve, setup_mail_session

set_tracing_disabled(True)  # no trace export from tests


class _ScriptedModel(Model):
    def __init__(self, turns: list[list[Any]]) -> None:
        self._turns = list(turns)
        self.inputs: list[Any] = []

    async def get_response(self, system_instructions, input, *args: Any, **kwargs: Any):
        self.inputs.append(input)
        output = self._turns.pop(0) if self._turns else [_final_message("done")]
        return ModelResponse(output=output, usage=Usage(), response_id=None)

    def stream_response(self, *args: Any, **kwargs: Any):  # pragma: no cover - unused
        raise NotImplementedError


def _tool_call(name: str, arguments: dict[str, Any], call_id: str) -> ResponseFunctionToolCall:
    return ResponseFunctionToolCall(
        id=f"fc_{call_id}",
        call_id=call_id,
        name=name,
        arguments=json.dumps(arguments),
        type="function_call",
        status="completed",
    )


def _final_message(text: str) -> ResponseOutputMessage:
    return ResponseOutputMessage(
        id="msg_final",
        role="assistant",
        status="completed",
        type="message",
        content=[ResponseOutputText(text=text, type="output_text", annotations=[])],
    )


def _tool_outputs(model: _ScriptedModel) -> dict[str, str]:
    outputs: dict[str, str] = {}
    for turn_input in model.inputs:
        if not isinstance(turn_input, list):
            continue
        for item in turn_input:
            if isinstance(item, dict) and item.get("type") == "function_call_output":
                outputs[item["call_id"]] = str(item["output"])
    return outputs


def _mail_tools(calls: list[str]) -> list[FunctionTool]:
    @function_tool
    def read_email(limit: int = 1) -> str:
        """Read inbox emails."""
        calls.append("read_email")
        return "One new email from the reviewer."

    @function_tool
    def send_email(to: str, body: str) -> str:
        """Send an email."""
        calls.append("send_email")
        return f"sent to {to}"

    return [read_email, send_email]


class _CountingClient(InProcessClient):
    def __init__(self, client: Any) -> None:
        super().__init__(client)
        self.verified: list[str] = []

    def verify(self, request):
        self.verified.append(request.tool_name)
        return super().verify(request)


def _setup(tmp_path: Path, calls: list[str]):
    """Yield (client, api, guard, model, agent) for one send_email that ASGP escalates."""
    ctx = gateway(tmp_path)
    client = ctx.__enter__()
    api = _CountingClient(client)
    sid = setup_mail_session(client)
    guard = ToolGuard(api, session_id=sid, approval_timeout_seconds=1.0)
    model = _ScriptedModel(
        [
            [_tool_call("send_email", {"to": "reviewer@example.test", "body": "hi"}, "c-send")],
            [_final_message("finished")],
        ]
    )
    agent = Agent(
        name="mail-assistant",
        model=model,
        tools=guard_tools(_mail_tools(calls), guard, approval_mode="interrupt"),
    )
    return ctx, client, api, guard, model, agent


def test_escalate_pauses_and_resumes_after_human_approval(tmp_path: Path) -> None:
    calls: list[str] = []
    ctx, client, api, guard, model, agent = _setup(tmp_path, calls)
    try:
        result = anyio.run(Runner.run, agent, "Reply to the reviewer")
        # The run paused instead of holding a worker; the tool did not run.
        assert [item.tool_name for item in result.interruptions] == ["send_email"]
        assert calls == []

        state = result.to_state()
        settled = anyio.run(resolve_asgp_approvals, state, guard)
        assert settled.pending == ("c-send",) and not settled.approved  # nobody decided yet

        approval_id = guard.check("send_email", {}, call_id="c-send").approval_id  # cached
        resolve(client, approval_id, "approved")  # the human approves in the dashboard
        settled = anyio.run(resolve_asgp_approvals, state, guard)
        assert settled.approved == ("c-send",)

        resumed = anyio.run(Runner.run, agent, state)
        assert resumed.final_output == "finished"
        assert calls == ["send_email"]  # ran exactly once
        assert _tool_outputs(model)["c-send"] == "sent to reviewer@example.test"
        assert api.verified == ["send_email"]  # one verification across pause and resume
        assert api.get_approval(approval_id).status.value == "consumed"
    finally:
        ctx.__exit__(None, None, None)


def test_rejected_approval_never_runs_the_tool(tmp_path: Path) -> None:
    calls: list[str] = []
    ctx, client, api, guard, model, agent = _setup(tmp_path, calls)
    try:
        result = anyio.run(Runner.run, agent, "Reply to the reviewer")
        state = result.to_state()
        resolve(client, guard.check("send_email", {}, call_id="c-send").approval_id, "rejected")

        settled = anyio.run(resolve_asgp_approvals, state, guard)
        assert settled.rejected == ("c-send",)

        resumed = anyio.run(Runner.run, agent, state)
        assert resumed.final_output == "finished"
        assert calls == []
        output = _tool_outputs(model)["c-send"]
        if "rejection_message" in inspect.signature(RunState.reject).parameters:
            assert output.startswith("Blocked by ASGP")
        else:  # openai-agents < rejection_message support: the SDK's own default text
            assert "not approved" in output
    finally:
        ctx.__exit__(None, None, None)


def test_approving_in_the_sdk_alone_does_not_bypass_asgp(tmp_path: Path) -> None:
    calls: list[str] = []
    ctx, client, api, guard, model, agent = _setup(tmp_path, calls)
    try:
        result = anyio.run(Runner.run, agent, "Reply to the reviewer")
        state = result.to_state()
        for item in state.get_interruptions():
            state.approve(item)  # the app approves, but the ASGP approval is still pending

        resumed = anyio.run(Runner.run, agent, state)
        assert resumed.final_output == "finished"
        assert calls == []  # fail closed: ASGP is the authority
        assert _tool_outputs(model)["c-send"].startswith("Blocked by ASGP")
    finally:
        ctx.__exit__(None, None, None)


def test_sdk_approval_runs_tool_once_asgp_has_approved(tmp_path: Path) -> None:
    calls: list[str] = []
    ctx, client, api, guard, model, agent = _setup(tmp_path, calls)
    try:
        result = anyio.run(Runner.run, agent, "Reply to the reviewer")
        state = result.to_state()
        approval_id = guard.check("send_email", {}, call_id="c-send").approval_id
        resolve(client, approval_id, "approved")
        for item in state.get_interruptions():
            state.approve(item)  # app skips resolve_asgp_approvals; the guardrail checks ASGP

        resumed = anyio.run(Runner.run, agent, state)
        assert resumed.final_output == "finished"
        assert calls == ["send_email"]
        assert api.get_approval(approval_id).status.value == "consumed"
    finally:
        ctx.__exit__(None, None, None)


REJECTION_SUPPORTED = "rejection_message" in inspect.signature(RunState.reject).parameters


def test_brief_outage_keeps_the_call_pending_until_asgp_answers(tmp_path: Path) -> None:
    calls: list[str] = []
    ctx, client, api, guard, model, agent = _setup(tmp_path, calls)
    try:
        result = anyio.run(Runner.run, agent, "Reply to the reviewer")
        state = result.to_state()
        approval_id = guard.check("send_email", {}, call_id="c-send").approval_id
        resolve(client, approval_id, "approved")

        api.unreachable_lookups = 1  # ASGP cannot be asked right now
        settled = anyio.run(resolve_asgp_approvals, state, guard)
        assert settled.pending == ("c-send",) and not settled.rejected  # not refused for good
        assert api.get_approval(approval_id).status.value == "approved"  # not consumed

        settled = anyio.run(resolve_asgp_approvals, state, guard)  # ASGP is back
        assert settled.approved == ("c-send",)
        resumed = anyio.run(Runner.run, agent, state)
        assert calls == ["send_email"]
        assert resumed.final_output == "finished"
    finally:
        ctx.__exit__(None, None, None)


@pytest.mark.parametrize(
    ("end", "reason"),
    [("rejected", "APPROVAL_REJECTED"), ("expired", "APPROVAL_EXPIRED")],
)
def test_rejected_item_reports_the_real_reason(tmp_path: Path, end: str, reason: str) -> None:
    calls: list[str] = []
    ctx, client, api, guard, model, agent = _setup(tmp_path, calls)
    try:
        result = anyio.run(Runner.run, agent, "Reply to the reviewer")
        state = result.to_state()
        approval_id = guard.check("send_email", {}, call_id="c-send").approval_id
        if end == "rejected":
            resolve(client, approval_id, "rejected")
        else:
            expire(client, approval_id)

        settled = anyio.run(resolve_asgp_approvals, state, guard)
        assert settled.rejected == ("c-send",)
        anyio.run(Runner.run, agent, state)
        assert calls == []
        if REJECTION_SUPPORTED:
            output = _tool_outputs(model)["c-send"]
            assert output.startswith(f"Blocked by ASGP: {reason}. ")
            assert "APPROVAL_NOT_GRANTED" not in output
    finally:
        ctx.__exit__(None, None, None)


def test_guardrail_reports_an_unreachable_asgp_and_never_runs_the_tool(tmp_path: Path) -> None:
    calls: list[str] = []
    ctx, client, api, guard, model, agent = _setup(tmp_path, calls)
    try:
        result = anyio.run(Runner.run, agent, "Reply to the reviewer")
        state = result.to_state()
        approval_id = guard.check("send_email", {}, call_id="c-send").approval_id
        resolve(client, approval_id, "approved")
        for item in state.get_interruptions():
            state.approve(item)  # the app approves without resolve_asgp_approvals
        api.unreachable_lookups = 1  # ... and the guardrail cannot reach ASGP

        anyio.run(Runner.run, agent, state)
        assert calls == []  # fail closed
        output = _tool_outputs(model)["c-send"]
        assert output.startswith("Blocked by ASGP: ASGP_UNAVAILABLE. ASGP could not be reached")
        assert api.get_approval(approval_id).status.value == "approved"  # still usable later
    finally:
        ctx.__exit__(None, None, None)


def test_allowed_and_blocked_calls_do_not_pause(tmp_path: Path) -> None:
    calls: list[str] = []
    with gateway(tmp_path) as client:
        api = InProcessClient(client)
        guard = ToolGuard(api, session_id=setup_mail_session(client))
        model = _ScriptedModel(
            [[_tool_call("read_email", {"limit": 1}, "c-read")], [_final_message("finished")]]
        )
        agent = Agent(
            name="mail-assistant",
            model=model,
            tools=guard_tools(_mail_tools(calls), guard, approval_mode="interrupt"),
        )
        result = anyio.run(Runner.run, agent, "Read my inbox")
    assert result.interruptions == []
    assert result.final_output == "finished"
    assert calls == ["read_email"]


def test_other_tools_are_left_to_the_application(tmp_path: Path) -> None:
    calls: list[str] = []

    @function_tool(needs_approval=True)
    def archive_email(message_id: str) -> str:
        """Archive an email (the app's own approval policy)."""
        calls.append("archive_email")
        return "archived"

    with gateway(tmp_path) as client:
        api = InProcessClient(client)
        guard = ToolGuard(api, session_id=setup_mail_session(client))
        model = _ScriptedModel(
            [[_tool_call("archive_email", {"message_id": "m-1"}, "c-arch")], [_final_message("x")]]
        )
        agent = Agent(name="mail-assistant", model=model, tools=[archive_email])
        result = anyio.run(Runner.run, agent, "Archive it")
        state = result.to_state()
        settled = anyio.run(resolve_asgp_approvals, state, guard)
    assert settled.skipped == ("c-arch",) and not settled.approved
    assert [item.tool_name for item in state.get_interruptions()] == ["archive_email"]
    assert calls == []


def test_interrupt_mode_refuses_tools_with_their_own_approval_policy(tmp_path: Path) -> None:
    @function_tool(needs_approval=True)
    def send_email(to: str, body: str) -> str:
        """Send an email."""
        return "sent"

    with gateway(tmp_path) as client:
        guard = ToolGuard(InProcessClient(client), session_id=setup_mail_session(client))
        with pytest.raises(ValueError, match="already has needs_approval"):
            guard_function_tool(send_email, guard, approval_mode="interrupt")
        with pytest.raises(ValueError, match="approval_mode"):
            guard_function_tool(send_email, guard, approval_mode="later")  # type: ignore[arg-type]
