"""In-memory sliding-window rate limiter and ASGI middleware for API protection."""

import hashlib
import json
import logging
import math
import threading
import time
from collections import deque
from collections.abc import Callable
from dataclasses import dataclass
from functools import partial
from typing import Any, Protocol

import anyio

from app.core.metric_counters import MetricCounterStore

# Idle subjects are dropped every this many limiter operations, bounding memory.
_SWEEP_INTERVAL = 1024


@dataclass(frozen=True)
class RateLimitDecision:
    allowed: bool
    limit: int
    remaining: int
    retry_after_seconds: int


class RateLimitStoreUnavailable(Exception):
    """A shared limiter cannot be consulted; callers must fail closed."""


class LimiterBackend(Protocol):
    def peek(
        self, bucket: str, subject: str, *, limit: int, window_seconds: int
    ) -> RateLimitDecision: ...
    def consume(
        self, bucket: str, subject: str, *, limit: int, window_seconds: int
    ) -> RateLimitDecision: ...
    def record(self, bucket: str, subject: str, *, window_seconds: int) -> None: ...
    def record_rejection(self, bucket: str) -> None: ...
    def rejection_counts(self) -> dict[str, int]: ...


class _RejectionCounter:
    """Count 429s locally and, when configured, in shared durable storage."""

    def _init_rejections(self, counter_store: MetricCounterStore | None = None) -> None:
        self._rejections_lock = threading.Lock()
        self._rejections: dict[str, int] = {"verify": 0, "auth_fail": 0}
        self._counter_store = counter_store
        self._counter_store_failure_logged = False

    def record_rejection(self, bucket: str) -> None:
        with self._rejections_lock:
            self._rejections[bucket] = self._rejections.get(bucket, 0) + 1
        if self._counter_store is not None:
            try:
                self._counter_store.increment_metric_counter(f"rate_limit_rejections:{bucket}")
            except Exception as error:
                self._log_counter_store_failure("enqueue", error)
            else:
                self._clear_counter_store_failure()

    def rejection_counts(self) -> dict[str, int]:
        with self._rejections_lock:
            local = dict(self._rejections)
        if self._counter_store is None:
            return local
        try:
            values = self._counter_store.metric_counter_values("rate_limit_rejections:")
        except Exception as error:
            self._log_counter_store_failure("read", error)
            return local
        self._clear_counter_store_failure()
        return {bucket: values.get(f"rate_limit_rejections:{bucket}", 0) for bucket in local}

    def _log_counter_store_failure(self, operation: str, error: Exception) -> None:
        with self._rejections_lock:
            if self._counter_store_failure_logged:
                return
            self._counter_store_failure_logged = True
        logging.getLogger(__name__).warning(
            "Could not %s shared rate-limit rejection metrics (%s).",
            operation,
            type(error).__name__,
        )

    def _clear_counter_store_failure(self) -> None:
        with self._rejections_lock:
            self._counter_store_failure_logged = False


class RateLimiter(_RejectionCounter):
    """Thread-safe sliding-window rate limiter with an injectable clock for deterministic tests.

    State lives in process memory, so each worker process keeps its own counters: with N
    workers a subject can make up to N times the configured number of requests.
    """

    def __init__(
        self,
        *,
        clock: Callable[[], float] = time.monotonic,
        counter_store: MetricCounterStore | None = None,
    ) -> None:
        self._clock = clock
        self._lock = threading.Lock()
        self._buckets: dict[tuple[str, str], deque[float]] = {}
        self._init_rejections(counter_store)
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


# Redis runs the entire sliding-window operation atomically on its server. Use a
# counter for unique members even when two workers arrive in the same millisecond.
_REDIS_WINDOW_SCRIPT = """
local key, seq = KEYS[1], KEYS[2]
local time = redis.call('TIME')
local now = tonumber(time[1]) * 1000 + math.floor(tonumber(time[2]) / 1000)
local window = tonumber(ARGV[1])
local limit = tonumber(ARGV[2])
local action = ARGV[3]
redis.call('ZREMRANGEBYSCORE', key, '-inf', now - window)
local used = redis.call('ZCARD', key)
local allowed = (used < limit) and 1 or 0
if action == 'record' or (action == 'consume' and allowed == 1) then
  local id = redis.call('INCR', seq)
  redis.call('ZADD', key, now, tostring(now) .. ':' .. tostring(id))
  used = used + 1
  redis.call('EXPIRE', key, math.ceil(window / 1000) + 1)
  redis.call('EXPIRE', seq, math.ceil(window / 1000) + 1)
end
local first = redis.call('ZRANGE', key, 0, 0, 'WITHSCORES')
local retry = 0
if allowed == 0 and #first > 0 then
  retry = math.max(1, math.ceil((tonumber(first[2]) + window - now) / 1000))
end
return {allowed, used, retry}
"""


