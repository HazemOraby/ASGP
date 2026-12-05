"""ASGP-20: per-client ASGP sessions on one Streamable-HTTP gateway.

Two real MCP clients talk to one gateway over Streamable-HTTP; the ASGP backend runs the real
pipeline in-process, and each client's session was confirmed by a human (draft -> confirm).
"""

from pathlib import Path

import anyio
import httpx2
import mcp_types as types
import pytest
from asgp_gateway.clients import ClientGuards
from asgp_gateway.config import GatewayConfig
from asgp_gateway.gateway import ASGPGateway
from asgp_sdk import ToolGuard
from mcp import Client
from mcp.client.streamable_http import streamable_http_client
from mcp.server.mcpserver import MCPServer

from tests_support.harness import ADMIN, AGENT, USER, InProcessClient, gateway, h

SECRET = "gateway-secret"


def confirmed_session(backend) -> tuple[str, str]:
    """A session a human confirmed: (session ID, intent token)."""
    draft = backend.post(
        "/api/v1/intents/drafts",
        json={"owner": "alice", "intent": "Read my latest emails"},
        headers=h(AGENT),
    ).json()
    confirmed = backend.post(
        f"/api/v1/intents/drafts/{draft['draft_id']}/confirm", json={}, headers=h(USER)
    ).json()
    return confirmed["session"]["session_id"], confirmed["intent_token"]["token"]


def register_tools(backend) -> None:
    for tool in (
        {"name": "read_email", "category": "read", "description": "Read inbox emails"},
        {"name": "delete_email", "sensitivity": "high", "category": "delete"},
    ):
        backend.post("/api/v1/tools/register", json=tool, headers=h(ADMIN)).raise_for_status()


def upstream(calls: list[str]) -> MCPServer:
    server = MCPServer("mail")

    @server.tool()
    def read_email(limit: int = 1) -> str:
        """Read inbox emails."""
        calls.append("read_email")
        return f"{limit} email(s)"

    @server.tool()
    def delete_email(message_id: str) -> str:
        """Delete an email."""
        calls.append("delete_email")
        return "deleted"

    return server


def text(result: types.CallToolResult) -> str:
    return result.content[0].text


async def serve(backend, calls, clients: list[dict[str, str]], script):
    """Run ``script(sessions)`` with one MCP client per header set, all on one gateway."""
    api = InProcessClient(backend)
    guards = ClientGuards(
        lambda session_id, token: ToolGuard(
            api, session_id=session_id, intent_token=token, content_guard=api, max_blocks=1
        )
    )
    async with Client(upstream(calls)) as upstream_client:
        gw = ASGPGateway(None, {"mail": upstream_client}, client_guards=guards)
        await gw.discover()
        app = gw.build_http_app(bearer_token=SECRET)
        async with app.router.lifespan_context(app):
            results = await script(app, clients)
    return results, guards


async def open_client(app, headers: dict[str, str], mode: str = "auto"):
    http = httpx2.AsyncClient(
        transport=httpx2.ASGITransport(app=app),
        base_url="http://gateway.test",
        headers={"Authorization": f"Bearer {SECRET}", **headers},
    )
    transport = streamable_http_client("http://gateway.test/mcp", http_client=http)
    return http, Client(transport, mode=mode)


def headers_for(session_id: str, token: str) -> dict[str, str]:
    return {"X-ASGP-Session": session_id, "X-ASGP-Intent-Token": token}


