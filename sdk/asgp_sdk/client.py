"""HTTP client for the ASGP gateway.

Every request fails closed: when ASGP cannot give a trustworthy answer the client raises, and the
caller (``ToolGuard``) turns that into a BLOCK. Before giving up, the client retries the failures
that are usually brief:

- connection problems (refused, reset, a pooled connection the server already closed);
- ``5xx`` answers;
- ``429`` answers, waiting for ``Retry-After`` when the server sends it.

Retries are bounded (``max_retries``) and a ``Retry-After`` longer than ``max_retry_after_seconds``
is not waited for. Other ``4xx`` answers are never retried. A read timeout is not retried either:
the server may still be working on the request, and sending it again would add load to a backend
that is already slow. Signed requests are signed again for each attempt, so a retry never reuses
a nonce.

One ``httpx.Client`` is reused for all requests, so connections are kept alive. Close it with
``close()`` or use the client as a context manager.
"""

import math
import random
import time
from collections.abc import Callable
from datetime import UTC, datetime
from email.utils import parsedate_to_datetime
from typing import Any, Protocol
from uuid import UUID

import httpx
from pydantic import ValidationError

from asgp_sdk.contracts import (
    ActionRequest,
    ApprovalResult,
    ApprovalState,
    ContentIngressRequest,
    ContentIngressResult,
    ContentScanRequest,
    ContentScanResult,
    VerificationResult,
)
from asgp_sdk.exceptions import (
    ActionBlocked,
    ApprovalTimeout,
    RateLimited,
    RequestRejected,
    VerificationUnavailable,
)
from asgp_sdk.signing import ActionSigner
from asgp_sdk.tokens import IntentTokenSource, resolve_intent_token

Body = dict[str, Any] | Callable[[], dict[str, Any]] | None


class Verifier(Protocol):
    def verify(self, request: ActionRequest) -> VerificationResult: ...


class ContentGuard(Protocol):
    def ingest_content(self, request: ContentIngressRequest) -> ContentIngressResult: ...


def retry_after_seconds(response: httpx.Response) -> float | None:
    """Seconds to wait from a ``Retry-After`` header (delta-seconds or HTTP date), if usable."""
    value = response.headers.get("Retry-After")
    if value is None:
        return None
    try:
        seconds = float(value)
    except ValueError:
        try:
            when = parsedate_to_datetime(value)
        except (TypeError, ValueError, IndexError):
            return None
        if when.tzinfo is None:
            when = when.replace(tzinfo=UTC)
        seconds = (when - datetime.now(UTC)).total_seconds()
    if not math.isfinite(seconds):
        return None
    return max(0.0, seconds)


