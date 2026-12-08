"""ASGP-64: security headers, request body size limits (413), timeouts (504), and uvicorn."""

import asyncio
import base64
import json
from pathlib import Path
from typing import Any

import anyio
import httpx
import pytest
from app.core.config import get_settings
from app.core.http_hardening import (
    HSTS_VALUE,
    JSON_CSP,
    RequestLimitMiddleware,
    SecurityHeadersMiddleware,
)
from app.main import create_app
from fastapi.testclient import TestClient

ADMIN_KEY = "admin-key-0123456789abcdef"
KEYS = f"admin:ops:{ADMIN_KEY}"
ROOT = Path(__file__).resolve().parents[2]


def make_client(tmp_path: Path, **kwargs: Any) -> TestClient:
    url = f"sqlite+pysqlite:///{(tmp_path / 'hardening.db').as_posix()}"
    return TestClient(create_app(database_url=url, initialize_schema=True, **kwargs))


def assert_baseline_headers(response: httpx.Response) -> None:
    assert response.headers["x-content-type-options"] == "nosniff"
    assert response.headers["referrer-policy"] == "no-referrer"
    assert response.headers["x-frame-options"] == "DENY"


# --- Security headers -----------------------------------------------------------------------


def test_security_headers_on_json_errors_and_docs(tmp_path: Path) -> None:
    with make_client(
        tmp_path,
        auth_mode="required",
        api_keys=KEYS,
        rate_limit_enabled=True,
        rate_limit_auth_requests=1,
        rate_limit_window_seconds=60,
        max_request_body_bytes=1024,
    ) as client:
        health = client.get("/api/v1/health")
        assert health.status_code == 200
        assert_baseline_headers(health)
        assert health.headers["content-security-policy"] == JSON_CSP
        assert "strict-transport-security" not in health.headers

        docs = client.get("/docs")
        assert docs.status_code == 200
        assert "text/html" in docs.headers["content-type"]
        assert_baseline_headers(docs)
        assert docs.headers.get("content-security-policy") != JSON_CSP

        unauth = client.get("/api/v1/sessions")
        assert unauth.status_code == 401
        assert_baseline_headers(unauth)
        assert unauth.headers["content-security-policy"] == JSON_CSP

        # Second unauthenticated call triggers 429 from RateLimitMiddleware
        limited = client.get("/api/v1/sessions")
        assert limited.status_code == 429
        assert_baseline_headers(limited)
        assert limited.headers["content-security-policy"] == JSON_CSP

        not_found = client.get("/api/v1/no-such-route", headers={"X-ASGP-Key": ADMIN_KEY})
        assert not_found.status_code == 404
        assert_baseline_headers(not_found)
        assert not_found.headers["content-security-policy"] == JSON_CSP

        invalid = client.post(
            "/api/v1/content/scan",
            json={"unexpected": True},
            headers={"X-ASGP-Key": ADMIN_KEY},
        )
        assert invalid.status_code == 422
        assert_baseline_headers(invalid)
        assert invalid.headers["content-security-policy"] == JSON_CSP

        too_big = client.post(
            "/api/v1/content/scan",
            content=b"{" * 1025,
            headers={"Content-Type": "application/json", "X-ASGP-Key": ADMIN_KEY},
        )
        assert too_big.status_code == 413
        assert_baseline_headers(too_big)
        assert too_big.headers["content-security-policy"] == JSON_CSP