@pytest.mark.parametrize("mode", ["auto", "legacy"])
def test_two_clients_get_separate_sessions_blocks_and_audit(tmp_path: Path, mode: str) -> None:
    calls: list[str] = []
    with gateway(tmp_path) as backend:
        register_tools(backend)
        first, second = confirmed_session(backend), confirmed_session(backend)

        async def script(app, clients):
            http_a, client_a = await open_client(app, clients[0], mode)
            http_b, client_b = await open_client(app, clients[1], mode)
            async with http_a, http_b, client_a as a, client_b as b:
                blocked = await a.call_tool("delete_email", {"message_id": "m-1"})
                terminated = await a.call_tool("read_email", {"limit": 1})
                allowed = await b.call_tool("read_email", {"limit": 2})
                return blocked, terminated, allowed

        (blocked, terminated, allowed), guards = anyio.run(
            serve, backend, calls, [headers_for(*first), headers_for(*second)], script
        )
        audit_a = backend.get(f"/api/v1/audit/{first[0]}", headers=h(USER)).json()
        audit_b = backend.get(f"/api/v1/audit/{second[0]}", headers=h(USER)).json()

    # Client A hit its block limit (max_blocks=1); client B was not affected.
    assert blocked.is_error and text(blocked).startswith("Blocked by ASGP:")
    assert terminated.is_error and text(terminated) == "Blocked by ASGP: RUN_TERMINATED"
    assert not allowed.is_error and text(allowed) == "2 email(s)"
    assert calls == ["read_email"]  # only B's call reached the upstream
    # Each call is audited under the session of the client that made it.
    assert [event["tool_name"] for event in audit_a] == ["delete_email"]
    assert [event["tool_name"] for event in audit_b] == ["read_email"]
    if mode == "legacy":
        # Both clients ended their MCP sessions (DELETE): their guards were released.
        assert len(guards) == 0
    else:
        # The 2026-07-28 protocol has no MCP sessions to end: guards go after the idle timeout.
        assert len(guards) == 2


def test_a_client_without_usable_session_data_is_blocked(tmp_path: Path) -> None:
    calls: list[str] = []
    with gateway(tmp_path) as backend:
        register_tools(backend)
        session_id, token = confirmed_session(backend)
        other_id, _ = confirmed_session(backend)
        cases = [
            {},  # no headers at all
            {"X-ASGP-Session": session_id},  # no token
            {"X-ASGP-Session": "not-a-uuid", "X-ASGP-Intent-Token": token},
            {"X-ASGP-Session": other_id, "X-ASGP-Intent-Token": token},  # someone else's token
            {"X-ASGP-Session": session_id, "X-ASGP-Intent-Token": "v1.garbage"},
        ]

        async def script(app, clients):
            results = []
            for headers in clients:
                http, client = await open_client(app, headers)
                async with http, client as mcp:
                    results.append(await mcp.call_tool("read_email", {"limit": 1}))
            return results

        results, _ = anyio.run(serve, backend, calls, cases, script)

    assert [text(result) for result in results] == [
        "Blocked by ASGP: ASGP_CLIENT_SESSION_MISSING",
        "Blocked by ASGP: INTENT_TOKEN_MISSING",
        "Blocked by ASGP: ASGP_CLIENT_SESSION_INVALID",
        "Blocked by ASGP: INTENT_TOKEN_SESSION_MISMATCH",
        "Blocked by ASGP: INTENT_TOKEN_MALFORMED",
    ]
    assert all(result.is_error for result in results)
    assert calls == []  # nothing reached the upstream


@pytest.mark.parametrize("mode", ["auto", "legacy"])
def test_a_forged_token_for_another_clients_session_cannot_end_or_borrow_it(
    tmp_path: Path, mode: str
) -> None:
    """ASGP-73: a client that knows another client's session ID and sends a forged token with it
    is blocked on its own guard; the victim's guard, token and block count are untouched."""
    calls: list[str] = []
    with gateway(tmp_path) as backend:
        register_tools(backend)
        session_id, token = confirmed_session(backend)
        forged = token.rsplit(".", 1)[0] + ".forged-signature"

        async def script(app, clients):
            http_v, victim = await open_client(app, clients[0], mode)
            http_a, attacker = await open_client(app, clients[1], mode)
            async with http_v, http_a, victim as v, attacker as a:
                before = await v.call_tool("read_email", {"limit": 1})
                attacked = await a.call_tool("read_email", {"limit": 3})
                after = await v.call_tool("read_email", {"limit": 2})
                return before, attacked, after

        (before, attacked, after), guards = anyio.run(
            serve,
            backend,
            calls,
            [headers_for(session_id, token), headers_for(session_id, forged)],
            script,
        )

    assert not before.is_error and text(before) == "1 email(s)"
    assert attacked.is_error and text(attacked).startswith("Blocked by ASGP: INTENT_TOKEN")
    # max_blocks=1: had the attacker shared the victim's guard, the victim's run would be over.
    assert not after.is_error and text(after) == "2 email(s)"
    assert calls == ["read_email", "read_email"]  # the attacker's call never reached upstream


