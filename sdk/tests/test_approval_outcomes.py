"""ASGP-30: an approval that times out or is rejected is reported as such, not as a policy block.

Runs the real backend pipeline in-process; the "human" resolves approvals through the API.
"""

import asyncio
import json
import logging
import threading
from collections.abc import Iterator
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from uuid import uuid4

import httpx
import pytest
from asgp_sdk import ASGPClient, ToolGuard
from asgp_sdk.adapters.raw import GuardedToolbox
from asgp_sdk.exceptions import ApprovalTimeout, RequestRejected, VerificationUnavailable
from asgp_sdk.guard import ApprovalOutcome

from tests_support.harness import InProcessClient, gateway, resolve, setup_mail_session

SEND = {"to": "reviewer@example.test", "body": "ok"}
TIMEOUT_START = "Blocked by ASGP: APPROVAL_TIMEOUT. A human approval was requested, but nobody"
REJECTED = (
    "Blocked by ASGP: APPROVAL_REJECTED. "
    "A human rejected this call in the ASGP dashboard; it did not run."
)


def human(client, resolution: str | None):
    """An ``on_wait`` hook: the human acts while the agent waits (None: nobody acts)."""
    if resolution is None:
        return None
    return lambda approval_id: resolve(client, approval_id, resolution)


# --- ToolGuard ----------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("resolution", "approved", "reason"),
    [
        ("approved", True, None),
        ("rejected", False, "APPROVAL_REJECTED"),
        (None, False, "APPROVAL_TIMEOUT"),
    ],
)
def test_resolve_approval_reports_how_the_wait_ended(tmp_path: Path, resolution, approved, reason):
    with gateway(tmp_path) as client:
        api = InProcessClient(client, on_wait=human(client, resolution))
        guard = ToolGuard(api, session_id=setup_mail_session(client), approval_timeout_seconds=7)
        decision = guard.check("send_email", SEND)
        outcome = guard.resolve_approval(decision)

    assert decision.reason_codes == ("RISK_THRESHOLD_ESCALATE",)
    assert outcome.approved is approved and outcome.reason_code == reason
    if reason == "APPROVAL_TIMEOUT":
        assert outcome.message.startswith(TIMEOUT_START)
        assert "within 7 s" in outcome.message and "ASGP dashboard" in outcome.message
    if reason == "APPROVAL_REJECTED":
        assert outcome.message == REJECTED


def test_wait_for_approval_keeps_its_bool_contract(tmp_path: Path) -> None:
    with gateway(tmp_path) as client:
        api = InProcessClient(client, on_wait=human(client, "approved"))
        guard = ToolGuard(api, session_id=setup_mail_session(client))
        assert guard.wait_for_approval(guard.check("send_email", SEND)) is True


def test_check_approval_is_non_blocking_and_distinguishes_states(tmp_path: Path) -> None:
    with gateway(tmp_path) as client:
        guard = ToolGuard(InProcessClient(client), session_id=setup_mail_session(client))
        pending = guard.check("send_email", SEND)
        assert guard.check_approval(pending).status == "pending"
        assert guard.poll_approval(pending) == "pending"

        resolve(client, pending.approval_id, "rejected")
        assert guard.check_approval(pending).reason_code == "APPROVAL_REJECTED"
        assert guard.poll_approval(pending) == "rejected"  # older callers see the same values

        approved = guard.check("send_email", {**SEND, "body": "second"})
        resolve(client, approved.approval_id, "approved")
        assert guard.check_approval(approved).approved
        assert guard.check_approval(approved).reason_code == "APPROVAL_CONSUMED"  # once only


def test_unavailable_approval_lookups_fail_closed(tmp_path: Path) -> None:
    class Down:
        def get_approval(self, approval_id):
            raise ConnectionError("down")

        def consume_approval(self, approval_id, action_id):
            raise AssertionError("never consumed")

        def wait_for_approval(self, approval_id, action_id, **_):
            raise ConnectionError("down")

    with gateway(tmp_path) as client:
        decision = ToolGuard(InProcessClient(client), session_id=setup_mail_session(client)).check(
            "send_email", SEND
        )
    guard = ToolGuard(Down(), session_id=decision.action_id)
    assert guard.check_approval(decision).reason_code == "ASGP_UNAVAILABLE"
    assert guard.resolve_approval(decision).reason_code == "ASGP_UNAVAILABLE"
    assert ToolGuard(object(), session_id=uuid4()).resolve_approval(decision) == ApprovalOutcome(
        "denied", "ASGP_UNAVAILABLE"
    )


