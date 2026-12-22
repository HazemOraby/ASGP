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

``AsyncASGPClient`` (ASGP-48) has the same methods, retries and errors on ``httpx.AsyncClient``.
Async adapters and the MCP gateway use it so a tool call holds no thread, and cancelling the
agent's task stops an approval wait before it can consume the approval.

``check_backend()`` reads ``/health`` and refuses a server that is not an ASGP backend or whose
version is outside ``SUPPORTED_BACKEND_VERSIONS``; the MCP gateway calls it before it starts.
"""

import asyncio
import logging
import math
import random
import re
import time
from collections.abc import Awaitable, Callable
from contextvars import ContextVar, Token
from dataclasses import dataclass
from datetime import UTC, datetime
from email.utils import parsedate_to_datetime
from typing import Any, Protocol
from uuid import UUID, uuid4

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
    IntentDraftRequest,
    IntentDraftResult,
    IntentPublicKeyResult,
    VerificationResult,
)
from asgp_sdk.exceptions import (
    ActionBlocked,
    ApprovalTimeout,
    BackendIncompatible,
    RateLimited,
    RequestRejected,
    VerificationUnavailable,
)
from asgp_sdk.signing import ActionSigner
from asgp_sdk.tokens import IntentTokenSource, resolve_intent_token

Body = dict[str, Any] | Callable[[], dict[str, Any]] | None

SUPPORTED_BACKEND_VERSIONS = ((0, 1, 0), (1, 0, 0))
"""Backend versions this SDK works with: at least the first, below the second."""


# Longer than the backend's slowest stage: the local LLM judge (``ASGP_JUDGE_TIMEOUT_SECONDS``,
# 10 s by default) runs after the other stages, and intent drafting can call the same model. A
# shorter client timeout fails closed with ASGP_UNAVAILABLE while the backend still records a
# decision nobody waits for (ASGP-99). Raise it if you raise the judge timeout.
DEFAULT_TIMEOUT_SECONDS = 20.0


@dataclass(frozen=True)
class BackendInfo:
    """What ``check_backend()`` found."""

    version: str
    base_url: str


def _version_tuple(version: str) -> tuple[int, int, int] | None:
    match = re.fullmatch(r"(\d+)\.(\d+)\.(\d+)(?:[-+.].*)?", version)
    if match is None:
        return None
    major, minor, patch = (int(part) for part in match.groups())
    return major, minor, patch


logger = logging.getLogger(__name__)
REQUEST_ID_HEADER = "X-Request-ID"
_request_id_var: ContextVar[str | None] = ContextVar("asgp_sdk_request_id", default=None)


def get_request_id() -> str | None:
    return _request_id_var.get()


def set_request_id(request_id: str | None) -> Token[str | None]:
    return _request_id_var.set(request_id)


def reset_request_id(token: Token[str | None]) -> None:
    _request_id_var.reset(token)


class Verifier(Protocol):
    def verify(self, request: ActionRequest) -> VerificationResult: ...


class ContentGuard(Protocol):
    def ingest_content(self, request: ContentIngressRequest) -> ContentIngressResult: ...


class AsyncVerifier(Protocol):
    """A verifier for async code (``AsyncASGPClient``): use ``ToolGuard.acheck``."""

    async def verify(self, request: ActionRequest) -> VerificationResult: ...


class AsyncContentGuard(Protocol):
    """A content guard for async code: use ``ToolGuard.ascan_result``."""

    async def ingest_content(self, request: ContentIngressRequest) -> ContentIngressResult: ...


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


_TERMINAL_APPROVAL = {ApprovalState.REJECTED, ApprovalState.EXPIRED, ApprovalState.CONSUMED}


class _Retry:
    """Wait this long, then send the request again."""

    def __init__(self, delay: float) -> None:
        self.delay = delay


class _ClientPolicy:
    """What both clients share: configuration, retry decisions, payloads, approval rules.

    The sync and async clients differ only in how they send a request and how they sleep, so
    every fail-closed rule lives here once.
    """

    def __init__(
        self,
        base_url: str,
        timeout_seconds: float = DEFAULT_TIMEOUT_SECONDS,
        *,
        signer: ActionSigner | None = None,
        intent_anchor_hash: str | None = None,
        api_key: str | None = None,
        intent_token: IntentTokenSource = None,
        max_retries: int = 2,
        backoff_seconds: float = 0.25,
        max_backoff_seconds: float = 2.0,
        max_retry_after_seconds: float = 10.0,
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

    @property
    def headers(self) -> dict[str, str]:
        return {"X-ASGP-Key": self.api_key} if self.api_key else {}

    def _request_headers(self, request_id: str | None = None) -> tuple[dict[str, str], str]:
        req_id = request_id or _request_id_var.get() or str(uuid4())
        return {**self.headers, REQUEST_ID_HEADER: req_id}, req_id

    def _backoff(self, attempt: int) -> float:
        ceiling = min(self.max_backoff_seconds, self.backoff_seconds * 2**attempt)
        return ceiling * random.uniform(0.5, 1.0)  # jitter spreads out clients retrying together

    def _after_transport_error(self, error: Exception, attempt: int, what: str) -> _Retry:
        """A request that never got an answer: retry, or raise (fail closed)."""
        if isinstance(error, httpx.ReadTimeout):
            # The server may still be working on it; sending it again adds load. Not retried.
            raise VerificationUnavailable(f"{what} timed out") from error
        if attempt >= self.max_retries:
            raise VerificationUnavailable(f"{what}: ASGP unreachable") from error
        return _Retry(self._backoff(attempt))

    def _after_response(
        self, response: httpx.Response, attempt: int, what: str
    ) -> httpx.Response | _Retry:
        """An answer: return it, retry, or raise (fail closed)."""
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
        return _Retry(wait if wait is not None else self._backoff(attempt))

    def _verify_payload(self, request: ActionRequest) -> Callable[[], dict[str, Any]]:
        """The verify body, rebuilt for each attempt so a retry is signed again (new nonce)."""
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

        return payload

    @staticmethod
    def _draft_path(draft_id: UUID | str) -> str:
        validated = draft_id if isinstance(draft_id, UUID) else UUID(str(draft_id))
        return f"/api/v1/intents/drafts/{validated}"

    @staticmethod
    def _draft_payload(request: IntentDraftRequest) -> dict[str, Any]:
        return request.model_dump(mode="json", exclude_none=True)

    @staticmethod
    def _approval_ready(approval: ApprovalResult, action_id: UUID) -> bool:
        """True: approved, consume it now. False: still pending. Raises if it can never run."""
        if approval.action_id != action_id:
            raise VerificationUnavailable("Approval action binding mismatch")
        if approval.status is ApprovalState.APPROVED:
            return True
        if approval.status in _TERMINAL_APPROVAL:
            raise ActionBlocked((f"APPROVAL_{approval.status.value.upper()}",))
        return False


class ASGPClient(_ClientPolicy):
    def __init__(
        self,
        base_url: str,
        timeout_seconds: float = DEFAULT_TIMEOUT_SECONDS,
        *,
        http_client: httpx.Client | None = None,
        sleep: Callable[[float], None] = time.sleep,
        **options: Any,
    ) -> None:
        super().__init__(base_url, timeout_seconds, **options)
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

    # --- transport with retries -------------------------------------------------------

    def _send(
        self,
        method: str,
        path: str,
        what: str,
        *,
        body: Body = None,
        request_id: str | None = None,
    ) -> httpx.Response:
        """Send one request, retrying transient failures. Raises on anything but ``2xx``/``3xx``.

        ``body`` may be a callable so each attempt gets a fresh payload (a new signature/nonce).
        """
        headers, req_id = self._request_headers(request_id)
        attempt = 0
        while True:
            payload = body() if callable(body) else body
            try:
                response = self._http.request(
                    method,
                    f"{self.base_url}{path}",
                    json=payload,
                    headers=headers,
                    timeout=self.timeout_seconds,
                )
            except httpx.TransportError as error:
                try:
                    step: httpx.Response | _Retry = self._after_transport_error(
                        error, attempt, what
                    )
                except Exception:
                    logger.info(
                        "%s failed: request_id=%s path=%s error=%s",
                        what,
                        req_id,
                        path,
                        type(error).__name__,
                    )
                    raise
            else:
                try:
                    step = self._after_response(response, attempt, what)
                except Exception as error:
                    logger.info(
                        "%s rejected: request_id=%s path=%s error=%s",
                        what,
                        response.headers.get(REQUEST_ID_HEADER, req_id),
                        path,
                        type(error).__name__,
                    )
                    raise
            if not isinstance(step, _Retry):  # any response object, whatever httpx build
                logger.debug(
                    "%s completed: request_id=%s path=%s status=%s",
                    what,
                    step.headers.get(REQUEST_ID_HEADER, req_id),
                    path,
                    step.status_code,
                )
                return step
            self._sleep(step.delay)
            attempt += 1

    # --- API --------------------------------------------------------------------------

    def verify(
        self, request: ActionRequest, *, request_id: str | None = None
    ) -> VerificationResult:
        payload = self._verify_payload(request)
        try:
            response = self._send(
                "POST",
                "/api/v1/actions/verify",
                "ASGP verification",
                body=payload,
                request_id=request_id,
            )
            return VerificationResult.model_validate(response.json())
        except (httpx.HTTPError, ValidationError, ValueError) as error:
            raise VerificationUnavailable("ASGP verification failed closed") from error

    def ingest_content(
        self, request: ContentIngressRequest, *, request_id: str | None = None
    ) -> ContentIngressResult:
        try:
            response = self._send(
                "POST",
                "/api/v1/content/ingress",
                "ASGP content ingress",
                body=request.model_dump(mode="json"),
                request_id=request_id,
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

    def check_backend(self) -> BackendInfo:
        """Check that ``base_url`` is a reachable ASGP backend of a supported version.

        Raises ``VerificationUnavailable`` (or ``RateLimited``) when it cannot be reached after
        the usual retries, ``RequestRejected`` on a ``4xx``, and ``BackendIncompatible`` when
        the answer is not ASGP's or the version is outside ``SUPPORTED_BACKEND_VERSIONS``.
        """
        response = self._send("GET", "/api/v1/health", "ASGP health check")
        try:
            body = response.json()
        except ValueError as error:
            raise BackendIncompatible(
                f"{self.base_url} did not answer like an ASGP backend"
            ) from error
        if not isinstance(body, dict) or body.get("service") != "asgp-backend":
            raise BackendIncompatible(f"{self.base_url} is not an ASGP backend")
        version = str(body.get("version", ""))
        parsed = _version_tuple(version)
        low, high = SUPPORTED_BACKEND_VERSIONS
        if parsed is None or not low <= parsed < high:
            supported = f">={'.'.join(map(str, low))}, <{'.'.join(map(str, high))}"
            raise BackendIncompatible(
                f"ASGP backend version {version or '(none)'} at {self.base_url} is not supported "
                f"(this SDK needs {supported})"
            )
        return BackendInfo(version=version, base_url=self.base_url)

    def list_tool_names(self) -> list[str]:
        """Names of the tools registered in ASGP (``GET /api/v1/tools``)."""
        response = self._send("GET", "/api/v1/tools", "ASGP tool registry")
        try:
            return [str(tool["name"]) for tool in response.json()]
        except (ValueError, TypeError, KeyError) as error:
            raise VerificationUnavailable("ASGP tool registry answer was not readable") from error

    def register_tool(self, definition: dict[str, Any]) -> None:
        """Register (or replace) one tool definition. Needs an admin key."""
        self._send("POST", "/api/v1/tools/register", "ASGP tool registration", body=definition)

    def create_intent_draft(self, request: IntentDraftRequest) -> IntentDraftResult:
        """Draft a least-privilege intent scope for human confirmation."""
        payload = self._draft_payload(request)
        try:
            response = self._send(
                "POST", "/api/v1/intents/drafts", "Intent draft creation", body=payload
            )
            return IntentDraftResult.model_validate(response.json())
        except (httpx.HTTPError, ValidationError, ValueError) as error:
            raise VerificationUnavailable("Intent draft creation failed closed") from error

    def get_intent_draft(self, draft_id: UUID | str) -> IntentDraftResult:
        """Fetch an intent draft by ID (readable by the draft owner or creating agent)."""
        path = self._draft_path(draft_id)
        try:
            response = self._send("GET", path, "Intent draft lookup")
            return IntentDraftResult.model_validate(response.json())
        except (httpx.HTTPError, ValidationError, ValueError) as error:
            raise VerificationUnavailable("Intent draft lookup failed closed") from error

    def get_intent_public_key(self) -> IntentPublicKeyResult:
        """Fetch the gateway's Ed25519 public key used to verify signed intent tokens."""
        try:
            response = self._send("GET", "/api/v1/intents/public-key", "Intent public key lookup")
            return IntentPublicKeyResult.model_validate(response.json())
        except (httpx.HTTPError, ValidationError, ValueError) as error:
            raise VerificationUnavailable("Intent public key lookup failed closed") from error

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
            if self._approval_ready(approval, action_id):
                self.consume_approval(approval_id, action_id)
                return
            self._sleep(poll_interval_seconds)
        raise ApprovalTimeout("Approval wait timed out")