def test_hsts_enabled_only_in_production_including_asgp_env(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # hsts_enabled only switches the header for this test; the production checks of
    # ASGP-62 run on ASGP_ENVIRONMENT alone (the second half of this test).
    with make_client(
        tmp_path,
        hsts_enabled=True,
        auth_mode="required",
        api_keys=KEYS,
    ) as prod_client:
        res = prod_client.get("/api/v1/health")
        assert res.status_code == 200
        assert res.headers["strict-transport-security"] == HSTS_VALUE
        assert res.headers["content-security-policy"] == JSON_CSP

    get_settings.cache_clear()
    try:
        monkeypatch.delenv("ASGP_ENVIRONMENT", raising=False)
        monkeypatch.setenv("ASGP_ENV", "production")
        monkeypatch.setenv("ASGP_AUTH_MODE", "required")
        monkeypatch.setenv("ASGP_REQUIRE_INTENT_TOKEN", "true")
        monkeypatch.setenv("ASGP_API_KEYS", f"admin:ops:{'k' * 40}")
        monkeypatch.setenv(
            "ASGP_INTENT_SIGNING_KEY", base64.b64encode(bytes(range(32))).decode("ascii")
        )
        monkeypatch.setenv(
            "ASGP_DATABASE_URL",
            "postgresql+psycopg://asgp:a-long-random-database-password@db:5432/asgp",
        )
        monkeypatch.setenv("ASGP_ALLOWED_ORIGINS", "https://asgp.example.org")
        monkeypatch.setenv("ASGP_RATE_LIMIT_ENABLED", "false")
        get_settings.cache_clear()
        app = create_app()
        with TestClient(app) as env_client:
            res = env_client.get("/api/v1/health")
            assert res.status_code == 200
            assert res.headers["strict-transport-security"] == HSTS_VALUE
    finally:
        get_settings.cache_clear()


# --- Request body size limits (413) ---------------------------------------------------------


def test_request_body_limit_rejects_oversized_before_parsing(tmp_path: Path) -> None:
    limit = 2048
    with make_client(
        tmp_path,
        auth_mode="disabled",
        max_request_body_bytes=limit,
    ) as client:
        # Exact limit passes the middleware (invalid JSON reaches FastAPI -> 422, not 413)
        exact = client.post(
            "/api/v1/actions/verify",
            content=b"{" * limit,
            headers={"Content-Type": "application/json"},
        )
        assert exact.status_code == 422

        # One byte over limit with malformed JSON fails before parsing with 413
        over = client.post(
            "/api/v1/actions/verify",
            content=b"{" * (limit + 1),
            headers={"Content-Type": "application/json"},
        )
        assert over.status_code == 413
        assert over.json() == {"detail": "Request body too large"}
        assert_baseline_headers(over)

        # Invalid or negative Content-Length fails closed with 400
        for bad_len in ("not-a-number", "-5"):
            bad = client.post(
                "/api/v1/actions/verify",
                content=b"{}",
                headers={"Content-Type": "application/json", "Content-Length": bad_len},
            )
            assert bad.status_code == 400
            assert_baseline_headers(bad)


def test_streaming_chunked_and_lying_content_length_rejected_before_app() -> None:
    downstream_called = 0

    async def downstream(scope: dict[str, Any], receive: Any, send: Any) -> None:
        nonlocal downstream_called
        downstream_called += 1
        await send({"type": "http.response.start", "status": 200, "headers": []})
        await send({"type": "http.response.body", "body": b"ok"})

    app = SecurityHeadersMiddleware(
        RequestLimitMiddleware(downstream, max_body_bytes=1024, timeout_seconds=5.0)
    )

    async def run() -> None:
        # Streaming request with no Content-Length exceeding 1024 bytes
        async def oversized_stream():
            yield b"a" * 600
            yield b"b" * 600

        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app)  # type: ignore[arg-type]
        ) as client:
            stream_res = await client.post(
                "http://asgp.test/api/v1/actions/verify",
                content=oversized_stream(),
            )
            assert stream_res.status_code == 413
            assert_baseline_headers(stream_res)
            assert stream_res.headers["content-security-policy"] == JSON_CSP

        # Lying Content-Length (declares 10 bytes, actually sends 1500 bytes across chunks)
        sent: list[dict[str, Any]] = []
        chunks = iter(
            [
                {"type": "http.request", "body": b"x" * 700, "more_body": True},
                {"type": "http.request", "body": b"y" * 800, "more_body": False},
            ]
        )

        async def receive() -> dict[str, Any]:
            return next(chunks)

        async def send(msg: dict[str, Any]) -> None:
            sent.append(msg)

        await app(
            {
                "type": "http",
                "method": "POST",
                "path": "/api/v1/actions/verify",
                "headers": [(b"content-length", b"10")],
            },
            receive,
            send,
        )
        assert sent[0]["status"] == 413
        assert json.loads(sent[1]["body"]) == {"detail": "Request body too large"}

    asyncio.run(run())
    assert downstream_called == 0


def test_content_scan_keeps_its_own_100k_domain_limit_under_1mb_default(tmp_path: Path) -> None:
    with make_client(tmp_path, auth_mode="required", api_keys=KEYS) as client:
        ok = client.post(
            "/api/v1/content/scan",
            json={"content": "a" * 100_000, "source": "doc"},
            headers={"X-ASGP-Key": ADMIN_KEY},
        )
        assert ok.status_code == 200
        assert "suspicious" in ok.json()

        too_long = client.post(
            "/api/v1/content/scan",
            json={"content": "a" * 100_001, "source": "doc"},
            headers={"X-ASGP-Key": ADMIN_KEY},
        )
        assert too_long.status_code == 422


# --- Request timeouts (504) & Dockerfile defaults -------------------------------------------


def test_request_timeout_returns_504_with_security_headers() -> None:
    async def slow_app(scope: dict[str, Any], receive: Any, send: Any) -> None:
        await anyio.sleep(0.3)
        await send({"type": "http.response.start", "status": 200, "headers": []})
        await send({"type": "http.response.body", "body": b"late"})

    app = SecurityHeadersMiddleware(
        RequestLimitMiddleware(slow_app, max_body_bytes=1024, timeout_seconds=0.05)
    )

    async def run() -> None:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app)  # type: ignore[arg-type]
        ) as client:
            slow_res = await client.get("http://asgp.test/api/v1/health")
            assert slow_res.status_code == 504
            assert slow_res.json() == {"detail": "Request timed out"}
            assert_baseline_headers(slow_res)
            assert slow_res.headers["content-security-policy"] == JSON_CSP

            # Slow body upload also times out with 504 before reaching downstream app
            async def slow_stream():
                yield b"{"
                await anyio.sleep(0.3)
                yield b"}"

            slow_body = await client.post(
                "http://asgp.test/api/v1/actions/verify",
                content=slow_stream(),
            )
            assert slow_body.status_code == 504
            assert_baseline_headers(slow_body)

    asyncio.run(run())


def test_dockerfile_sets_uvicorn_timeouts_concurrency_and_trusted_proxy() -> None:
    dockerfile = (ROOT / "backend" / "Dockerfile").read_text(encoding="utf-8")
    assert "--timeout-keep-alive" in dockerfile
    assert "--limit-concurrency" in dockerfile
    assert "--timeout-graceful-shutdown" in dockerfile
    assert "--proxy-headers" in dockerfile
    assert "--forwarded-allow-ips" in dockerfile
    assert "forwarded-allow-ips=*" not in dockerfile
    assert "forwarded-allow-ips '*'" not in dockerfile
    assert 'forwarded-allow-ips "*"' not in dockerfile
