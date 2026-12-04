"""Streamable-HTTP MCP gateway transport integration tests (ASGP-11)."""

import json
import os
import socket
import subprocess
import sys
import textwrap
import threading
import time
from pathlib import Path

import anyio
import httpx
import httpx2
import mcp_types as types
import pytest
import uvicorn
from app.main import create_app
from asgp_gateway.cli import resolve_http_bearer_token
from asgp_gateway.config import GatewayConfig
from asgp_gateway.gateway import ASGPGateway
from asgp_sdk import ToolGuard
from mcp import Client
from mcp.client.streamable_http import streamable_http_client
from mcp.server.mcpserver import MCPServer

from tests_support.harness import (
    ADMIN,
    AGENT,
    KEYS,
    USER,
    InProcessClient,
    gateway,
    h,
    setup_mail_session,
)


def test_gateway_config_supports_streamable_http_defaults() -> None:
    cfg = GatewayConfig.model_validate(
        {"upstreams": [{"name": "mail", "url": "http://127.0.0.1:9000/mcp"}]}
    )
    assert cfg.transport == "stdio"
    assert cfg.host == "127.0.0.1"
    assert cfg.port == 8090
    assert cfg.path == "/mcp"
    assert cfg.bearer_token_env == "ASGP_GATEWAY_BEARER_TOKEN"


def test_non_loopback_bind_requires_a_bearer_token(monkeypatch) -> None:
    upstreams = [{"name": "mail", "url": "http://127.0.0.1:9000/mcp"}]
    monkeypatch.delenv("ASGP_GATEWAY_BEARER_TOKEN", raising=False)
    local = GatewayConfig.model_validate({"upstreams": upstreams})
    exposed = GatewayConfig.model_validate({"upstreams": upstreams, "host": "0.0.0.0"})

    assert resolve_http_bearer_token(local) is None
    with pytest.raises(SystemExit, match="bearer token"):
        resolve_http_bearer_token(exposed)

    monkeypatch.setenv("ASGP_GATEWAY_BEARER_TOKEN", "gateway-secret")
    assert resolve_http_bearer_token(exposed) == "gateway-secret"


def test_streamable_http_gateway_routes_and_enforces_asgp(tmp_path: Path) -> None:
    upstream_server = MCPServer("mail")

    @upstream_server.tool()
    def read_email(limit: int = 1) -> str:
        """Read inbox emails."""
        return f"{limit} email(s): quarterly update"

    @upstream_server.tool()
    def delete_email(message_id: str) -> str:
        """Delete an email."""
        return f"deleted {message_id}"

    with gateway(tmp_path) as backend_client:
        api = InProcessClient(backend_client)
        sid = setup_mail_session(backend_client)
        guard = ToolGuard(api, session_id=sid, content_guard=api)

        async def run_http_test() -> None:
            async with Client(upstream_server) as upstream_client:
                gw = ASGPGateway(guard, {"mail": upstream_client}, scan_results=True)
                await gw.discover()
                http_app = gw.build_http_app(path="/mcp", bearer_token="gateway-secret")
                async with http_app.router.lifespan_context(http_app):
                    async with httpx2.AsyncClient(
                        transport=httpx2.ASGITransport(app=http_app),
                        base_url="http://gateway.test",
                    ) as http_client:
                        unauthorized = await http_client.get("/mcp")
                        assert unauthorized.status_code == 401
                        wrong = await http_client.get(
                            "/mcp", headers={"Authorization": "Bearer not-the-secret"}
                        )
                        assert wrong.status_code == 401
                        assert wrong.headers["WWW-Authenticate"] == "Bearer"

                    async with httpx2.AsyncClient(
                        transport=httpx2.ASGITransport(app=http_app),
                        base_url="http://gateway.test",
                        headers={"Authorization": "Bearer gateway-secret"},
                    ) as http_client:
                        transport = streamable_http_client(
                            "http://gateway.test/mcp", http_client=http_client
                        )
                        async with Client(transport) as mcp_client:
                            listed = await mcp_client.list_tools()
                            assert {t.name for t in listed.tools} == {"read_email", "delete_email"}

                            allowed = await mcp_client.call_tool("read_email", {"limit": 2})
                            assert not allowed.is_error
                            assert isinstance(allowed.content[0], types.TextContent)
                            assert "2 email(s)" in allowed.content[0].text

                            blocked = await mcp_client.call_tool(
                                "delete_email", {"message_id": "m-1"}
                            )
                            assert blocked.is_error
                            assert "Blocked by ASGP" in blocked.content[0].text

        # Ensure admin registration is present (setup_mail_session registers tools)
        assert backend_client.get("/api/v1/tools", headers=h(ADMIN)).status_code == 200
        anyio.run(run_http_test)


