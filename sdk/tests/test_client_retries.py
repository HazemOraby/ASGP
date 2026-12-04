"""ASGP-27: the client retries brief failures, and outages do not count as policy blocks.

The HTTP layer is scripted with ``httpx.MockTransport`` (or a real local server for connection
reuse); waits are recorded instead of slept.
"""

import json
import threading
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from email.utils import format_datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from uuid import uuid4

import httpx
import pytest
from asgp_sdk import (
    ASGPClient,
    Ed25519KeyPair,
    RateLimited,
    RequestRejected,
    RunTerminated,
    ToolGuard,
    VerificationUnavailable,
)
from asgp_sdk.contracts import ActionRequest, ContentIngressRequest, DecisionOutcome

SESSION = "00000000-0000-0000-0000-0000000000a1"
Step = int | tuple[int, dict[str, str]] | Exception


def allow_body(request: httpx.Request) -> dict:
    action_id = json.loads(request.content)["action_id"]
    return {"action_id": action_id, "outcome": "ALLOW", "reason_codes": ["TOOL_ALLOWED"]}


class Script:
    """Answers requests from a list of steps: a status, ``(status, headers)`` or an exception.

    A ``200`` answers like ``/actions/verify`` (ALLOW). The last step repeats.
    """

    def __init__(self, *steps: Step) -> None:
        self.steps = list(steps)
        self.requests: list[httpx.Request] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        step = self.steps.pop(0) if len(self.steps) > 1 else self.steps[0]
        if isinstance(step, Exception):
            raise step
        status, headers = step if isinstance(step, tuple) else (step, {})
        body = allow_body(request) if status == 200 else {"detail": "scripted"}
        return httpx.Response(status, json=body, headers=headers)


def make_client(script: Script, sleeps: list[float], **kwargs) -> ASGPClient:
    return ASGPClient(
        "http://asgp.test",
        api_key="agent-key",
        http_client=httpx.Client(transport=httpx.MockTransport(script)),
        sleep=sleeps.append,
        **kwargs,
    )


def action() -> ActionRequest:
    return ActionRequest(session_id=SESSION, tool_name="read_email", parameters={"limit": 1})


# --- retries ------------------------------------------------------------------------------


def test_transient_429_and_503_then_success_returns_the_decision() -> None:
    script = Script((429, {"Retry-After": "1"}), 503, 200)
    sleeps: list[float] = []
    result = make_client(script, sleeps).verify(action())
    assert result.outcome is DecisionOutcome.ALLOW
    assert len(script.requests) == 3
    assert sleeps[0] == 1.0  # Retry-After honoured
    assert 0.125 <= sleeps[1] <= 0.5  # second retry: jittered backoff (0.25 * 2, halved at most)


def test_retries_are_bounded_then_fail_closed() -> None:
    script = Script(503)
    sleeps: list[float] = []
    with pytest.raises(VerificationUnavailable) as raised:
        make_client(script, sleeps, max_retries=3).verify(action())
    assert not isinstance(raised.value, RateLimited | RequestRejected)
    assert len(script.requests) == 4 and len(sleeps) == 3


def test_backoff_grows_and_is_capped() -> None:
    sleeps: list[float] = []
    client = make_client(Script(500), sleeps, max_retries=5, max_backoff_seconds=1.0)
    with pytest.raises(VerificationUnavailable):
        client.verify(action())
    ceilings = [0.25, 0.5, 1.0, 1.0, 1.0]
    assert all(c / 2 <= s <= c for s, c in zip(sleeps, ceilings, strict=True))


def test_no_retries_when_disabled() -> None:
    script = Script(503, 200)
    with pytest.raises(VerificationUnavailable):
        make_client(script, [], max_retries=0).verify(action())
    assert len(script.requests) == 1


def test_persistent_429_raises_rate_limited_with_retry_after() -> None:
    script = Script((429, {"Retry-After": "2"}))
    sleeps: list[float] = []
    with pytest.raises(RateLimited) as raised:
        make_client(script, sleeps).verify(action())
    assert raised.value.retry_after_seconds == 2.0
    assert len(script.requests) == 3 and sleeps == [2.0, 2.0]


def test_retry_after_above_the_cap_is_not_waited_for() -> None:
    script = Script((429, {"Retry-After": "45"}), 200)
    sleeps: list[float] = []
    with pytest.raises(RateLimited):
        make_client(script, sleeps, max_retry_after_seconds=10).verify(action())
    assert len(script.requests) == 1 and sleeps == []


def test_retry_after_as_http_date() -> None:
    when = format_datetime(datetime.now(UTC) + timedelta(seconds=3), usegmt=True)
    sleeps: list[float] = []
    result = make_client(Script((503, {"Retry-After": when}), 200), sleeps).verify(action())
    assert result.outcome is DecisionOutcome.ALLOW
    assert 1.0 <= sleeps[0] <= 3.0