class ASGPClient:
    def __init__(
        self,
        base_url: str,
        timeout_seconds: float = 5.0,
        *,
        signer: ActionSigner | None = None,
        intent_anchor_hash: str | None = None,
        api_key: str | None = None,
        intent_token: IntentTokenSource = None,
        max_retries: int = 2,
        backoff_seconds: float = 0.25,
        max_backoff_seconds: float = 2.0,
        max_retry_after_seconds: float = 10.0,
        http_client: httpx.Client | None = None,
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        if max_retries < 0:
            raise ValueError("max_retries must be zero or more")
        self.base_url = base_url.rstrip("/")
        self.timeout_seconds = timeout_seconds
        self.signer = signer
        self.intent_anchor_hash = intent_anchor_hash
        self.api_key = api_key
        self.intent_token = intent_token
        """A fixed token, or a provider called before every ``verify`` (``IntentTokenFile``)."""
        self.max_retries = max_retries
        self.backoff_seconds = backoff_seconds
        self.max_backoff_seconds = max_backoff_seconds
        self.max_retry_after_seconds = max_retry_after_seconds
        self._owns_http = http_client is None
        self._http = http_client if http_client is not None else httpx.Client()
        self._sleep = sleep

    # --- lifecycle --------------------------------------------------------------------

    def close(self) -> None:
        """Close the connection pool (only if this client created it)."""
        if self._owns_http:
            self._http.close()

    def __enter__(self) -> "ASGPClient":
        return self

    def __exit__(self, *_: object) -> None:
        self.close()

    @property
    def headers(self) -> dict[str, str]:
        return {"X-ASGP-Key": self.api_key} if self.api_key else {}

    # --- transport with retries -------------------------------------------------------

    def _backoff(self, attempt: int) -> float:
        ceiling = min(self.max_backoff_seconds, self.backoff_seconds * 2**attempt)
        return ceiling * random.uniform(0.5, 1.0)  # jitter spreads out clients retrying together

    def _send(self, method: str, path: str, what: str, *, body: Body = None) -> httpx.Response:
        """Send one request, retrying transient failures. Raises on anything but ``2xx``/``3xx``.

        ``body`` may be a callable so each attempt gets a fresh payload (a new signature/nonce).
        """
        attempt = 0
        while True:
            payload = body() if callable(body) else body
            try:
                response = self._http.request(
                    method,
                    f"{self.base_url}{path}",
                    json=payload,
                    headers=self.headers,
                    timeout=self.timeout_seconds,
                )
            except httpx.ReadTimeout as error:
                raise VerificationUnavailable(f"{what} timed out") from error
            except httpx.TransportError as error:
                if attempt >= self.max_retries:
                    raise VerificationUnavailable(f"{what}: ASGP unreachable") from error
                delay = self._backoff(attempt)
            else:
                status = response.status_code
                if status < 400:
                    return response
                if status != 429 and status < 500:
                    raise RequestRejected(f"{what} rejected with HTTP {status}", status)
                wait = retry_after_seconds(response)
                too_long = wait is not None and wait > self.max_retry_after_seconds
                if attempt >= self.max_retries or too_long:
                    if status == 429:
                        raise RateLimited(f"{what} rate limited by ASGP", wait)
                    raise VerificationUnavailable(f"{what}: ASGP answered HTTP {status}")
                delay = wait if wait is not None else self._backoff(attempt)
            self._sleep(delay)
            attempt += 1

    # --- API --------------------------------------------------------------------------

    def verify(self, request: ActionRequest) -> VerificationResult:
        if request.intent_token is None:
            token = resolve_intent_token(self.intent_token)  # IntentTokenUnavailable propagates
            if token is not None:
                request = request.model_copy(update={"intent_token": token})
        if self.signer is not None and self.intent_anchor_hash is None:
            raise VerificationUnavailable("Signed client requires an intent anchor hash")

        def payload() -> dict[str, Any]:
            outgoing = request
            if self.signer is not None and self.intent_anchor_hash is not None:
                outgoing = self.signer.sign(request, self.intent_anchor_hash)
            return outgoing.model_dump(mode="json", exclude_none=True)

        try:
            response = self._send(
                "POST", "/api/v1/actions/verify", "ASGP verification", body=payload
            )
            return VerificationResult.model_validate(response.json())
        except (httpx.HTTPError, ValidationError, ValueError) as error:
            raise VerificationUnavailable("ASGP verification failed closed") from error

    def ingest_content(self, request: ContentIngressRequest) -> ContentIngressResult:
        try:
            response = self._send(
                "POST",
                "/api/v1/content/ingress",
                "ASGP content ingress",
                body=request.model_dump(mode="json"),
            )
            return ContentIngressResult.model_validate(response.json())
        except (httpx.HTTPError, ValidationError, ValueError) as error:
            raise VerificationUnavailable("ASGP content ingress failed closed") from error

    def scan_content(self, text: str, *, source: str = "unknown") -> ContentScanResult:
        """Scan content with the stateless endpoint (usable with an admin key)."""
        try:
            response = self._send(
                "POST",
                "/api/v1/content/scan",
                "ASGP content scan",
                body=ContentScanRequest(content=text[:100_000], source=source[:120]).model_dump(
                    mode="json"
                ),
            )
            return ContentScanResult.model_validate(response.json())
        except (httpx.HTTPError, ValidationError, ValueError) as error:
            raise VerificationUnavailable("ASGP content scan failed closed") from error

    def get_approval(self, approval_id: UUID) -> ApprovalResult:
        try:
            response = self._send("GET", f"/api/v1/approvals/{approval_id}", "Approval lookup")
            return ApprovalResult.model_validate(response.json())
        except (httpx.HTTPError, ValidationError, ValueError) as error:
            raise VerificationUnavailable("Approval lookup failed closed") from error

    def consume_approval(self, approval_id: UUID, action_id: UUID) -> None:
        try:
            self._send(
                "POST",
                f"/api/v1/approvals/{approval_id}/consume",
                "Approval consumption",
                body={"action_id": str(action_id)},
            )
        except httpx.HTTPError as error:
            raise VerificationUnavailable("Approval consumption failed closed") from error

    def wait_for_approval(
        self,
        approval_id: UUID,
        action_id: UUID,
        *,
        max_wait_seconds: float = 300,
        poll_interval_seconds: float = 1,
        max_unavailable_polls: int = 5,
    ) -> None:
        """Wait for a human to resolve the approval; consume it if approved.

        A lookup that fails because ASGP is unreachable (after this client's own retries) does
        not end the wait: up to ``max_unavailable_polls`` such lookups in a row are tolerated
        while ``max_wait_seconds`` lasts, then the last error is raised (fail closed). A refused
        lookup (``4xx``) and a failed consumption end the wait at once.
        """
        deadline = time.monotonic() + max_wait_seconds
        failed_lookups = 0
        while time.monotonic() < deadline:
            try:
                approval = self.get_approval(approval_id)
            except RequestRejected:
                raise
            except VerificationUnavailable:
                failed_lookups += 1
                if failed_lookups >= max_unavailable_polls:
                    raise
                self._sleep(poll_interval_seconds)
                continue
            failed_lookups = 0
            if approval.action_id != action_id:
                raise VerificationUnavailable("Approval action binding mismatch")
            if approval.status is ApprovalState.APPROVED:
                self.consume_approval(approval_id, action_id)
                return
            if approval.status in {
                ApprovalState.REJECTED,
                ApprovalState.EXPIRED,
                ApprovalState.CONSUMED,
            }:
                raise ActionBlocked((f"APPROVAL_{approval.status.value.upper()}",))
            self._sleep(poll_interval_seconds)
        raise ApprovalTimeout("Approval wait timed out")
