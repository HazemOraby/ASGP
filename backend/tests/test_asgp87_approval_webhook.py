"""ASGP-87: a signed webhook tells the approver that an approval is waiting."""

import json
import threading
import time
from pathlib import Path

import httpx
import pytest
from app.core.config import Settings
from app.core.production import insecure_settings
from app.main import create_app
from app.services.notify import (
    SIGNATURE_HEADER,
    TIMESTAMP_HEADER,
    ApprovalNotifier,
    notifier_metric_lines,
    sign,
)
from fastapi.testclient import TestClient

ADMIN = "admin-key-0123456789abcdef"
USER = "user-key-0123456789abcdef"
AGENT = "agent-key-0123456789abcdef"
KEYS = f"admin:ops:{ADMIN},user:alice:{USER},agent:demo-agent:{AGENT}"
SECRET = "webhook-secret-0123456789abcdef-0123"
URL = "https://hooks.example.test/asgp"


class Receiver:
    """A webhook endpoint that records what it gets and answers with ``status``."""

    def __init__(self, status: int = 204, *, fail: bool = False, delay: float = 0.0) -> None:
        self.status = status
        self.fail = fail
        self.delay = delay
        self.requests: list[httpx.Request] = []
        self.received = threading.Event()

    def __call__(self, request: httpx.Request) -> httpx.Response:
        if self.delay:
            time.sleep(self.delay)
        self.requests.append(request)
        self.received.set()
        if self.fail:
            raise httpx.ConnectError("refused")
        return httpx.Response(self.status)


def _notifier(receiver: Receiver) -> ApprovalNotifier:
    return ApprovalNotifier(URL, SECRET, transport=httpx.MockTransport(receiver))


def _app(tmp_path: Path, notifier: ApprovalNotifier) -> TestClient:
    app = create_app(
        database_url=f"sqlite+pysqlite:///{(tmp_path / 'asgp87.db').as_posix()}",
        initialize_schema=True,
        auth_mode="required",
        api_keys=KEYS,
        rate_limit_enabled=False,
        notifier=notifier,
    )
    return TestClient(app)


def _setup(client: TestClient, tmp_path: Path) -> str:
    for tool in (
        {"name": "read_file", "sensitivity": "low", "category": "read"},
        {"name": "create_archive", "sensitivity": "medium", "category": "write"},
    ):
        client.post(
            "/api/v1/tools/register", headers={"X-ASGP-Key": ADMIN}, json=tool
        ).raise_for_status()
    session = client.post(
        "/api/v1/sessions",
        headers={"X-ASGP-Key": USER},
        json={
            "intent": "Read the notes and create a review archive",
            "allowed_tools": ["read_file", "create_archive"],
            "allowed_paths": [str(tmp_path)],
        },
    )
    session.raise_for_status()
    return str(session.json()["session_id"])


def _verify(client: TestClient, session_id: str, tool: str, path: Path) -> dict:
    response = client.post(
        "/api/v1/actions/verify",
        headers={"X-ASGP-Key": AGENT},
        json={"session_id": session_id, "tool_name": tool, "parameters": {"path": str(path)}},
    )
    response.raise_for_status()
    body: dict = response.json()
    return body


def test_an_escalation_sends_one_signed_event_without_arguments(tmp_path: Path) -> None:
    receiver = Receiver()
    notifier = _notifier(receiver)
    secret_path = tmp_path / "salaries-2026.zip"
    with _app(tmp_path, notifier) as client:
        session_id = _setup(client, tmp_path)
        allowed = _verify(client, session_id, "read_file", tmp_path / "notes.txt")
        escalated = _verify(client, session_id, "create_archive", secret_path)
        assert receiver.received.wait(5)
        metrics = client.get("/metrics", headers={"X-ASGP-Key": ADMIN}).text

    assert allowed["outcome"] == "ALLOW"
    assert escalated["outcome"] == "ESCALATE"
    assert len(receiver.requests) == 1  # only the escalation, not the allow
    request = receiver.requests[0]
    body = request.content
    timestamp = request.headers[TIMESTAMP_HEADER]
    assert request.headers[SIGNATURE_HEADER] == sign(SECRET, timestamp, body)
    assert request.headers["X-ASGP-Event"] == "approval.pending"
    event = json.loads(body)
    assert event["approval_id"] == escalated["approval_id"]
    assert event["session_id"] == session_id
    assert event["owner"] == "alice"
    assert event["tool_name"] == "create_archive"
    assert event["reason_codes"] == escalated["reason_codes"]
    # Tool arguments and the intent never leave in the event.
    assert "salaries" not in body.decode() and "notes" not in body.decode()
    assert 'asgp_approval_webhook_deliveries_total{result="sent"} 1' in metrics


