import json
import logging
from uuid import uuid4

import httpx
from asgp_sdk.client import ASGPClient
from asgp_sdk.contracts import ActionRequest, ContentIngressRequest


def test_sdk_client_sends_and_logs_x_request_id_without_leaking_secrets(caplog) -> None:
    captured_headers: list[dict[str, str]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        captured_headers.append(dict(request.headers))
        req_id = request.headers["x-request-id"]
        payload = json.loads(request.content.decode("utf-8"))
        if request.url.path.endswith("/actions/verify"):
            return httpx.Response(
                200,
                json={
                    "action_id": payload["action_id"],
                    "outcome": "ALLOW",
                    "reason_codes": ["WITHIN_SCOPE"],
                    "risk_before": 0,
                    "risk_delta": 0,
                    "risk_after": 0,
                },
                headers={"X-Request-ID": req_id},
            )
        return httpx.Response(
            200,
            json={
                "disposition": "clean",
                "safe_content": payload["content"],
                "max_confidence": 0.0,
                "findings": [],
            },
            headers={"X-Request-ID": req_id},
        )

    http_client = httpx.Client(transport=httpx.MockTransport(handler))
    client = ASGPClient(
        "http://localhost:8000",
        api_key="agent-secret-key-0001",
        http_client=http_client,
    )
    session_id = uuid4()

    with caplog.at_level(logging.DEBUG, logger="asgp_sdk.client"):
        client.verify(
            ActionRequest(
                action_id=uuid4(),
                session_id=session_id,
                tool_name="read_doc",
                parameters={"secret": "DO_NOT_LOG_ARG"},
            ),
            request_id="sdk-req-101",
        )
        client.ingest_content(
            ContentIngressRequest(
                session_id=session_id,
                source="email",
                content="DO_NOT_LOG_CONTENT",
            ),
            request_id="sdk-req-102",
        )

    assert captured_headers[0]["x-request-id"] == "sdk-req-101"
    assert captured_headers[1]["x-request-id"] == "sdk-req-102"
    assert "sdk-req-101" in caplog.text
    assert "sdk-req-102" in caplog.text
    assert "agent-secret-key-0001" not in caplog.text
    assert "DO_NOT_LOG_ARG" not in caplog.text
    assert "DO_NOT_LOG_CONTENT" not in caplog.text