@pytest.mark.parametrize("value", ["soon", "nan", "inf", "-5"])
def test_unusable_retry_after_falls_back_to_backoff(value: str) -> None:
    sleeps: list[float] = []
    make_client(Script((429, {"Retry-After": value}), 200), sleeps).verify(action())
    assert len(sleeps) == 1 and sleeps[0] <= 0.25


@pytest.mark.parametrize("status", [400, 401, 403, 404, 409, 413, 422])
def test_other_4xx_is_never_retried(status: int) -> None:
    script = Script(status, 200)
    sleeps: list[float] = []
    with pytest.raises(RequestRejected) as raised:
        make_client(script, sleeps).verify(action())
    assert raised.value.status_code == status
    assert len(script.requests) == 1 and sleeps == []


def test_connection_errors_are_retried() -> None:
    request = httpx.Request("POST", "http://asgp.test")
    script = Script(
        httpx.ConnectError("refused", request=request),
        httpx.RemoteProtocolError("server closed the kept-alive connection", request=request),
        200,
    )
    result = make_client(script, []).verify(action())
    assert result.outcome is DecisionOutcome.ALLOW and len(script.requests) == 3


def test_read_timeout_is_not_retried() -> None:
    script = Script(httpx.ReadTimeout("slow", request=httpx.Request("POST", "http://a")), 200)
    with pytest.raises(VerificationUnavailable):
        make_client(script, []).verify(action())
    assert len(script.requests) == 1


def test_signed_requests_are_signed_again_for_each_attempt() -> None:
    script = Script(503, 503, 200)
    signer = Ed25519KeyPair.generate().signer(uuid4())
    client = make_client(script, [], signer=signer, intent_anchor_hash="a" * 64)
    client.verify(action())
    sent = [json.loads(request.content) for request in script.requests]
    assert len({body["nonce"] for body in sent}) == 3  # a retry never replays a nonce
    assert [body["sequence"] for body in sent] == [1, 2, 3]
    assert len({body["action_id"] for body in sent}) == 1  # still the same action


def test_content_ingress_and_approval_lookups_retry_too() -> None:
    def ingress(request: httpx.Request) -> httpx.Response:
        calls.append(request.url.path)
        if len(calls) == 1:
            return httpx.Response(503)
        return httpx.Response(
            200, json={"disposition": "clean", "safe_content": "ok", "max_confidence": 0.0}
        )

    calls: list[str] = []
    client = ASGPClient(
        "http://asgp.test",
        http_client=httpx.Client(transport=httpx.MockTransport(ingress)),
        sleep=lambda _: None,
    )
    result = client.ingest_content(
        ContentIngressRequest(session_id=SESSION, content="hello", source="tool:x")
    )
    assert result.safe_content == "ok" and calls == ["/api/v1/content/ingress"] * 2

    approval = Script(503, 404)
    client = make_client(approval, [])
    with pytest.raises(RequestRejected):
        client.get_approval(uuid4())
    assert len(approval.requests) == 2


