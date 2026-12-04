"""ASGP-29: the gateway advertises only tools registered in ASGP (``expose: "registered"``)."""

from pathlib import Path
from typing import Any

import anyio
import httpx
import mcp_types as types
from asgp_gateway import cli
from asgp_gateway.config import GatewayConfig
from asgp_gateway.gateway import ASGPGateway
from asgp_sdk import ToolGuard
from mcp import Client
from test_gateway import Upstream

from tests_support.harness import ADMIN, AGENT, USER, InProcessClient, gateway, h


class FakeClock:
    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now


def _register(client, *tools: dict[str, Any]) -> None:
    for tool in tools:
        client.post("/api/v1/tools/register", json=tool, headers=h(ADMIN)).raise_for_status()


def _session(client) -> str:
    _register(
        client,
        {"name": "read_email", "category": "read"},
        {"name": "send_email", "sensitivity": "high", "category": "external"},
    )
    return client.post(
        "/api/v1/sessions",
        json={
            "intent": "Read my email and reply to the reviewer",
            "allowed_tools": ["read_email", "send_email"],
            "allowed_destinations": ["reviewer@example.test"],
        },
        headers=h(USER),
    ).json()["session_id"]


def _registry(client):
    """The gateway's registry source, through the real API with the agent key."""
    return lambda: [tool["name"] for tool in client.get("/api/v1/tools", headers=h(AGENT)).json()]


def _text(result: types.CallToolResult) -> str:
    return result.content[0].text


def test_only_registered_tools_are_advertised_and_hidden_ones_stay_blocked(
    tmp_path: Path,
) -> None:
    upstream = Upstream()  # read_email, fetch_page, send_email, delete_email, crash
    with gateway(tmp_path) as client:
        api = InProcessClient(client)
        guard = ToolGuard(api, session_id=_session(client))

        async def run():
            async with Client(upstream.server) as up:
                gw = ASGPGateway(guard, {"mail": up}, registered_tools=_registry(client))
                await gw.discover()
                async with Client(gw.build_server()) as agent:
                    listed = await agent.list_tools()
                    read = await agent.call_tool("read_email", {"limit": 1})
                    hidden = await agent.call_tool("delete_email", {"message_id": "m-1"})
            return listed, read, hidden

        listed, read, hidden = anyio.run(run)

    assert {tool.name for tool in listed.tools} == {"read_email", "send_email"}
    assert not read.is_error
    # Calling a hidden tool anyway is still verified by ASGP and blocked (fail closed).
    assert hidden.is_error and "UNREGISTERED_TOOL" in _text(hidden)
    assert upstream.calls == ["read_email"]


def test_newly_registered_tools_appear_and_clients_are_notified(tmp_path: Path) -> None:
    upstream = Upstream()
    clock = FakeClock()
    events: list[str] = []

    with gateway(tmp_path) as client:
        api = InProcessClient(client)
        guard = ToolGuard(api, session_id=_session(client))

        async def run():
            async with Client(upstream.server) as up:
                gw = ASGPGateway(
                    guard,
                    {"mail": up},
                    registered_tools=_registry(client),
                    refresh_seconds=30,
                    clock=clock,
                )
                await gw.discover()
                async with Client(gw.build_server()) as agent:
                    async with agent.listen(tools_list_changed=True) as subscription:

                        async def collect() -> None:
                            async for event in subscription:
                                events.append(type(event).__name__)

                        async with anyio.create_task_group() as tasks:
                            tasks.start_soon(collect)
                            before = {t.name for t in (await agent.list_tools()).tools}
                            _register(client, {"name": "fetch_page", "category": "read"})
                            clock.now += 10  # not due yet: the cached list is kept
                            cached = {t.name for t in (await agent.list_tools()).tools}
                            clock.now += 30  # due: the next call refreshes and notifies
                            await agent.call_tool("read_email", {"limit": 1})
                            with anyio.fail_after(5):
                                while not events:
                                    await anyio.sleep(0.01)
                            after = {t.name for t in (await agent.list_tools()).tools}
                            tasks.cancel_scope.cancel()
            return before, cached, after

        before, cached, after = anyio.run(run)

    assert before == cached == {"read_email", "send_email"}
    assert after == {"read_email", "send_email", "fetch_page"}
    assert events == ["ToolsListChanged"]


