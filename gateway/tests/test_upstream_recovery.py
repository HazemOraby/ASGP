"""Authenticated remote MCP and restart of a crashed stdio upstream."""

import sys
import textwrap
import time
from pathlib import Path
from types import SimpleNamespace

import anyio
import httpx2
import mcp_types as types
import pytest
from asgp_gateway.config import GatewayConfig, UpstreamServer
from asgp_gateway.gateway import ASGPGateway, UpstreamUnavailable
from asgp_gateway.upstream import ManagedUpstream
from asgp_sdk import ToolGuard
from asgp_sdk.contracts import VerificationResult
from mcp import Client
from mcp.server.mcpserver import MCPServer


class AllowAll:
    def verify(self, request):
        return VerificationResult(
            action_id=request.action_id, outcome="ALLOW", reason_codes=("TOOL_ALLOWED",)
        )


def guard():
    return ToolGuard(AllowAll(), session_id="00000000-0000-0000-0000-000000000011")


def test_header_config_requires_environment_and_refuses_literal_secrets(monkeypatch):
    config = UpstreamServer.model_validate(
        {
            "name": "remote",
            "url": "https://remote.example/mcp",
            "headers": {"Authorization": "Bearer ${REMOTE_TOKEN}", "X-Key": "${REMOTE_KEY}"},
        }
    )
    monkeypatch.delenv("REMOTE_TOKEN", raising=False)
    with pytest.raises(ValueError, match="Set REMOTE_TOKEN"):
        config.resolved_headers()
    monkeypatch.setenv("REMOTE_TOKEN", "test-token")
    monkeypatch.setenv("REMOTE_KEY", "test-key")
    assert config.resolved_headers() == {
        "Authorization": "Bearer test-token",
        "X-Key": "test-key",
    }
    with pytest.raises(ValueError, match="environment variables"):
        UpstreamServer(name="remote", url="https://remote.example/mcp", headers={"X-Key": "secret"})
    with pytest.raises(ValueError, match="without credentials"):
        UpstreamServer(name="remote", url="https://user:pass@remote.example/mcp")
    with pytest.raises(ValueError, match="headers require a URL"):
        UpstreamServer(name="local", command="python", headers={"X-Key": "${REMOTE_KEY}"})
    with pytest.raises(ValueError):
        GatewayConfig.model_validate(
            {
                "upstreams": [
                    {"name": "remote", "url": "https://remote.example/mcp", "timeout_seconds": 0}
                ]
            }
        )
    assert config.call_timeout_seconds == 300
    with pytest.raises(ValueError):
        UpstreamServer(name="remote", url="https://remote.example/mcp", call_timeout_seconds=0)


def test_authenticated_http_upstream_reads_token_from_environment(monkeypatch):
    server = MCPServer("remote")

    @server.tool()
    def ping() -> str:
        """Ping the remote service."""
        return "authenticated response"

    async def run():
        async with Client(server) as local:
            remote = ASGPGateway(guard(), {"local": local}, scan_results=False)
            await remote.discover()
            app = remote.build_http_app(bearer_token="real-secret")
            async with app.router.lifespan_context(app):
                import asgp_gateway.upstream as upstream_module

                original = httpx2.AsyncClient
                monkeypatch.setattr(
                    upstream_module,
                    "httpx2",
                    SimpleNamespace(
                        AsyncClient=lambda **kwargs: original(
                            transport=httpx2.ASGITransport(app=app),
                            base_url="http://remote.test",
                            **kwargs,
                        )
                    ),
                )
                config = UpstreamServer(
                    name="remote",
                    url="http://remote.test/mcp",
                    headers={"Authorization": "Bearer ${REMOTE_TOKEN}"},
                )
                managed = ManagedUpstream(config)
                monkeypatch.setenv("REMOTE_TOKEN", "real-secret")
                try:
                    await managed.start()
                    listed = await managed.list_tools()
                    result = await managed.call_tool("ping", {})
                    assert [tool.name for tool in listed.tools] == ["ping"]
                    assert result.content[0].text == "authenticated response"
                finally:
                    await managed.aclose()

    anyio.run(run)


