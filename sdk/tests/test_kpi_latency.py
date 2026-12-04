"""ASGP-50: what ASGP costs the agent is measured on every decision and every approval wait."""

import logging
import time
from pathlib import Path

from asgp_sdk import ToolGuard
from asgp_sdk.contracts import DecisionOutcome

from tests_support.harness import USER, InProcessClient, gateway, h, resolve, setup_mail_session

SEND = {"to": "reviewer@example.test", "body": "ok"}


class SlowVerifier:
    """Adds a known delay in front of the real in-process verifier."""

    def __init__(self, inner: InProcessClient, delay_seconds: float) -> None:
        self.inner = inner
        self.delay_seconds = delay_seconds

    def verify(self, request):
        time.sleep(self.delay_seconds)
        return self.inner.verify(request)


def test_each_decision_carries_client_and_backend_latency(tmp_path: Path) -> None:
    seen = []
    with gateway(tmp_path) as client:
        api = SlowVerifier(InProcessClient(client), delay_seconds=0.02)
        guard = ToolGuard(api, session_id=setup_mail_session(client), on_decision=seen.append)
        decision = guard.check("read_email", {"limit": 1})

    assert decision.outcome is DecisionOutcome.ALLOW
    # The agent waited at least for the added delay plus the backend's own pipeline.
    assert decision.server_latency_ms is not None and decision.server_latency_ms > 0
    assert decision.client_latency_ms >= 20
    assert decision.client_latency_ms > decision.server_latency_ms
    assert seen == [decision]


def test_an_unanswered_call_still_records_what_the_agent_waited() -> None:
    class Down:
        def verify(self, _request):
            time.sleep(0.01)
            raise ConnectionError("down")

    seen = []
    session_id = "00000000-0000-4000-8000-000000000001"
    guard = ToolGuard(Down(), session_id=session_id, on_decision=seen.append)
    decision = guard.check("read_email", {})

    assert decision.outcome is DecisionOutcome.BLOCK and decision.unavailable
    assert decision.client_latency_ms >= 10
    assert decision.server_latency_ms is None  # the backend never answered
    assert seen == [decision]


def test_a_cached_decision_is_not_reported_twice(tmp_path: Path) -> None:
    seen = []
    with gateway(tmp_path) as client:
        guard = ToolGuard(
            InProcessClient(client), session_id=setup_mail_session(client), on_decision=seen.append
        )
        first = guard.check("read_email", {"limit": 1}, call_id="c1")
        again = guard.check("read_email", {"limit": 1}, call_id="c1")

    assert again is first
    assert seen == [first]


def test_a_failing_hook_never_changes_the_decision(tmp_path: Path, caplog) -> None:
    def broken(*_args):
        raise RuntimeError("collector down")

    with gateway(tmp_path) as client:
        api = InProcessClient(client, on_wait=lambda approval_id: resolve(client, approval_id))
        guard = ToolGuard(
            api,
            session_id=setup_mail_session(client),
            on_decision=broken,
            on_approval=broken,
            approval_timeout_seconds=5,
        )
        with caplog.at_level(logging.WARNING, logger="asgp_sdk"):
            allowed = guard.check("read_email", {"limit": 1})
            escalated = guard.check("send_email", SEND)
            outcome = guard.resolve_approval(escalated)

    assert allowed.outcome is DecisionOutcome.ALLOW
    assert escalated.outcome is DecisionOutcome.ESCALATE
    assert outcome.approved
    assert "measurement hook failed" in caplog.text


def test_approval_wait_is_measured_as_the_agent_saw_it(tmp_path: Path) -> None:
    reported = []

    with gateway(tmp_path) as client:

        def human(approval_id):
            time.sleep(0.05)  # the human takes a moment before approving
            resolve(client, approval_id)

        api = InProcessClient(client, on_wait=human)
        guard = ToolGuard(
            api,
            session_id=setup_mail_session(client),
            approval_timeout_seconds=5,
            on_approval=lambda decision, outcome: reported.append((decision, outcome)),
        )
        decision = guard.check("send_email", SEND)
        outcome = guard.resolve_approval(decision)
        backend = client.get("/api/v1/metrics/pipeline", headers=h(USER)).json()

    assert outcome.approved
    assert outcome.waited_ms is not None and outcome.waited_ms >= 50
    assert reported == [(decision, outcome)]
    # The backend counts the same approval, from request to decision, with no identifying detail.
    waits = backend["approval_wait_ms"]
    assert waits["resolved_count"] == 1
    assert waits["pending_count"] == 0
    assert 50 <= waits["median"] == waits["p95"] == waits["max"]