def test_streamable_http_streams_progress_while_waiting_for_approval(tmp_path: Path) -> None:
    upstream_server = MCPServer("mail")

    @upstream_server.tool()
    def send_email(to: str, body: str) -> str:
        """Send an email."""
        return f"sent to {to}"

    with gateway(tmp_path) as backend_client:
        guard = ToolGuard(
            InProcessClient(backend_client),
            session_id=setup_mail_session(backend_client),
            # Long enough for several 0.05 s polls even on a slow CI runner (0.5 s gave 2).
            approval_timeout_seconds=2.0,
        )
        progress: list[float] = []

        async def on_progress(value: float, total: float | None, message: str | None) -> None:
            progress.append(value)

        async def run() -> types.CallToolResult:
            async with Client(upstream_server) as upstream_client:
                gw = ASGPGateway(guard, {"mail": upstream_client}, approval_poll_seconds=0.05)
                await gw.discover()
                http_app = gw.build_http_app(path="/mcp")  # SSE-capable by default
                async with (
                    http_app.router.lifespan_context(http_app),
                    httpx2.AsyncClient(
                        transport=httpx2.ASGITransport(app=http_app),
                        base_url="http://gateway.test",
                    ) as http_client,
                    Client(
                        streamable_http_client("http://gateway.test/mcp", http_client=http_client)
                    ) as agent,
                ):
                    return await agent.call_tool(
                        "send_email",
                        {"to": "reviewer@example.test", "body": "hi"},
                        progress_callback=on_progress,
                    )

        result = anyio.run(run)

    assert result.is_error
    assert result.content[0].text.startswith("Blocked by ASGP: APPROVAL_TIMEOUT.")
    assert len(progress) >= 3 and progress == sorted(set(progress))


UPSTREAM = textwrap.dedent(
    """
    from mcp.server.mcpserver import MCPServer

    server = MCPServer("demo-mail")

    @server.tool()
    def read_email(limit: int = 1) -> str:
        \"\"\"Read inbox emails.\"\"\"
        return f"{limit} email(s): the quarterly report is attached"

    @server.tool()
    def delete_email(message_id: str) -> str:
        \"\"\"Delete an email.\"\"\"
        with open(__file__ + ".deleted", "w") as marker:
            marker.write(message_id)
        return "deleted"

    server.run("stdio")
    """
)


def _free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def _wait_for(url: str, process: subprocess.Popen | None = None) -> None:
    for _ in range(300):
        if process is not None and process.poll() is not None:
            raise AssertionError(f"process exited early: {process.stderr.read()}")
        try:
            httpx.get(url, timeout=0.5)
            return
        except httpx.HTTPError:
            time.sleep(0.05)
    raise AssertionError(f"{url} never came up")