# --- ClientGuards on its own ------------------------------------------------------------------


class FakeGuard:
    def __init__(self, session_id: str, token) -> None:
        self.session_id = session_id
        self.token = token


SID_A = "11111111-1111-4111-8111-111111111111"
SID_B = "22222222-2222-4222-8222-222222222222"


def token_for(session_id: str, marker: str = "x") -> str:
    import base64
    import json

    body = base64.urlsafe_b64encode(json.dumps({"sid": session_id}).encode()).rstrip(b"=")
    return f"v1.{body.decode()}.{marker}"


def test_one_mcp_session_cannot_switch_to_another_asgp_session() -> None:
    guards = ClientGuards(FakeGuard)
    first = guards.resolve(headers_for(SID_A, token_for(SID_A)), "mcp-1")
    assert isinstance(first, FakeGuard) and first.session_id == SID_A
    switched = guards.resolve(headers_for(SID_B, token_for(SID_B)), "mcp-1")
    assert switched == "ASGP_CLIENT_SESSION_CHANGED"
    # The same ASGP session from another MCP session shares that session's guard.
    assert guards.resolve(headers_for(SID_A, token_for(SID_A)), "mcp-2") is first


def test_a_renewed_token_is_used_without_reconnecting() -> None:
    guards = ClientGuards(FakeGuard)
    guard = guards.resolve(headers_for(SID_A, token_for(SID_A, "old")), "mcp-1")
    assert guard.token() == token_for(SID_A, "old")
    assert guards.resolve(headers_for(SID_A, token_for(SID_A, "new")), "mcp-1") is guard
    assert guard.token() == token_for(SID_A, "new")


def test_guards_are_released_on_session_end_idle_and_capacity() -> None:
    now = [0.0]
    guards = ClientGuards(FakeGuard, idle_seconds=60, max_sessions=2, clock=lambda: now[0])

    guards.resolve(headers_for(SID_A, token_for(SID_A)), "mcp-a1")
    guards.resolve(headers_for(SID_A, token_for(SID_A)), "mcp-a2")
    guards.release("mcp-a1")
    assert len(guards) == 1  # still used by mcp-a2
    guards.release("mcp-a2")
    assert len(guards) == 0

    guards.resolve(headers_for(SID_A, token_for(SID_A)), "mcp-a")
    now[0] = 61  # A has been idle longer than idle_seconds
    guards.resolve(headers_for(SID_B, token_for(SID_B)), "mcp-b")
    assert len(guards) == 1

    third = "33333333-3333-4333-8333-333333333333"
    fourth = "44444444-4444-4444-8444-444444444444"
    guards.resolve(headers_for(third, token_for(third)), None)
    guards.resolve(headers_for(fourth, token_for(fourth)), None)  # over max_sessions=2
    assert len(guards) == 2  # the least recently used (B) was released


def test_config_defaults_keep_the_shared_guard() -> None:
    config = GatewayConfig.model_validate({"upstreams": [{"name": "m", "url": "http://x/mcp"}]})
    assert config.per_client_sessions is False
    assert config.client_session_idle_seconds == 1800
    assert config.max_client_sessions == 1000


