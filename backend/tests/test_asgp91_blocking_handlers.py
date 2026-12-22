"""ASGP-91: handlers that do slow blocking work (the injection classifier, the audit chain
check, the signed export) run in the thread pool, not on the event loop, so one slow scan does
not stop the worker from answering other requests."""

import asyncio
import inspect
import time
from pathlib import Path

import httpx
from app.api import audit, security
from app.domain.security import ContentScanResult
from app.main import create_app
from fastapi.testclient import TestClient

USER = "user-key-0123456789abcdef"
KEYS = f"admin:ops:admin-key-0123456789abcdef,user:alice:{USER}"
SLOW_SECONDS = 1.0


def h(key: str) -> dict[str, str]:
    return {"X-ASGP-Key": key}


def test_slow_work_handlers_are_not_coroutines() -> None:
    for handler in (
        security.scan_content,
        security.guard_content_ingress,
        audit.verify_audit_chain,
        audit.export_audit_trail,
    ):
        assert not inspect.iscoroutinefunction(handler), handler.__name__


def test_a_slow_ingress_scan_does_not_hold_up_other_requests(tmp_path: Path) -> None:
    url = f"sqlite+pysqlite:///{(tmp_path / 'asgp91.db').as_posix()}"
    app = create_app(database_url=url, initialize_schema=True, auth_mode="required", api_keys=KEYS)
    with TestClient(app) as client:
        session_id = client.post(
            "/api/v1/sessions",
            json={"intent": "Read the report", "allowed_tools": ["read_file"]},
            headers=h(USER),
        ).json()["session_id"]

    def slow_scan(content: str) -> ContentScanResult:  # a classifier taking its time
        time.sleep(SLOW_SECONDS)
        return ContentScanResult(suspicious=False, max_confidence=0.0, findings=())

    app.state.services.injection.scan_text = slow_scan

    async def run() -> tuple[float, float, int]:
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://asgp.test") as ac:
            started = time.perf_counter()

            async def ingress() -> float:
                response = await ac.post(
                    "/api/v1/content/ingress",
                    json={"session_id": session_id, "content": "plain text", "source": "file"},
                    headers=h(USER),
                )
                response.raise_for_status()
                return time.perf_counter() - started

            async def health() -> tuple[float, int]:
                await asyncio.sleep(0.1)  # the scan is already running
                response = await ac.get("/api/v1/health")
                return time.perf_counter() - started, response.status_code

            ingress_done, (health_done, status) = await asyncio.gather(ingress(), health())
            return ingress_done, health_done, status

    ingress_done, health_done, status = asyncio.run(run())
    assert status == 200
    assert ingress_done >= SLOW_SECONDS
    # On the event loop the health check would wait for the whole scan.
    assert health_done < SLOW_SECONDS / 2
