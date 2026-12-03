"""ASGP-28: the gateway reads the intent token from a file, so the owner renews it with no restart.

A real MCP client calls a real (in-memory) upstream through one gateway instance against the real
ASGP pipeline. The token goes stale when the user changes the intent; replacing the token file
with the owner's re-issued token restores ALLOW on the same, still-running gateway.
"""

import json
import os
from pathlib import Path

import anyio
import pytest
from asgp_gateway.cli import build_guard, resolve_intent_token_source
from asgp_gateway.config import GatewayConfig
from asgp_gateway.gateway import ASGPGateway
from asgp_sdk import IntentTokenFile, ToolGuard
from mcp import Client
from mcp.server.mcpserver import MCPServer

from tests_support.harness import ADMIN, AGENT, USER, InProcessClient, gateway, h


def confirmed_session(client) -> tuple[str, str]:
    client.post(
        "/api/v1/tools/register", json={"name": "read_email", "category": "read"}, headers=h(ADMIN)
    ).raise_for_status()
    draft = client.post(
        "/api/v1/intents/drafts",
        json={"owner": "alice", "intent": "Read my emails"},
        headers=h(AGENT),
    ).json()
    body = client.post(
        f"/api/v1/intents/drafts/{draft['draft_id']}/confirm",
        json={"allowed_tools": ["read_email"]},
        headers=h(USER),
    ).json()
    return body["session"]["session_id"], body["intent_token"]["token"]


def replace_atomically(path: Path, token: str) -> None:
    temporary = path.with_suffix(".new")
    temporary.write_text(token, encoding="utf-8")
    os.replace(temporary, path)


def test_replacing_the_token_file_restores_allow_without_restarting(tmp_path: Path) -> None:
    calls: list[str] = []
    upstream = MCPServer("mail")

    @upstream.tool()
    def read_email(limit: int = 1) -> str:
        """Read inbox emails."""
        calls.append("read_email")
        return f"{limit} email(s)"

    token_file = tmp_path / "intent-token"
    with gateway(tmp_path) as client:
        session_id, token = confirmed_session(client)
        token_file.write_text(token, encoding="utf-8")
        guard = ToolGuard(
            InProcessClient(client),
            session_id=session_id,
            intent_token=IntentTokenFile(token_file),
            max_blocks=1,
        )

        def change_intent() -> None:
            client.put(
                f"/api/v1/sessions/{session_id}/intent",
                json={
                    "intent": "Read my emails again",
                    "allowed_tools": ["read_email"],
                    "expected_current_version": 1,
                },
                headers=h(USER),
            ).raise_for_status()

        def renew() -> None:
            response = client.post(f"/api/v1/intents/sessions/{session_id}/token", headers=h(USER))
            response.raise_for_status()
            replace_atomically(token_file, response.json()["token"])

        async def scenario():
            async with Client(upstream) as up:
                gw = ASGPGateway(guard, {"mail": up})
                await gw.discover()
                async with Client(gw.build_server()) as agent:
                    first = await agent.call_tool("read_email", {"limit": 1})
                    await anyio.to_thread.run_sync(change_intent)
                    stale = [await agent.call_tool("read_email", {"limit": 2}) for _ in range(3)]
                    await anyio.to_thread.run_sync(renew)
                    renewed = await agent.call_tool("read_email", {"limit": 3})
            return first, stale, renewed

        first, stale, renewed = anyio.run(scenario)

    assert not first.is_error
    for result in stale:
        assert result.is_error
        assert result.content[0].text.startswith("Blocked by ASGP: INTENT_TOKEN_STALE. ")
        assert "issue a new intent token" in result.content[0].text
    assert not renewed.is_error and renewed.content[0].text == "3 email(s)"
    assert calls == ["read_email", "read_email"]  # the stale calls never reached the upstream
    assert guard.blocks == 0 and not guard.terminated  # three token blocks, max_blocks=1


def config_with(tmp_path: Path, **asgp) -> GatewayConfig:
    return GatewayConfig.model_validate(
        {
            "asgp": {"session_id": "00000000-0000-0000-0000-000000000001", **asgp},
            "upstreams": [{"name": "mail", "command": "python"}],
        }
    )


def test_build_guard_uses_the_token_file_and_prefers_it_over_the_variable(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    token_file = tmp_path / "token"
    token_file.write_text("v1.from-file.sig\n", encoding="utf-8")
    monkeypatch.setenv("ASGP_AGENT_KEY", AGENT)
    monkeypatch.setenv("ASGP_INTENT_TOKEN", "v1.from-env.sig")

    from_config = build_guard(config_with(tmp_path, intent_token_file=str(token_file)))
    assert isinstance(from_config.intent_token, IntentTokenFile)
    assert from_config.intent_token() == "v1.from-file.sig"

    monkeypatch.setenv("ASGP_INTENT_TOKEN_FILE", str(token_file))
    from_env = resolve_intent_token_source(config_with(tmp_path))
    assert isinstance(from_env, IntentTokenFile) and from_env.path == token_file

    monkeypatch.delenv("ASGP_INTENT_TOKEN_FILE")
    assert resolve_intent_token_source(config_with(tmp_path)) == "v1.from-env.sig"


@pytest.mark.parametrize("content", [None, ""])
def test_gateway_refuses_to_start_with_an_unusable_token_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, content
) -> None:
    token_file = tmp_path / "token"
    if content is not None:
        token_file.write_text(content, encoding="utf-8")
    monkeypatch.setenv("ASGP_AGENT_KEY", AGENT)
    with pytest.raises(SystemExit, match="intent token file"):
        build_guard(config_with(tmp_path, intent_token_file=str(token_file)))


def test_example_config_still_loads() -> None:
    example = Path(__file__).resolve().parents[1] / "example.gateway.json"
    config = GatewayConfig.model_validate(json.loads(example.read_text(encoding="utf-8")))
    assert config.asgp.intent_token_file is None