def test_the_wait_is_logged(tmp_path: Path, caplog) -> None:
    with gateway(tmp_path) as client, caplog.at_level(logging.INFO, logger="asgp_sdk"):
        guard = ToolGuard(InProcessClient(client), session_id=setup_mail_session(client))
        decision = guard.check("send_email", SEND)
        guard.resolve_approval(decision)
    assert f"waits up to 300 s for human approval {decision.approval_id}" in caplog.text


# --- ASGPClient against a real HTTP server ------------------------------------------------


@contextmanager
def pending_approval_server(action_id: str) -> Iterator[str]:
    class Handler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:  # noqa: N802 - http.server naming
            body = json.dumps(
                {
                    "approval_id": self.path.rsplit("/", 1)[-1],
                    "action_id": action_id,
                    "status": "pending",
                }
            ).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *_: object) -> None:
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        yield f"http://127.0.0.1:{server.server_address[1]}"
    finally:
        server.shutdown()
        server.server_close()


def test_client_wait_raises_approval_timeout_at_its_deadline() -> None:
    action_id = uuid4()
    with pending_approval_server(str(action_id)) as url:
        with pytest.raises(ApprovalTimeout):
            ASGPClient(url).wait_for_approval(
                uuid4(), action_id, max_wait_seconds=0.2, poll_interval_seconds=0.05
            )


def scripted_asgp(action_id, lookups: list[int | str]) -> tuple[ASGPClient, list[str]]:
    """An ASGPClient whose approval lookups answer, in order, with an HTTP status (an error)
    or an approval state; consumption succeeds. Returns the client and the requests seen."""
    seen: list[str] = []
    answers = iter(lookups)

    def asgp(request: httpx.Request) -> httpx.Response:
        seen.append(f"{request.method} {request.url.path}")
        if request.method == "POST":
            return httpx.Response(200, json={})
        answer = next(answers)
        if isinstance(answer, int):
            return httpx.Response(answer)
        approval_id = request.url.path.rsplit("/", 1)[-1]
        return httpx.Response(
            200, json={"approval_id": approval_id, "action_id": str(action_id), "status": answer}
        )

    client = ASGPClient(
        "http://asgp.test",
        max_retries=0,
        http_client=httpx.Client(transport=httpx.MockTransport(asgp)),
        sleep=lambda _: None,
    )
    return client, seen


def test_client_wait_tolerates_brief_lookup_failures() -> None:
    action_id = uuid4()
    client, seen = scripted_asgp(action_id, [503, "pending", 503, 503, "approved"])
    client.wait_for_approval(uuid4(), action_id, max_wait_seconds=5, max_unavailable_polls=3)
    assert [line.split()[0] for line in seen] == ["GET"] * 5 + ["POST"]  # consumed once


def test_client_wait_fails_closed_after_too_many_failed_lookups_in_a_row() -> None:
    action_id = uuid4()
    client, seen = scripted_asgp(action_id, [503, 503, 503, "approved"])
    with pytest.raises(VerificationUnavailable):
        client.wait_for_approval(uuid4(), action_id, max_wait_seconds=5, max_unavailable_polls=3)
    assert len(seen) == 3 and all(line.startswith("GET") for line in seen)  # never consumed


def test_client_wait_stops_at_once_when_asgp_refuses_the_lookup() -> None:
    action_id = uuid4()
    client, seen = scripted_asgp(action_id, [404, "approved"])
    with pytest.raises(RequestRejected):
        client.wait_for_approval(uuid4(), action_id, max_wait_seconds=5)
    assert len(seen) == 1