def test_a_failing_or_slow_webhook_never_changes_or_delays_the_decision(tmp_path: Path) -> None:
    receiver = Receiver(fail=True, delay=1.0)
    notifier = _notifier(receiver)
    with _app(tmp_path, notifier) as client:
        session_id = _setup(client, tmp_path)
        started = time.monotonic()
        decision = _verify(client, session_id, "create_archive", tmp_path / "a.txt")
        elapsed = time.monotonic() - started
        assert receiver.received.wait(5)
        deadline = time.monotonic() + 5
        while notifier.counts()["failed"] < 1 and time.monotonic() < deadline:
            time.sleep(0.05)
        pending = client.get("/api/v1/approvals", headers={"X-ASGP-Key": USER}).json()

    assert decision["outcome"] == "ESCALATE"
    assert elapsed < 1.0  # the 1 s webhook delay is not on the decision path
    assert notifier.counts()["failed"] == 1
    assert any(item["approval_id"] == decision["approval_id"] for item in pending)


def test_a_non_2xx_answer_counts_as_failed() -> None:
    receiver = Receiver(status=500)
    notifier = _notifier(receiver)
    from datetime import UTC, datetime

    from app.services.notify import ApprovalEvent

    notifier.notify(
        ApprovalEvent("a", "s", "alice", "delete_file", ("HIGH_IMPACT",), datetime.now(UTC))
    )
    notifier.close()
    assert notifier.counts() == {"sent": 0, "failed": 1, "dropped": 0}
    assert 'asgp_approval_webhook_deliveries_total{result="failed"} 1' in notifier_metric_lines(
        notifier
    )


def test_no_webhook_means_zero_counters() -> None:
    assert 'asgp_approval_webhook_deliveries_total{result="sent"} 0' in notifier_metric_lines(None)


@pytest.mark.parametrize(
    ("url", "secret"),
    [
        ("ftp://hooks.example.test", SECRET),
        ("https://user:pw@hooks.example.test", SECRET),
        (URL, ""),
    ],
)
def test_settings_refuse_an_unusable_webhook(url: str, secret: str) -> None:
    with pytest.raises(ValueError):
        Settings(approval_webhook_url=url, approval_webhook_secret=secret)
    with pytest.raises(ValueError):
        ApprovalNotifier(url, secret)


def test_settings_read_the_webhook_from_the_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("ASGP_APPROVAL_WEBHOOK_URL", URL)
    monkeypatch.setenv("ASGP_APPROVAL_WEBHOOK_SECRET", SECRET)
    monkeypatch.setenv("ASGP_APPROVAL_WEBHOOK_TIMEOUT_SECONDS", "2")
    settings = Settings.from_environment()
    assert settings.approval_webhook_url == URL
    assert settings.approval_webhook_timeout_seconds == 2


def test_production_refuses_plain_http_and_a_short_secret() -> None:
    def problems(url: str, secret: str) -> list[str]:
        return insecure_settings(
            api_keys=None,
            intent_signing_key="set",
            database_url="postgresql+psycopg://asgp:a-long-random-password@db:5432/asgp",
            allowed_origins=("https://asgp.example.org",),
            approval_webhook_url=url,
            approval_webhook_secret=secret,
        )

    assert problems("", "") == []
    assert problems(URL, SECRET) == []
    found = problems("http://hooks.example.test/asgp", "short")
    assert any("must be https" in problem for problem in found)
    assert any("shorter than 32" in problem for problem in found)


def test_a_full_queue_drops_instead_of_blocking_and_the_secret_is_not_in_repr() -> None:
    from datetime import UTC, datetime

    from app.services import notify

    release = threading.Event()

    def stuck(_request: httpx.Request) -> httpx.Response:
        release.wait(5)
        return httpx.Response(204)

    notifier = ApprovalNotifier(URL, SECRET, transport=httpx.MockTransport(stuck))
    assert SECRET not in repr(notifier)
    event = notify.ApprovalEvent("a", "s", None, "t", (), datetime.now(UTC))
    started = time.monotonic()
    for _ in range(notify.QUEUE_SIZE + 5):
        notifier.notify(event)
    assert time.monotonic() - started < 1.0
    assert notifier.counts()["dropped"] >= 4
    release.set()
    notifier.close()
