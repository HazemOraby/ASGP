"""ASGP-21: shared limits and fail-closed outages."""

import os
import uuid
from concurrent.futures import ProcessPoolExecutor

import anyio
import pytest
from app.core.ratelimit import RateLimitMiddleware, RateLimitStoreUnavailable, RedisRateLimiter


def _worker(url: str, subject: str) -> bool:
    return RedisRateLimiter(url).consume("verify", subject, limit=3, window_seconds=60).allowed


def test_two_processes_share_one_atomic_window() -> None:
    url = os.getenv("ASGP_TEST_REDIS_URL")
    if not url:
        pytest.skip("requires the CI Redis service (ASGP_TEST_REDIS_URL)")
    subject = str(uuid.uuid4())
    with ProcessPoolExecutor(max_workers=2) as workers:
        results = list(workers.map(_worker, [url] * 8, [subject] * 8))
    assert sum(results) == 3
    assert not RedisRateLimiter(url).peek("verify", subject, limit=3, window_seconds=60).allowed


def test_store_outage_rejects_request_without_running_app() -> None:
    calls = []

    class BrokenStore:
        def peek(self, *args, **kwargs):
            raise RateLimitStoreUnavailable("offline")

    async def app(scope, receive, send):
        calls.append(scope)

    middleware = RateLimitMiddleware(
        app,
        limiter=BrokenStore(),
        api_prefix="/api/v1",
        verify_limit=2,
        auth_limit=2,
        window_seconds=60,
    )
    messages = []

    async def receive():
        return {"type": "http.request", "body": b""}

    async def send(message):
        messages.append(message)

    anyio.run(
        middleware,
        {"type": "http", "method": "POST", "path": "/api/v1/actions/verify", "headers": []},
        receive,
        send,
    )
    assert messages[0]["status"] == 503
    assert not calls


def test_store_outage_while_recording_401_preserves_rejection() -> None:
    class BrokenRecordingStore:
        def peek(self, *args, **kwargs):
            from app.core.ratelimit import RateLimitDecision

            return RateLimitDecision(True, 2, 2, 0)

        def record(self, *args, **kwargs):
            raise RateLimitStoreUnavailable("offline")

    async def app(scope, receive, send):
        await send({"type": "http.response.start", "status": 401, "headers": []})
        await send({"type": "http.response.body", "body": b"unauthorized"})

    middleware = RateLimitMiddleware(
        app,
        limiter=BrokenRecordingStore(),
        api_prefix="/api/v1",
        verify_limit=2,
        auth_limit=2,
        window_seconds=60,
    )
    messages = []

    async def receive():
        return {"type": "http.request", "body": b""}

    async def send(message):
        messages.append(message)

    anyio.run(
        middleware,
        {"type": "http", "method": "POST", "path": "/api/v1/tools", "headers": []},
        receive,
        send,
    )
    assert [message["type"] for message in messages] == [
        "http.response.start",
        "http.response.body",
    ]
    assert messages[0]["status"] == 401