class AsyncASGPClient(_ClientPolicy):
    """``ASGPClient`` on ``httpx.AsyncClient``: the same methods, retries and errors, awaited.

    Waiting (retries, approval polling) uses ``asyncio.sleep``, so cancelling the task that
    awaits a call stops it at the next await: an approval wait that is cancelled never goes on
    to consume the approval.
    """

    def __init__(
        self,
        base_url: str,
        timeout_seconds: float = DEFAULT_TIMEOUT_SECONDS,
        *,
        http_client: httpx.AsyncClient | None = None,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
        **options: Any,
    ) -> None:
        super().__init__(base_url, timeout_seconds, **options)
        self._owns_http = http_client is None
        self._http = http_client if http_client is not None else httpx.AsyncClient()
        self._sleep = sleep

    # --- lifecycle --------------------------------------------------------------------

    async def aclose(self) -> None:
        """Close the connection pool (only if this client created it)."""
        if self._owns_http:
            await self._http.aclose()

    async def __aenter__(self) -> "AsyncASGPClient":
        return self

    async def __aexit__(self, *_: object) -> None:
        await self.aclose()

    # --- transport with retries -------------------------------------------------------

    async def _send(
        self,
        method: str,
        path: str,
        what: str,
        *,
        body: Body = None,
        request_id: str | None = None,
    ) -> httpx.Response:
        headers, req_id = self._request_headers(request_id)
        attempt = 0
        while True:
            payload = body() if callable(body) else body
            try:
                response = await self._http.request(
                    method,
                    f"{self.base_url}{path}",
                    json=payload,
                    headers=headers,
                    timeout=self.timeout_seconds,
                )
            except httpx.TransportError as error:
                try:
                    step: httpx.Response | _Retry = self._after_transport_error(
                        error, attempt, what
                    )
                except Exception:
                    logger.info(
                        "%s failed: request_id=%s path=%s error=%s",
                        what,
                        req_id,
                        path,
                        type(error).__name__,
                    )
                    raise
            else:
                try:
                    step = self._after_response(response, attempt, what)
                except Exception as error:
                    logger.info(
                        "%s rejected: request_id=%s path=%s error=%s",
                        what,
                        response.headers.get(REQUEST_ID_HEADER, req_id),
                        path,
                        type(error).__name__,
                    )
                    raise
            if not isinstance(step, _Retry):  # any response object, whatever httpx build
                logger.debug(
                    "%s completed: request_id=%s path=%s status=%s",
                    what,
                    step.headers.get(REQUEST_ID_HEADER, req_id),
                    path,
                    step.status_code,
                )
                return step
            await self._sleep(step.delay)
            attempt += 1

    # --- API --------------------------------------------------------------------------

    async def verify(
        self, request: ActionRequest, *, request_id: str | None = None
    ) -> VerificationResult:
        payload = self._verify_payload(request)
        try:
            response = await self._send(
                "POST",
                "/api/v1/actions/verify",
                "ASGP verification",
                body=payload,
                request_id=request_id,
            )
            return VerificationResult.model_validate(response.json())
        except (httpx.HTTPError, ValidationError, ValueError) as error:
            raise VerificationUnavailable("ASGP verification failed closed") from error

    async def ingest_content(
        self, request: ContentIngressRequest, *, request_id: str | None = None
    ) -> ContentIngressResult:
        try:
            response = await self._send(
                "POST",
                "/api/v1/content/ingress",
                "ASGP content ingress",
                body=request.model_dump(mode="json"),
                request_id=request_id,
            )
            return ContentIngressResult.model_validate(response.json())
        except (httpx.HTTPError, ValidationError, ValueError) as error:
            raise VerificationUnavailable("ASGP content ingress failed closed") from error

    async def create_intent_draft(self, request: IntentDraftRequest) -> IntentDraftResult:
        """Draft a least-privilege intent scope for human confirmation."""
        payload = self._draft_payload(request)
        try:
            response = await self._send(
                "POST", "/api/v1/intents/drafts", "Intent draft creation", body=payload
            )
            return IntentDraftResult.model_validate(response.json())
        except (httpx.HTTPError, ValidationError, ValueError) as error:
            raise VerificationUnavailable("Intent draft creation failed closed") from error

    async def get_intent_draft(self, draft_id: UUID | str) -> IntentDraftResult:
        """Fetch an intent draft by ID (readable by the draft owner or creating agent)."""
        path = self._draft_path(draft_id)
        try:
            response = await self._send("GET", path, "Intent draft lookup")
            return IntentDraftResult.model_validate(response.json())
        except (httpx.HTTPError, ValidationError, ValueError) as error:
            raise VerificationUnavailable("Intent draft lookup failed closed") from error

    async def get_intent_public_key(self) -> IntentPublicKeyResult:
        """Fetch the gateway's Ed25519 public key used to verify signed intent tokens."""
        try:
            response = await self._send(
                "GET", "/api/v1/intents/public-key", "Intent public key lookup"
            )
            return IntentPublicKeyResult.model_validate(response.json())
        except (httpx.HTTPError, ValidationError, ValueError) as error:
            raise VerificationUnavailable("Intent public key lookup failed closed") from error

    async def get_approval(self, approval_id: UUID) -> ApprovalResult:
        try:
            response = await self._send(
                "GET", f"/api/v1/approvals/{approval_id}", "Approval lookup"
            )
            return ApprovalResult.model_validate(response.json())
        except (httpx.HTTPError, ValidationError, ValueError) as error:
            raise VerificationUnavailable("Approval lookup failed closed") from error

    async def consume_approval(self, approval_id: UUID, action_id: UUID) -> None:
        try:
            await self._send(
                "POST",
                f"/api/v1/approvals/{approval_id}/consume",
                "Approval consumption",
                body={"action_id": str(action_id)},
            )
        except httpx.HTTPError as error:
            raise VerificationUnavailable("Approval consumption failed closed") from error

    async def wait_for_approval(
        self,
        approval_id: UUID,
        action_id: UUID,
        *,
        max_wait_seconds: float = 300,
        poll_interval_seconds: float = 1,
        max_unavailable_polls: int = 5,
    ) -> None:
        """``ASGPClient.wait_for_approval``, awaited; cancellable at every poll and sleep."""
        deadline = time.monotonic() + max_wait_seconds
        failed_lookups = 0
        while time.monotonic() < deadline:
            try:
                approval = await self.get_approval(approval_id)
            except RequestRejected:
                raise
            except VerificationUnavailable:
                failed_lookups += 1
                if failed_lookups >= max_unavailable_polls:
                    raise
                await self._sleep(poll_interval_seconds)
                continue
            failed_lookups = 0
            if self._approval_ready(approval, action_id):
                await self.consume_approval(approval_id, action_id)
                return
            await self._sleep(poll_interval_seconds)
        raise ApprovalTimeout("Approval wait timed out")