class RedisRateLimiter(_RejectionCounter):
    """Shared sliding-window limiter. Redis time avoids skew between workers."""

    def __init__(self, url: str, *, counter_store: MetricCounterStore | None = None) -> None:
        try:
            import redis
        except ImportError as error:
            raise RuntimeError("Install asgp-backend[redis] for Redis rate limiting") from error
        self._client = redis.Redis.from_url(url, socket_connect_timeout=2, socket_timeout=2)
        self._init_rejections(counter_store)

    def _evaluate(
        self, bucket: str, subject: str, *, limit: int, window_seconds: int, action: str
    ) -> RateLimitDecision:
        # Both script keys must share a Redis Cluster hash slot.
        key = f"asgp:ratelimit:{{{subject_digest(bucket + ':' + subject)}}}"
        try:
            allowed, used, retry = self._client.eval(
                _REDIS_WINDOW_SCRIPT,
                2,
                key,
                f"{key}:seq",
                window_seconds * 1000,
                limit,
                action,
            )
        except Exception as error:
            raise RateLimitStoreUnavailable("rate limit store unavailable") from error
        return RateLimitDecision(bool(allowed), limit, max(0, limit - used), retry)

    def peek(
        self, bucket: str, subject: str, *, limit: int, window_seconds: int
    ) -> RateLimitDecision:
        return self._evaluate(
            bucket, subject, limit=limit, window_seconds=window_seconds, action="peek"
        )

    def consume(
        self, bucket: str, subject: str, *, limit: int, window_seconds: int
    ) -> RateLimitDecision:
        return self._evaluate(
            bucket, subject, limit=limit, window_seconds=window_seconds, action="consume"
        )

    def record(self, bucket: str, subject: str, *, window_seconds: int) -> None:
        self._evaluate(bucket, subject, limit=2**31, window_seconds=window_seconds, action="record")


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
        limiter: LimiterBackend,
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

    async def _limit_call(self, method: str, *args: Any, **kwargs: Any) -> Any:
        """Keep synchronous in-memory and Redis clients off the ASGI event loop."""
        operation = getattr(self.limiter, method)
        return await anyio.to_thread.run_sync(partial(operation, *args, **kwargs))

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
        try:
            await self._check(scope, receive, send, client_ip, path)
        except RateLimitStoreUnavailable:
            await self._send_503(send)

    async def _check(
        self, scope: dict[str, Any], receive: Any, send: Any, client_ip: str, path: str
    ) -> None:
        auth_check = await self._limit_call(
            "peek",
            "auth_fail",
            client_ip,
            limit=self.auth_limit,
            window_seconds=self.window_seconds,
        )
        presented = _extract_presented_key(scope.get("headers", []))
        valid_browser = False
        if not auth_check.allowed and not presented:
            # Existing authenticated browser sessions have the same lockout
            # exemption as valid API keys. Never trust cookie presence alone.
            from starlette.requests import Request

            from app.core.browser_sessions import authenticate_browser

            try:
                valid_browser = bool(
                    await anyio.to_thread.run_sync(authenticate_browser, Request(scope))
                )
            except Exception:
                valid_browser = False
        if not auth_check.allowed and not self._has_valid_key(presented) and not valid_browser:
            self.limiter.record_rejection("auth_fail")
            await self._send_429(send, "Too many failed authentication attempts", auth_check)
            return

        verify_decision: RateLimitDecision | None = None
        if _is_rate_limited_action_path(path, self.api_prefix):
            subject = f"key:{subject_digest(presented)}" if presented else f"ip:{client_ip}"
            verify_decision = await self._limit_call(
                "consume",
                "verify",
                subject,
                limit=self.verify_limit,
                window_seconds=self.window_seconds,
            )
            if not verify_decision.allowed:
                self.limiter.record_rejection("verify")
                await self._send_429(send, "Rate limit exceeded", verify_decision)
                return

        async def send_wrapper(message: dict[str, Any]) -> None:
            if message["type"] == "http.response.start":
                if message.get("status") == 401:
                    try:
                        await self._limit_call(
                            "record", "auth_fail", client_ip, window_seconds=self.window_seconds
                        )
                    except RateLimitStoreUnavailable:
                        # The application has already rejected this request. Preserve its 401
                        # rather than replacing it with a broken response or second status line.
                        logging.getLogger(__name__).warning(
                            "Could not record failed authentication for rate limiting"
                        )
                if verify_decision is not None:
                    headers = list(message.get("headers", []))
                    headers.extend(_rate_limit_headers(verify_decision))
                    message = {**message, "headers": headers}
            await send(message)

        await self.app(scope, receive, send_wrapper)

    @staticmethod
    async def _send_503(send: Any) -> None:
        body = b'{"detail":"Rate limit store unavailable"}'
        await send(
            {
                "type": "http.response.start",
                "status": 503,
                "headers": [
                    (b"content-type", b"application/json"),
                    (b"content-length", str(len(body)).encode("ascii")),
                ],
            }
        )
        await send({"type": "http.response.body", "body": body})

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
