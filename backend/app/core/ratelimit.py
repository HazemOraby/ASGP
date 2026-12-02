"""In-memory sliding-window rate limiter and ASGI middleware for API protection."""

import hashlib
import json
import math
import threading
import time
from collections import deque
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

# Idle subjects are dropped every this many limiter operations, bounding memory.
_SWEEP_INTERVAL = 1024


@dataclass(frozen=True)
class RateLimitDecision:
    allowed: bool
    limit: int
    remaining: int
    retry_after_seconds: int


class RateLimiter:
    """Thread-safe sliding-window rate limiter with an injectable clock for deterministic tests.

    State lives in process memory, so each worker process keeps its own counters: with N
    workers a subject can make up to N times the configured number of requests.
    """

    def __init__(self, *, clock: Callable[[], float] = time.monotonic) -> None:
        self._clock = clock
        self._lock = threading.Lock()
        self._buckets: dict[tuple[str, str], deque[float]] = {}
        self._operations = 0

    @property
    def tracked_subjects(self) -> int:
        with self._lock:
            return len(self._buckets)

    def _maybe_sweep(self, now: float, window_seconds: int) -> None:
        """Drop subjects with no hits inside the window. Call with the lock held."""
        self._operations += 1
        if self._operations % _SWEEP_INTERVAL:
            return
        cutoff = now - window_seconds
        stale = [
            key for key, entries in self._buckets.items() if not entries or entries[-1] <= cutoff
        ]
        for key in stale:
            del self._buckets[key]

    def _evict(self, entries: deque[float], now: float, window_seconds: int) -> None:
        cutoff = now - window_seconds
        while entries and entries[0] <= cutoff:
            entries.popleft()

    def peek(
        self, bucket: str, subject: str, *, limit: int, window_seconds: int
    ) -> RateLimitDecision:
        """Check whether a subject is already over the limit without recording a hit."""
        now = self._clock()
        key = (bucket, subject)
        with self._lock:
            entries = self._buckets.get(key)
            if not entries:
                return RateLimitDecision(True, limit, limit, 0)
            self._evict(entries, now, window_seconds)
            if not entries:
                self._buckets.pop(key, None)
                return RateLimitDecision(True, limit, limit, 0)
            used = len(entries)
            if used >= limit:
                retry_after = max(1, math.ceil((entries[0] + window_seconds) - now))
                return RateLimitDecision(False, limit, 0, retry_after)
            return RateLimitDecision(True, limit, limit - used, 0)

    def consume(
        self, bucket: str, subject: str, *, limit: int, window_seconds: int
    ) -> RateLimitDecision:
        """Check the limit and record a hit when allowed."""
        now = self._clock()
        key = (bucket, subject)
        with self._lock:
            self._maybe_sweep(now, window_seconds)
            entries = self._buckets.setdefault(key, deque())
            self._evict(entries, now, window_seconds)
            if len(entries) >= limit:
                retry_after = max(1, math.ceil((entries[0] + window_seconds) - now))
                return RateLimitDecision(False, limit, 0, retry_after)
            entries.append(now)
            return RateLimitDecision(True, limit, limit - len(entries), 0)

    def record(self, bucket: str, subject: str, *, window_seconds: int) -> None:
        """Record an event (e.g., an authentication failure) into a bucket."""
        now = self._clock()
        key = (bucket, subject)
        with self._lock:
            self._maybe_sweep(now, window_seconds)
            entries = self._buckets.setdefault(key, deque())
            self._evict(entries, now, window_seconds)
            entries.append(now)


def subject_digest(value: str) -> str:
    """Return a short non-reversible identifier for rate-limit bucketing."""
    return hashlib.sha256(value.encode("utf-8")).hexdigest()[:16]


def _rate_limit_headers(decision: RateLimitDecision) -> list[tuple[bytes, bytes]]:
    headers = [
        (b"x-ratelimit-limit", str(decision.limit).encode("ascii")),
        (b"x-ratelimit-remaining", str(decision.remaining).encode("ascii")),
    ]
    if not decision.allowed:
        headers.append((b"retry-after", str(decision.retry_after_seconds).encode("ascii")))
    return headers


