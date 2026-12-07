"""Tell an approver that an approval is waiting (ASGP-87).

When ``ASGP_APPROVAL_WEBHOOK_URL`` is set, every new approval is POSTed there as a small JSON
event, signed with HMAC-SHA256 over ``<timestamp>.<body>`` using
``ASGP_APPROVAL_WEBHOOK_SECRET``. Delivery runs on a background thread from a bounded queue:

- it never changes or delays a decision, and its failures are only logged and counted;
- the event carries no tool arguments, intent text or tool results, only identifiers, the tool
  name, the reason codes and the expiry. The approver opens the dashboard to decide;
- there is no retry: a failed delivery is counted in ``/metrics`` and the approval still waits
  in the dashboard until it expires.
"""

import hashlib
import hmac
import json
import logging
import queue
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any
from urllib.parse import urlsplit

import httpx

logger = logging.getLogger(__name__)

SIGNATURE_HEADER = "X-ASGP-Signature"
TIMESTAMP_HEADER = "X-ASGP-Timestamp"
EVENT_HEADER = "X-ASGP-Event"
APPROVAL_PENDING = "approval.pending"
QUEUE_SIZE = 256
RESULTS = ("sent", "failed", "dropped")


def sign(secret: str, timestamp: str, body: bytes) -> str:
    """The ``X-ASGP-Signature`` value a receiver recomputes to check an event."""
    mac = hmac.new(secret.encode("utf-8"), timestamp.encode("ascii") + b"." + body, hashlib.sha256)
    return "sha256=" + mac.hexdigest()


@dataclass(frozen=True)
class ApprovalEvent:
    approval_id: str
    session_id: str
    owner: str | None
    tool_name: str
    reason_codes: tuple[str, ...]
    expires_at: datetime

    def body(self) -> bytes:
        return json.dumps(
            {
                "event": APPROVAL_PENDING,
                "approval_id": self.approval_id,
                "session_id": self.session_id,
                "owner": self.owner,
                "tool_name": self.tool_name,
                "reason_codes": list(self.reason_codes),
                "expires_at": self.expires_at.isoformat(),
            },
            sort_keys=True,
            separators=(",", ":"),
        ).encode("utf-8")


def webhook_url_problem(url: str) -> str | None:
    """Why ``url`` cannot be used as the webhook, or None."""
    parts = urlsplit(url)
    if parts.scheme not in {"http", "https"} or not parts.hostname:
        return "ASGP_APPROVAL_WEBHOOK_URL must be an http(s) URL with a host."
    if parts.username or parts.password:
        return "ASGP_APPROVAL_WEBHOOK_URL must not carry credentials; use the shared secret."
    return None


@dataclass
class ApprovalNotifier:
    url: str
    secret: str = field(repr=False)
    timeout_seconds: float = 3.0
    transport: httpx.BaseTransport | None = None
    clock: Callable[[], float] = time.time
    counter_store: Any | None = field(default=None, repr=False)
    _queue: "queue.Queue[ApprovalEvent | None]" = field(
        default_factory=lambda: queue.Queue(maxsize=QUEUE_SIZE)
    )
    _counts: dict[str, int] = field(default_factory=lambda: dict.fromkeys(RESULTS, 0))
    _lock: threading.Lock = field(default_factory=threading.Lock)
    _thread: threading.Thread | None = None

    def __post_init__(self) -> None:
        problem = webhook_url_problem(self.url)
        if problem:
            raise ValueError(problem)
        if not self.secret:
            raise ValueError("ASGP_APPROVAL_WEBHOOK_SECRET is required with a webhook URL.")
        self._client = httpx.Client(
            timeout=self.timeout_seconds, transport=self.transport, follow_redirects=False
        )
        self._thread = threading.Thread(target=self._run, name="asgp-approval-webhook", daemon=True)
        self._thread.start()

    def notify(self, event: ApprovalEvent) -> None:
        """Queue ``event``; never blocks and never raises."""
        try:
            self._queue.put_nowait(event)
        except queue.Full:
            self._count("dropped")
            logger.warning("Approval webhook queue is full; event for one approval dropped.")

    def counts(self) -> dict[str, int]:
        with self._lock:
            local = dict(self._counts)
        if self.counter_store is None:
            return local
        try:
            values = self.counter_store.metric_counter_values("approval_webhook_deliveries:")
        except Exception:
            logger.exception("Could not read shared approval webhook metrics")
            return local
        return {
            result: values.get(f"approval_webhook_deliveries:{result}", 0) for result in RESULTS
        }

    def close(self, timeout: float = 5.0) -> None:
        """Deliver what is queued (up to ``timeout``) and stop the worker."""
        try:
            self._queue.put(None, timeout=timeout)
        except queue.Full:
            pass
        if self._thread is not None:
            self._thread.join(timeout)
        self._client.close()

    def _count(self, result: str) -> None:
        with self._lock:
            self._counts[result] += 1
        if self.counter_store is not None:
            try:
                self.counter_store.increment_metric_counter(f"approval_webhook_deliveries:{result}")
            except Exception:
                logger.exception("Could not persist approval webhook metric")

    def _run(self) -> None:
        while True:
            event = self._queue.get()
            if event is None:
                return
            self._deliver(event)

    def _deliver(self, event: ApprovalEvent) -> None:
        body = event.body()
        timestamp = str(int(self.clock()))
        headers = {
            "Content-Type": "application/json",
            EVENT_HEADER: APPROVAL_PENDING,
            TIMESTAMP_HEADER: timestamp,
            SIGNATURE_HEADER: sign(self.secret, timestamp, body),
        }
        try:
            response = self._client.post(self.url, content=body, headers=headers)
        except Exception as error:  # a webhook failure never reaches the decision path
            self._count("failed")
            logger.warning("Approval webhook delivery failed (%s).", type(error).__name__)
            return
        if 200 <= response.status_code < 300:
            self._count("sent")
            return
        self._count("failed")
        logger.warning("Approval webhook answered HTTP %s.", response.status_code)


def notifier_metric_lines(notifier: Any) -> list[str]:
    counts = notifier.counts() if notifier is not None else dict.fromkeys(RESULTS, 0)
    lines = [
        "# HELP asgp_approval_webhook_deliveries_total Approval webhook events by result "
        "(ASGP-87).",
        "# TYPE asgp_approval_webhook_deliveries_total counter",
    ]
    lines.extend(
        f'asgp_approval_webhook_deliveries_total{{result="{result}"}} {counts.get(result, 0)}'
        for result in RESULTS
    )
    return lines
