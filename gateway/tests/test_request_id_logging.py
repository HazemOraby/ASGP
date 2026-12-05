import asyncio
import json
import logging
from uuid import uuid4

import httpx
import mcp_types as types
from asgp_gateway.gateway import ASGPGateway
from asgp_sdk.client import ASGPClient
from asgp_sdk.guard import ToolGuard
from starlette.testclient import TestClient


class _DummyUpstream:
    async def list_tools(self) -> types.ListToolsResult:
        return types.ListToolsResult(
            tools=[
                types.Tool(
                    name="read_note",
                    description="Read a note",
                    input_schema={"type": "object", "properties": {"id": {"type": "string"}}},
                )
            ]
        )

    async def call_tool(
        self, name: str, arguments: dict | None = None, **_kwargs: object
    ) -> types.CallToolResult:
        return types.CallToolResult(
            content=[types.TextContent(type="text", text="note contents")], is_error=False
        )


def test_gateway_propagates_and_logs_request_id(caplog) -> None:
    sent_request_ids: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        req_id = request.headers["x-request-id"]
        sent_request_ids.append(req_id)
        payload = json.loads(request.content.decode("utf-8"))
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

    http_client = httpx.Client(transport=httpx.MockTransport(handler))
    client = ASGPClient(
        "http://localhost:8000",
        api_key="agent-key-12345678",
        http_client=http_client,
    )
    guard = ToolGuard(client, session_id=uuid4())
    gateway = ASGPGateway(guard, {"notes": _DummyUpstream()}, scan_results=False)

    async def run() -> None:
        await gateway.discover()
        await gateway.call_tool("read_note", {"secret_note": "TOP_SECRET_ARG"})

    with caplog.at_level(logging.INFO):
        asyncio.run(run())

    assert len(sent_request_ids) == 1
    req_id = sent_request_ids[0]
    assert req_id in caplog.text
    assert "TOP_SECRET_ARG" not in caplog.text
    assert "agent-key-12345678" not in caplog.text


def test_gateway_http_app_returns_x_request_id() -> None:
    client = ASGPClient("http://localhost:8000")
    guard = ToolGuard(client, session_id=uuid4())
    gateway = ASGPGateway(guard, {"notes": _DummyUpstream()}, scan_results=False)
    app = gateway.build_http_app(bearer_token="gateway-secret-token")

    with TestClient(app) as http:
        resp = http.post("/mcp", headers={"X-Request-ID": "gw-http-99"})
        assert resp.status_code == 401
        assert resp.headers.get("X-Request-ID") == "gw-http-99"
