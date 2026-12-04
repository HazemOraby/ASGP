import asyncio
import inspect
import threading
from uuid import uuid4

import pytest
from asgp_sdk import ActionBlocked, ActionRequest, DecisionOutcome, VerificationResult, protect_tool
from asgp_sdk.exceptions import ApprovalRequired

from demo.tools import CountedDemoTools


class ApprovingVerifier:
    def __init__(self) -> None:
        self.waited = False

    def verify(self, request: ActionRequest) -> VerificationResult:
        return VerificationResult(
            action_id=request.action_id,
            outcome=DecisionOutcome.ESCALATE,
            reason_codes=("RISK_THRESHOLD_ESCALATE",),
            approval_id=uuid4(),
            risk_before=0,
            risk_delta=40,
            risk_after=40,
        )

    def wait_for_approval(self, approval_id, action_id, *, max_wait_seconds=None) -> None:
        self.waited = True


def test_sdk_executes_only_after_approval_wait_succeeds() -> None:
    tools = CountedDemoTools()
    verifier = ApprovingVerifier()
    wrapped = protect_tool(session_id=uuid4(), verifier=verifier)(tools.read_message)

    assert wrapped("msg-1") == "Demo message msg-1"
    assert verifier.waited is True
    assert tools.executions["read_message"] == 1


def test_sdk_without_approval_capability_does_not_execute() -> None:
    tools = CountedDemoTools()

    class EscalatingVerifier:
        def verify(self, request: ActionRequest) -> VerificationResult:
            return VerificationResult(
                action_id=request.action_id,
                outcome=DecisionOutcome.ESCALATE,
                reason_codes=("REVIEW",),
                approval_id=uuid4(),
            )

    wrapped = protect_tool(session_id=uuid4(), verifier=EscalatingVerifier())(tools.read_message)
    with pytest.raises(ApprovalRequired):
        wrapped("msg-1")
    assert tools.executions.get("read_message", 0) == 0


def test_parameter_mutation_during_approval_prevents_execution() -> None:
    executed = 0
    payload = {"recipient": "approved@example.test"}

    class MutatingVerifier(ApprovingVerifier):
        def wait_for_approval(self, approval_id, action_id, *, max_wait_seconds=None) -> None:
            payload["recipient"] = "attacker@example.test"

    def send(data: dict[str, str]) -> None:
        nonlocal executed
        executed += 1

    wrapped = protect_tool(session_id=uuid4(), verifier=MutatingVerifier())(send)
    with pytest.raises(ApprovalRequired, match="parameters changed"):
        wrapped(payload)
    assert executed == 0


def test_async_tool_is_awaitable_and_verification_runs_off_the_event_loop() -> None:
    executed: list[str] = []
    main_thread = threading.get_ident()

    class RecordingVerifier(ApprovingVerifier):
        verify_thread: int | None = None
        approval_thread: int | None = None

        def verify(self, request: ActionRequest) -> VerificationResult:
            self.verify_thread = threading.get_ident()
            return super().verify(request)

        def wait_for_approval(self, approval_id, action_id, *, max_wait_seconds=None) -> None:
            self.approval_thread = threading.get_ident()
            super().wait_for_approval(approval_id, action_id, max_wait_seconds=max_wait_seconds)

    verifier = RecordingVerifier()

    async def send(message: str) -> str:
        executed.append(message)
        return message

    wrapped = protect_tool(session_id=uuid4(), verifier=verifier)(send)
    assert inspect.iscoroutinefunction(wrapped)

    async def invoke() -> str:
        return await wrapped("approved")

    assert asyncio.run(invoke()) == "approved"
    assert executed == ["approved"]
    assert verifier.verify_thread != main_thread
    assert verifier.approval_thread != main_thread


def test_async_block_prevents_tool_execution() -> None:
    executed: list[str] = []

    class BlockingVerifier:
        def verify(self, request: ActionRequest) -> VerificationResult:
            return VerificationResult(
                action_id=request.action_id,
                outcome=DecisionOutcome.BLOCK,
                reason_codes=("TEST_BLOCK",),
            )

    async def send(message: str) -> None:
        executed.append(message)

    wrapped = protect_tool(
        session_id=uuid4(), verifier=BlockingVerifier()
    )(send)
    assert inspect.iscoroutinefunction(wrapped)

    async def invoke() -> None:
        with pytest.raises(ActionBlocked):
            await wrapped("should not run")

    asyncio.run(invoke())
    assert executed == []