def test_stateless_content_scan_retries_and_parses_findings() -> None:
    calls: list[httpx.Request] = []

    def scan(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        if len(calls) == 1:
            return httpx.Response(503)
        return httpx.Response(
            200,
            json={
                "suspicious": True,
                "max_confidence": 0.9,
                "findings": [
                    {
                        "code": "PROMPT_INJECTION",
                        "kind": "prompt_injection",
                        "severity": "high",
                        "confidence": 0.9,
                        "evidence": "instruction-like metadata",
                        "risk_delta": 20,
                    }
                ],
            },
        )

    client = ASGPClient(
        "http://asgp.test",
        api_key="admin-key-for-content-scan",
        http_client=httpx.Client(transport=httpx.MockTransport(scan)),
        sleep=lambda _: None,
    )
    result = client.scan_content("untrusted tool metadata", source="mcp-tool-metadata")
    assert result.suspicious and result.findings[0].code == "PROMPT_INJECTION"
    assert [request.url.path for request in calls] == ["/api/v1/content/scan"] * 2
    assert calls[-1].headers["X-ASGP-Key"] == "admin-key-for-content-scan"
    assert json.loads(calls[-1].content) == {
        "content": "untrusted tool metadata",
        "source": "mcp-tool-metadata",
    }
    client.close()


# --- connection reuse and lifecycle -------------------------------------------------------


@contextmanager
def keep_alive_server() -> Iterator[tuple[str, list[int]]]:
    """A real HTTP/1.1 server recording the client port of every request."""
    ports: list[int] = []

    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def do_POST(self) -> None:  # noqa: N802 - http.server naming
            ports.append(self.client_address[1])
            length = int(self.headers["Content-Length"])
            request = json.loads(self.rfile.read(length))
            body = json.dumps(
                {
                    "action_id": request["action_id"],
                    "outcome": "ALLOW",
                    "reason_codes": ["TOOL_ALLOWED"],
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
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{server.server_address[1]}", ports
    finally:
        server.shutdown()
        server.server_close()


def test_one_connection_is_reused_across_requests() -> None:
    with keep_alive_server() as (url, ports), ASGPClient(url) as client:
        for _ in range(3):
            assert client.verify(action()).outcome is DecisionOutcome.ALLOW
    assert len(ports) == 3
    assert len(set(ports)) == 1  # every request used the same TCP connection


def test_close_and_context_manager_only_close_an_owned_pool() -> None:
    with ASGPClient("http://asgp.test") as owned:
        pass
    assert owned._http.is_closed

    shared = httpx.Client()
    ASGPClient("http://asgp.test", http_client=shared).close()
    assert not shared.is_closed
    shared.close()


# --- ToolGuard: outages are not policy blocks ---------------------------------------------


def guard_for(script: Script, **kwargs) -> ToolGuard:
    return ToolGuard(make_client(script, []), session_id=SESSION, **kwargs)


def test_transient_failures_end_in_allow_without_counting_a_block() -> None:
    guard = guard_for(Script((429, {"Retry-After": "0"}), 503, 200))
    decision = guard.check("read_email", {"limit": 1})
    assert decision.outcome is DecisionOutcome.ALLOW
    assert guard.blocks == 0 and guard.unavailable == 0


def test_persistent_outage_blocks_every_call_and_stops_the_run_separately() -> None:
    script = Script(503)
    guard = guard_for(script, max_blocks=2, max_unavailable=3)
    decisions = [guard.check("read_email", {}) for _ in range(3)]
    assert all(d.outcome is DecisionOutcome.BLOCK for d in decisions)  # fail closed
    assert all(d.reason_codes == ("ASGP_UNAVAILABLE",) and d.unavailable for d in decisions)
    assert guard.blocks == 0 and guard.unavailable == 3  # not policy blocks
    with pytest.raises(RunTerminated) as raised:
        guard.check("read_email", {})
    assert raised.value.reason_code == "RUN_TERMINATED_ASGP_UNAVAILABLE"
    assert "unavailable" in str(raised.value)
    assert len(script.requests) == 9  # 3 calls x (1 + 2 retries); the 4th never left the SDK


def test_rate_limiting_has_its_own_reason_code() -> None:
    decision = guard_for(Script((429, {"Retry-After": "0"}))).check("read_email", {})
    assert decision.outcome is DecisionOutcome.BLOCK
    assert decision.reason_codes == ("ASGP_RATE_LIMITED",) and decision.unavailable
    assert decision.message == "Blocked by ASGP: ASGP_RATE_LIMITED"


def test_a_decision_resets_the_consecutive_outage_count() -> None:
    script = Script(503, 503, 503, 200, 503, 503, 503)
    guard = guard_for(script, max_unavailable=2)
    assert guard.check("read_email", {}).unavailable
    assert guard.check("read_email", {}).allowed  # retries of call 2 succeed on the 4th answer
    assert guard.unavailable == 0
    assert guard.check("read_email", {}).unavailable
    assert not guard.terminated


def test_rejected_requests_count_as_blocks_not_outages() -> None:
    guard = guard_for(Script(422), max_blocks=1)
    decision = guard.check("read_email", {})
    assert decision.reason_codes == ("ASGP_REQUEST_REJECTED",) and not decision.unavailable
    assert guard.blocks == 1 and guard.unavailable == 0
    with pytest.raises(RunTerminated) as raised:
        guard.check("read_email", {})
    assert raised.value.reason_code == "RUN_TERMINATED"


class Raising:
    def __init__(self, error: Callable[[], Exception]) -> None:
        self.error = error

    def verify(self, request: ActionRequest):
        raise self.error()


@pytest.mark.parametrize(
    ("error", "reason", "outage"),
    [
        (lambda: ConnectionError("down"), "ASGP_UNAVAILABLE", True),
        (lambda: TimeoutError(), "ASGP_UNAVAILABLE", True),
        (
            lambda: httpx.HTTPStatusError(
                "busy",
                request=httpx.Request("POST", "http://a"),
                response=httpx.Response(429),
            ),
            "ASGP_RATE_LIMITED",
            True,
        ),
        (
            lambda: httpx.HTTPStatusError(
                "bad", request=httpx.Request("POST", "http://a"), response=httpx.Response(400)
            ),
            "ASGP_REQUEST_REJECTED",
            False,
        ),
        (lambda: RuntimeError("bug"), "ASGP_VERIFICATION_ERROR", False),
    ],
)
def test_any_verifier_failure_is_classified_and_fails_closed(error, reason, outage) -> None:
    guard = ToolGuard(Raising(error), session_id=SESSION)
    decision = guard.check("read_email", {})
    assert decision.outcome is DecisionOutcome.BLOCK
    assert decision.reason_codes == (reason,) and decision.unavailable is outage
    assert (guard.blocks, guard.unavailable) == ((0, 1) if outage else (1, 0))