def test_cli_builds_per_client_guards_and_refuses_stdio(monkeypatch) -> None:
    from asgp_gateway.cli import build_client_guards, serve

    monkeypatch.setenv("ASGP_AGENT_KEY", AGENT)
    monkeypatch.delenv("ASGP_SESSION_ID", raising=False)  # not needed in per-client mode
    base = {"upstreams": [{"name": "m", "url": "http://127.0.0.1:9/mcp"}]}
    config = GatewayConfig.model_validate(
        {
            **base,
            "transport": "streamable-http",
            "per_client_sessions": True,
            "max_client_sessions": 7,
            "asgp": {"max_blocks": 3},
        }
    )
    guards, client = build_client_guards(config)
    try:
        guard = guards.resolve(headers_for(SID_A, token_for(SID_A)), None)
        assert isinstance(guard, ToolGuard)
        assert str(guard.session_id) == SID_A and guard.max_blocks == 3
        assert guard.verifier is client and guards.max_sessions == 7
    finally:
        anyio.run(client.aclose)

    stdio = GatewayConfig.model_validate({**base, "per_client_sessions": True})
    with pytest.raises(SystemExit, match="streamable-http"):
        anyio.run(serve, stdio)


def test_another_token_for_the_same_session_gets_its_own_guard() -> None:
    """ASGP-73: the victim's guard never sends, or is changed to, another client's token."""
    guards = ClientGuards(FakeGuard)
    victim = guards.resolve(headers_for(SID_A, token_for(SID_A, "valid")), "mcp-victim")
    attacker = guards.resolve(headers_for(SID_A, token_for(SID_A, "forged")), "mcp-attacker")
    assert attacker is not victim
    assert victim.token() == token_for(SID_A, "valid")
    # The victim's next request does not hand its token to the attacker's guard (no race).
    guards.resolve(headers_for(SID_A, token_for(SID_A, "valid")), "mcp-victim")
    assert attacker.token() == token_for(SID_A, "forged")
    # Without MCP sessions (stateless HTTP) the tokens stay apart too.
    stateless = guards.resolve(headers_for(SID_A, token_for(SID_A, "forged-2")), None)
    assert stateless is not victim and victim.token() == token_for(SID_A, "valid")


def test_oauth_clients_never_share_a_guard() -> None:
    guards = ClientGuards(FakeGuard)
    alice = guards.resolve(headers_for(SID_A, token_for(SID_A)), "mcp-1", principal="alice")
    mallory = guards.resolve(headers_for(SID_A, token_for(SID_A)), "mcp-2", principal="mallory")
    assert mallory is not alice
    # Another OAuth client cannot reuse Alice's MCP session either.
    taken = guards.resolve(headers_for(SID_A, token_for(SID_A)), "mcp-1", principal="mallory")
    assert taken == "ASGP_CLIENT_SESSION_CHANGED"
    assert guards.resolve(headers_for(SID_A, token_for(SID_A)), "mcp-1", principal="alice") is alice


def test_a_renewal_keeps_the_guard_for_every_mcp_session_of_that_client() -> None:
    guards = ClientGuards(FakeGuard)
    guard = guards.resolve(headers_for(SID_A, token_for(SID_A, "old")), "mcp-1")
    assert guards.resolve(headers_for(SID_A, token_for(SID_A, "old")), "mcp-2") is guard
    assert guards.resolve(headers_for(SID_A, token_for(SID_A, "new")), "mcp-1") is guard
    assert guards.resolve(headers_for(SID_A, token_for(SID_A, "new")), "mcp-2") is guard
    assert guard.token() == token_for(SID_A, "new") and len(guards) == 1
    guards.release("mcp-1")
    guards.release("mcp-2")
    assert len(guards) == 0


def test_the_oauth_client_is_taken_from_the_authenticated_request() -> None:
    from types import SimpleNamespace

    from asgp_gateway.gateway import _client_principal

    def request(user):
        return SimpleNamespace(scope={"user": user} if user is not None else {})

    token = SimpleNamespace(subject="user-1", client_id="app-1")
    assert _client_principal(request(SimpleNamespace(access_token=token))) == "user-1"
    no_subject = SimpleNamespace(subject=None, client_id="app-1")
    assert _client_principal(request(SimpleNamespace(access_token=no_subject))) == "app-1"
    assert _client_principal(request(None)) is None  # static bearer token: no OAuth identity
    assert _client_principal(SimpleNamespace()) is None