def _extract_presented_key(raw_headers: list[tuple[bytes, bytes]]) -> str | None:
    headers = {k.decode("latin-1").lower(): v.decode("latin-1") for k, v in raw_headers}
    api_key = headers.get("x-asgp-key", "").strip()
    if api_key:
        return api_key
    authorization = headers.get("authorization", "")
    scheme, _, token = authorization.partition(" ")
    if scheme.lower() == "bearer" and token.strip():
        return token.strip()
    return None


def _is_rate_limited_action_path(path: str, api_prefix: str) -> bool:
    if path == f"{api_prefix}/actions/verify":
        return True
    if path == f"{api_prefix}/intents/drafts":
        return True
    if path.startswith(f"{api_prefix}/approvals/") and path.endswith("/consume"):
        return True
    if path.startswith(f"{api_prefix}/intents/sessions/") and path.endswith("/token"):
        return True
    return False


class RateLimitMiddleware:
    """Pure ASGI middleware enforcing per-key action limits and per-IP auth failure limits.

    The client IP is the direct peer address; ``X-Forwarded-For`` is not trusted. Behind a
    reverse proxy every client shares the proxy's address, so configure limits accordingly.

    When ``authenticator`` is given, a client IP in auth-failure lockout still lets through
    requests that present a valid API key, so one client guessing keys cannot lock out every
    legitimate caller behind the same address. Requests with a missing or invalid key keep
    getting ``429``. Trade-off: during lockout a guessed key that happens to be valid is not
    refused; API keys are high-entropy (>= 16 characters), so this does not make online
    guessing practical, and every invalid guess is still rejected.
    """

    def __init__(
        self,
        app: Any,
        *,
        limiter: RateLimiter,
        api_prefix: str,
        verify_limit: int,
        auth_limit: int,
        window_seconds: int,
        authenticator: Callable[[str], bool] | None = None,
    ) -> None:
        self.app = app
        self.limiter = limiter
        self.api_prefix = api_prefix
        self.verify_limit = verify_limit
        self.auth_limit = auth_limit
        self.window_seconds = window_seconds
        self.authenticator = authenticator

    def _has_valid_key(self, presented: str | None) -> bool:
        if not presented or self.authenticator is None:
            return False
        try:
            return bool(self.authenticator(presented))
        except Exception:  # fail closed: an auth error never lifts the lockout
            return False

    async def __call__(self, scope: dict[str, Any], receive: Any, send: Any) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        method = scope.get("method", "GET")
        path = scope.get("path", "")
        if method == "OPTIONS" or path == f"{self.api_prefix}/health":
            await self.app(scope, receive, send)
            return

        client = scope.get("client")
        client_ip = client[0] if client else "unknown"
        auth_check = self.limiter.peek(
            "auth_fail",
            client_ip,
            limit=self.auth_limit,
            window_seconds=self.window_seconds,
        )
        presented = _extract_presented_key(scope.get("headers", []))
        if not auth_check.allowed and not self._has_valid_key(presented):
            await self._send_429(send, "Too many failed authentication attempts", auth_check)
            return

        verify_decision: RateLimitDecision | None = None
        if _is_rate_limited_action_path(path, self.api_prefix):
            subject = f"key:{subject_digest(presented)}" if presented else f"ip:{client_ip}"
            verify_decision = self.limiter.consume(
                "verify",
                subject,
                limit=self.verify_limit,
                window_seconds=self.window_seconds,
            )
            if not verify_decision.allowed:
                await self._send_429(send, "Rate limit exceeded", verify_decision)
                return

        async def send_wrapper(message: dict[str, Any]) -> None:
            if message["type"] == "http.response.start":
                if message.get("status") == 401:
                    self.limiter.record("auth_fail", client_ip, window_seconds=self.window_seconds)
                if verify_decision is not None:
                    headers = list(message.get("headers", []))
                    headers.extend(_rate_limit_headers(verify_decision))
                    message = {**message, "headers": headers}
            await send(message)

        await self.app(scope, receive, send_wrapper)

    @staticmethod
    async def _send_429(send: Any, detail: str, decision: RateLimitDecision) -> None:
        body = json.dumps({"detail": detail}).encode("utf-8")
        headers = [
            (b"content-type", b"application/json"),
            (b"content-length", str(len(body)).encode("ascii")),
            *_rate_limit_headers(decision),
        ]
        await send({"type": "http.response.start", "status": 429, "headers": headers})
        await send({"type": "http.response.body", "body": body})