def test_unreadable_registry_advertises_nothing_and_still_verifies_calls(tmp_path: Path) -> None:
    upstream = Upstream()

    def broken() -> list[str]:
        raise httpx.ConnectError("ASGP down")

    with gateway(tmp_path) as client:
        api = InProcessClient(client)
        guard = ToolGuard(api, session_id=_session(client))

        async def run():
            async with Client(upstream.server) as up:
                gw = ASGPGateway(guard, {"mail": up}, registered_tools=broken)
                await gw.discover()
                async with Client(gw.build_server()) as agent:
                    listed = await agent.list_tools()
                    read = await agent.call_tool("read_email", {"limit": 1})
            return listed, read

        listed, read = anyio.run(run)

    assert listed.tools == []
    # The registry is only for advertising; ASGP still decides every call.
    assert not read.is_error and upstream.calls == ["read_email"]


def test_expose_all_keeps_every_upstream_tool(tmp_path: Path) -> None:
    upstream = Upstream()
    with gateway(tmp_path) as client:
        guard = ToolGuard(InProcessClient(client), session_id=_session(client))

        async def run():
            async with Client(upstream.server) as up:
                gw = ASGPGateway(guard, {"mail": up})  # no registry source = expose "all"
                await gw.discover()
                return await gw.list_tools()

        listed = anyio.run(run)
    assert {t.name for t in listed.tools} == {
        "read_email",
        "fetch_page",
        "send_email",
        "delete_email",
        "crash",
    }


def test_config_defaults_and_registry_lookup_uses_the_agent_key(
    tmp_path: Path, monkeypatch
) -> None:
    config = GatewayConfig.model_validate(
        {"asgp": {"base_url": "http://asgp.test"}, "upstreams": [{"name": "m", "url": "http://u"}]}
    )
    assert config.expose == "registered" and config.tools_refresh_seconds == 30
    assert GatewayConfig.model_validate({**config.model_dump(), "expose": "all"}).expose == "all"

    with gateway(tmp_path) as client:
        _register(client, {"name": "read_email", "category": "read"})
        seen: list[str | None] = []
        original = client.request

        def recording(method, url, **kwargs):
            seen.append(kwargs.get("headers", {}).get("X-ASGP-Key"))
            return original(method, url, **kwargs)

        monkeypatch.setattr(client, "request", recording)
        monkeypatch.setenv("ASGP_AGENT_KEY", AGENT)
        monkeypatch.setenv("ASGP_SESSION_ID", "00000000-0000-0000-0000-000000000004")
        agent = cli.build_client(config, config.asgp.agent_key_env, "agent")
        agent._http = client  # the in-process backend
        assert cli.registered_tool_names(agent) == ["read_email"]
    assert seen == [AGENT]


def test_older_protocol_clients_get_the_notification_in_session(tmp_path: Path) -> None:
    upstream = Upstream()
    clock = FakeClock()
    notifications: list[str] = []

    async def on_message(message: Any) -> None:
        if isinstance(message, types.ToolListChangedNotification):
            notifications.append(message.method)

    with gateway(tmp_path) as client:
        guard = ToolGuard(InProcessClient(client), session_id=_session(client))

        async def run():
            async with Client(upstream.server) as up:
                gw = ASGPGateway(
                    guard, {"mail": up}, registered_tools=_registry(client), clock=clock
                )
                await gw.discover()
                server = gw.build_server()
                async with Client(server, mode="legacy", message_handler=on_message) as agent:
                    await agent.list_tools()
                    _register(client, {"name": "fetch_page", "category": "read"})
                    clock.now += 60
                    await agent.call_tool("read_email", {"limit": 1})
                    with anyio.fail_after(5):
                        while not notifications:
                            await anyio.sleep(0.01)

        anyio.run(run)
    assert notifications == ["notifications/tools/list_changed"]