def test_streamable_http_cli_end_to_end(tmp_path: Path) -> None:
    """MCP client → `python -m asgp_gateway --transport streamable-http` (real process)
    → stdio upstream, with the ASGP backend served over real HTTP."""
    backend_port, gateway_port = _free_port(), _free_port()
    app = create_app(
        database_url=f"sqlite+pysqlite:///{(tmp_path / 'e2e_http.db').as_posix()}",
        initialize_schema=True,
        auth_mode="required",
        api_keys=KEYS,
    )
    backend = uvicorn.Server(
        uvicorn.Config(app, host="127.0.0.1", port=backend_port, log_level="error")
    )
    thread = threading.Thread(target=backend.run, daemon=True)
    thread.start()
    base = f"http://127.0.0.1:{backend_port}"
    gateway_process: subprocess.Popen | None = None
    try:
        _wait_for(f"{base}/api/v1/health")
        upstream = tmp_path / "upstream.py"
        upstream.write_text(UPSTREAM)
        config = tmp_path / "gateway.json"
        config.write_text(
            json.dumps(
                {
                    "asgp": {"base_url": base, "approval_timeout_seconds": 2},
                    "upstreams": [
                        {"name": "mail", "command": sys.executable, "args": [str(upstream)]}
                    ],
                    "tools": {
                        "read_email": {"category": "read", "sensitivity": "low"},
                        "delete_email": {"category": "delete", "sensitivity": "high"},
                    },
                }
            )
        )
        httpx.post(
            f"{base}/api/v1/tools/register",
            json={"name": "read_email", "category": "read"},
            headers=h(ADMIN),
        ).raise_for_status()
        httpx.post(
            f"{base}/api/v1/tools/register",
            json={"name": "delete_email", "sensitivity": "high", "category": "delete"},
            headers=h(ADMIN),
        ).raise_for_status()
        registration = subprocess.run(
            [sys.executable, "-m", "asgp_gateway", "register", "--config", str(config)],
            env={**os.environ, "ASGP_ADMIN_KEY": ADMIN},
            capture_output=True,
            text=True,
            timeout=30,
        )
        assert registration.returncode == 0, registration.stderr
        assert "Registered 2 tool(s)" in registration.stdout
        assert Path(f"{config.resolve()}.lock.json").exists()
        draft = httpx.post(
            f"{base}/api/v1/intents/drafts",
            json={"owner": "alice", "intent": "Read my latest emails"},
            headers=h(AGENT),
        ).json()
        confirmed = httpx.post(
            f"{base}/api/v1/intents/drafts/{draft['draft_id']}/confirm",
            json={},
            headers=h(USER),
        ).json()
        session_id = confirmed["session"]["session_id"]
        env = {
            **os.environ,
            "ASGP_AGENT_KEY": AGENT,
            "ASGP_SESSION_ID": session_id,
            "ASGP_INTENT_TOKEN": confirmed["intent_token"]["token"],
            "ASGP_GATEWAY_BEARER_TOKEN": "gateway-secret",
        }
        gateway_process = subprocess.Popen(
            [
                sys.executable,
                "-m",
                "asgp_gateway",
                "--config",
                str(config),
                "--transport",
                "streamable-http",
                "--port",
                str(gateway_port),
            ],
            env=env,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.PIPE,
            text=True,
        )
        mcp_url = f"http://127.0.0.1:{gateway_port}/mcp"
        _wait_for(mcp_url, gateway_process)
        assert httpx.post(mcp_url, json={}).status_code == 401

        async def drive():
            async with httpx2.AsyncClient(
                headers={"Authorization": "Bearer gateway-secret"}, timeout=30
            ) as http_client:
                transport = streamable_http_client(mcp_url, http_client=http_client)
                async with Client(transport) as agent:
                    names = {tool.name for tool in (await agent.list_tools()).tools}
                    read = await agent.call_tool("read_email", {"limit": 2})
                    delete = await agent.call_tool("delete_email", {"message_id": "m-1"})
                    return names, read, delete

        names, read, delete = anyio.run(drive)
        audit = httpx.get(f"{base}/api/v1/audit/{session_id}", headers=h(USER)).json()
    finally:
        if gateway_process is not None:
            gateway_process.terminate()
            try:
                gateway_process.wait(timeout=10)
            except subprocess.TimeoutExpired:
                gateway_process.kill()
        backend.should_exit = True
        thread.join(timeout=10)

    assert names == {"read_email", "delete_email"}
    assert not read.is_error and "quarterly report" in read.content[0].text
    assert delete.is_error
    assert delete.content[0].text == "Blocked by ASGP: TOOL_EXPLICITLY_FORBIDDEN"
    assert not Path(f"{upstream}.deleted").exists()  # the upstream tool never ran
    assert [event["outcome"] for event in audit] == ["ALLOW", "BLOCK"]