def test_dead_stdio_upstream_returns_error_then_recovers(tmp_path: Path):
    marker = tmp_path / "crashed"
    script = tmp_path / "server.py"
    script.write_text(
        textwrap.dedent(
            f'''
            import os
            from pathlib import Path
            from mcp.server.mcpserver import MCPServer

            server = MCPServer("recoverable")
            @server.tool()
            def ping() -> str:
                """Respond after one crash."""
                if not Path({str(marker)!r}).exists():
                    Path({str(marker)!r}).write_text("crashed")
                    os._exit(1)
                return "recovered"
            server.run("stdio")
            '''
        ),
        encoding="utf-8",
    )

    async def run():
        managed = ManagedUpstream(
            UpstreamServer(
                name="recoverable", command=sys.executable, args=[str(script)], timeout_seconds=8
            )
        )
        try:
            await managed.start()
            proxy = ASGPGateway(guard(), {"recoverable": managed}, scan_results=False)
            await proxy.discover()
            first = await proxy.call_tool("ping", {})
            second = await proxy.call_tool("ping", {})
            assert first.is_error
            assert first.content[0].text == (
                "Upstream recoverable did not complete the call; "
                "the outcome is unknown. Check before retrying."
            )
            assert not second.is_error
            assert second.content[0].text == "recovered"
            assert [tool.name for tool in (await proxy.list_tools()).tools] == ["ping"]
        finally:
            await managed.aclose()

    anyio.run(run)


def test_slow_tool_timeout_does_not_restart_live_stdio_server(tmp_path: Path):
    script = tmp_path / "slow.py"
    script.write_text(
        textwrap.dedent(
            '''
            import os
            import time
            from mcp.server.mcpserver import MCPServer

            server = MCPServer("slow")
            @server.tool()
            def pid() -> str:
                """Return the server's process ID."""
                return str(os.getpid())

            @server.tool()
            def slow() -> str:
                """Perform a slow operation."""
                time.sleep(1)
                return "completed"

            server.run("stdio")
            '''
        ),
        encoding="utf-8",
    )

    async def run():
        managed = ManagedUpstream(
            UpstreamServer(
                name="slow",
                command=sys.executable,
                args=[str(script)],
                timeout_seconds=5,
                call_timeout_seconds=0.2,
            )
        )
        try:
            await managed.start()
            first = (await managed.call_tool("pid", {})).content[0].text
            with pytest.raises(UpstreamUnavailable) as caught:
                await managed.call_tool("slow", {})
            assert caught.value.outcome_unknown
            assert (await managed.call_tool("pid", {})).content[0].text == first
        finally:
            await managed.aclose()

    anyio.run(run)


def test_down_upstream_does_not_reconnect_on_every_list(monkeypatch):
    monkeypatch.delenv("MISSING_REMOTE_TOKEN", raising=False)
    managed = ManagedUpstream(
        UpstreamServer(
            name="down",
            url="https://remote.example/mcp",
            headers={"Authorization": "Bearer ${MISSING_REMOTE_TOKEN}"},
        )
    )

    async def run():
        with pytest.raises(UpstreamUnavailable):
            await managed.start()
        before = time.monotonic()
        for _ in range(3):
            with pytest.raises(UpstreamUnavailable) as caught:
                await managed.list_tools()
            assert not caught.value.outcome_unknown  # nothing was sent
        assert managed._failures == 1
        assert time.monotonic() - before < 1
        await managed.aclose()

    anyio.run(run)


def test_a_tool_the_upstream_stopped_advertising_is_not_sent():
    """Found by mypy: this path raised TypeError instead of UpstreamUnavailable."""
    managed = ManagedUpstream(UpstreamServer(name="mail", command=sys.executable))
    managed._client = SimpleNamespace()  # connected; the call must not reach it
    managed._tools = types.ListToolsResult(tools=[])

    async def run():
        with pytest.raises(UpstreamUnavailable) as caught:
            await managed.call_tool("gone", {})
        return caught.value.outcome_unknown

    assert anyio.run(run) is False  # nothing was sent, so the outcome is known