def test_guard_reports_an_unreachable_asgp_as_unavailable_not_denied(tmp_path: Path) -> None:
    with gateway(tmp_path) as client:
        api = InProcessClient(client)
        guard = ToolGuard(api, session_id=setup_mail_session(client))
        decision = guard.check("send_email", SEND)
        api.unreachable_lookups = 1
        outcome = guard.check_approval(decision)
        assert outcome.status == "unavailable" and not outcome.approved
        assert outcome.reason_code == "ASGP_UNAVAILABLE"
        assert guard.poll_approval(decision) == "pending"  # the lookup works again
        resolve(client, decision.approval_id, "approved")
        assert guard.check_approval(decision).approved


# --- adapters that wait -------------------------------------------------------------------


@pytest.mark.parametrize(
    ("resolution", "expected"), [("rejected", REJECTED), (None, TIMEOUT_START)]
)
def test_raw_loop_reports_rejection_and_timeout(tmp_path: Path, resolution, expected) -> None:
    sent: list[dict] = []
    with gateway(tmp_path) as client:
        api = InProcessClient(client, on_wait=human(client, resolution))
        guard = ToolGuard(api, session_id=setup_mail_session(client))
        box = GuardedToolbox(guard, {"send_email": lambda **kw: sent.append(kw) or "sent"})
        content, is_error = box.call("send_email", SEND)
    assert is_error and content.startswith(expected) and sent == []


langchain = pytest.importorskip("langchain")


@pytest.mark.parametrize(
    ("resolution", "expected"), [("rejected", REJECTED), (None, TIMEOUT_START)]
)
def test_langchain_wait_mode_reports_rejection_and_timeout(tmp_path, resolution, expected) -> None:
    from asgp_sdk.adapters.langchain import asgp_wrap_tool_call
    from langchain_core.messages import AIMessage
    from langchain_core.tools import tool
    from langgraph.graph import END, START, MessagesState, StateGraph
    from langgraph.prebuilt import ToolNode

    sent: list[str] = []

    @tool
    def send_email(to: str, body: str) -> str:
        """Send an email."""
        sent.append(to)
        return "sent"

    call = {"name": "send_email", "args": SEND, "id": "c-1"}
    with gateway(tmp_path) as client:
        api = InProcessClient(client, on_wait=human(client, resolution))
        guard = ToolGuard(api, session_id=setup_mail_session(client))
        node = ToolNode(
            [send_email], wrap_tool_call=asgp_wrap_tool_call(guard, approval_mode="wait")
        )
        graph = StateGraph(MessagesState)
        graph.add_node("tools", node)
        graph.add_edge(START, "tools")
        graph.add_edge("tools", END)
        app = graph.compile()
        state = {"messages": [AIMessage(content="", tool_calls=[call])]}
        sync_out = app.invoke(state)
        async_out = asyncio.run(
            app.ainvoke({"messages": [AIMessage(content="", tool_calls=[{**call, "id": "c-2"}])]})
        )

    for out in (sync_out, async_out):
        assert out["messages"][-1].content.startswith(expected)
        assert out["messages"][-1].status == "error"
    assert sent == []


claude_agent_sdk = pytest.importorskip("claude_agent_sdk")


def test_claude_agent_sdk_reports_a_timeout(tmp_path: Path) -> None:
    from asgp_sdk.adapters.claude_agent import asgp_can_use_tool, asgp_pre_tool_use_hook
    from claude_agent_sdk.types import PermissionResultDeny, ToolPermissionContext

    with gateway(tmp_path) as client:
        guard = ToolGuard(InProcessClient(client), session_id=setup_mail_session(client))
        denied = asyncio.run(
            asgp_can_use_tool(guard)("send_email", SEND, ToolPermissionContext(tool_use_id="u1"))
        )
        hooked = asyncio.run(
            asgp_pre_tool_use_hook(guard)(
                {"hook_event_name": "PreToolUse", "tool_name": "send_email", "tool_input": SEND},
                "u2",
                {"signal": None},
            )
        )
    assert isinstance(denied, PermissionResultDeny) and denied.message.startswith(TIMEOUT_START)
    reason = hooked["hookSpecificOutput"]["permissionDecisionReason"]
    assert reason.startswith(TIMEOUT_START)
