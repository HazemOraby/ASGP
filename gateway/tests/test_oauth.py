"""ASGP-23: OAuth client authentication for the Streamable-HTTP gateway."""

import json
import time
from pathlib import Path
from typing import Any

import anyio
import httpx
import httpx2
import jwt
import mcp_types as types
import pydantic
import pytest
from asgp_gateway import cli
from asgp_gateway.config import GatewayConfig, OAuthSettings
from asgp_gateway.gateway import ASGPGateway
from asgp_gateway.oauth import JWTTokenVerifier
from asgp_sdk import ToolGuard
from cryptography.hazmat.primitives.asymmetric import rsa
from jwt.algorithms import RSAAlgorithm
from mcp import Client
from mcp.client.streamable_http import streamable_http_client
from mcp.server.mcpserver import MCPServer

from tests_support.harness import InProcessClient, gateway, setup_mail_session

ISSUER = "https://auth.test/realms/asgp"
RESOURCE = "http://gateway.test/mcp"
JWKS_URL = "https://auth.test/realms/asgp/certs"
SETTINGS = OAuthSettings(
    issuer=ISSUER, jwks_url=JWKS_URL, resource_url=RESOURCE, required_scopes=["mcp:tools"]
)


def keypair(kid: str) -> tuple[rsa.RSAPrivateKey, dict[str, Any]]:
    private = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    public = json.loads(RSAAlgorithm.to_jwk(private.public_key()))
    public.update(kid=kid, use="sig", alg="RS256")
    return private, public


KEY, JWK = keypair("k1")
OTHER, OTHER_JWK = keypair("k1")  # same kid, different key: a forged token


def mint(private: Any = KEY, kid: str = "k1", algorithm: str = "RS256", **claims: Any) -> str:
    now = int(time.time())
    body = {
        "iss": ISSUER,
        "aud": RESOURCE,
        "sub": "alice",
        "client_id": "desktop-host",
        "scope": "mcp:tools",
        "iat": now,
        "exp": now + 300,
    }
    body.update(claims)
    body = {name: value for name, value in body.items() if value is not None}
    return jwt.encode(body, private, algorithm=algorithm, headers={"kid": kid})


class AuthServer:
    """The authorization server's key endpoint (JWKS), with a fetch counter."""

    def __init__(self, *keys: dict[str, Any]) -> None:
        self.keys = list(keys)
        self.fetches = 0
        self.down = False

    def client(self) -> httpx.AsyncClient:
        def answer(request: httpx.Request) -> httpx.Response:
            assert str(request.url) == JWKS_URL
            self.fetches += 1
            if self.down:
                return httpx.Response(503)
            return httpx.Response(200, json={"keys": self.keys})

        return httpx.AsyncClient(transport=httpx.MockTransport(answer))


def verify(token: str, server: AuthServer | None = None, **options: Any) -> Any:
    server = server or AuthServer(JWK)
    verifier = JWTTokenVerifier(SETTINGS, http=server.client(), **options)
    return anyio.run(verifier.verify_token, token)


def test_a_valid_token_is_accepted_with_its_principal_and_scopes() -> None:
    access = verify(mint(scope="mcp:tools profile"))
    assert access is not None
    assert (access.client_id, access.subject, access.resource) == (
        "desktop-host",
        "alice",
        RESOURCE,
    )
    assert access.scopes == ["mcp:tools", "profile"]
    assert access.claims == {"iss": ISSUER}


@pytest.mark.parametrize(
    "token",
    [
        mint(exp=int(time.time()) - 120),  # expired (beyond the 30 s leeway)
        mint(nbf=int(time.time()) + 600),  # not valid yet
        mint(aud="https://other-service.test/mcp"),  # issued for another resource
        mint(iss="https://evil.test"),  # another issuer
        mint(exp=None),  # no expiry
        mint(OTHER),  # signed by a key the authorization server never published
        mint(kid="unknown"),  # no such key
        jwt.encode({"iss": ISSUER, "aud": RESOURCE, "exp": 2**31}, None, algorithm="none"),
        jwt.encode({"iss": ISSUER, "aud": RESOURCE, "exp": 2**31}, "secret", algorithm="HS256"),
        "not-a-jwt",
    ],
    ids=[
        "expired",
        "not-yet-valid",
        "wrong-audience",
        "wrong-issuer",
        "no-expiry",
        "forged",
        "unknown-key",
        "alg-none",
        "hmac",
        "garbage",
    ],
)
def test_bad_tokens_are_refused(token: str) -> None:
    assert verify(token) is None


def test_keys_are_refetched_for_a_new_key_but_not_on_every_unknown_kid() -> None:
    new_key, new_jwk = keypair("k2")
    server = AuthServer(JWK)
    now = [1000.0]
    verifier = JWTTokenVerifier(SETTINGS, http=server.client(), clock=lambda: now[0])

    async def run() -> list[Any]:
        seen = [await verifier.verify_token(mint())]  # first fetch
        server.keys.append(new_jwk)  # the authorization server rotates in a new key
        now[0] += 10
        seen.append(await verifier.verify_token(mint(new_key, kid="k2")))  # too soon: no fetch
        now[0] += 30
        seen.append(await verifier.verify_token(mint(new_key, kid="k2")))  # refetched once
        seen.append(await verifier.verify_token(mint(new_key, kid="k2")))  # cached
        return seen

    first, too_soon, rotated, cached = anyio.run(run)
    assert first is not None and too_soon is None
    assert rotated is not None and cached is not None
    assert server.fetches == 2


def test_unreachable_keys_refuse_every_token() -> None:
    server = AuthServer(JWK)
    server.down = True
    assert verify(mint(), server) is None  # fail closed


def test_settings_refuse_unsafe_key_urls_and_need_oauth_settings() -> None:
    with pytest.raises(pydantic.ValidationError, match="https"):
        OAuthSettings(issuer=ISSUER, jwks_url="http://auth.test/certs", resource_url=RESOURCE)
    OAuthSettings(issuer=ISSUER, jwks_url="http://127.0.0.1:8080/certs", resource_url=RESOURCE)
    with pytest.raises(pydantic.ValidationError, match="needs the"):
        GatewayConfig.model_validate(
            {"upstreams": [{"name": "m", "command": "x"}], "client_auth": "oauth"}
        )


def _config(**extra: Any) -> GatewayConfig:
    return GatewayConfig.model_validate(
        {
            "upstreams": [{"name": "m", "url": "http://127.0.0.1:9000/mcp"}],
            "transport": "streamable-http",
            **extra,
        }
    )


def test_cli_chooses_one_client_authentication(monkeypatch) -> None:
    monkeypatch.delenv("ASGP_GATEWAY_BEARER_TOKEN", raising=False)
    assert cli.resolve_http_auth(_config()) == {"bearer_token": None}  # static: unchanged

    oauth = _config(client_auth="oauth", oauth=SETTINGS.model_dump(), host="0.0.0.0")
    chosen = cli.resolve_http_auth(oauth)  # authenticated, so a public bind is fine
    assert isinstance(chosen["token_verifier"], JWTTokenVerifier)
    assert chosen["resource_url"] == RESOURCE and chosen["authorization_servers"] == [ISSUER]
    assert chosen["required_scopes"] == ["mcp:tools"]

    monkeypatch.setenv("ASGP_GATEWAY_BEARER_TOKEN", "shared-secret")
    with pytest.raises(SystemExit, match="one way at a time"):
        cli.resolve_http_auth(oauth)

    stdio = oauth.model_copy(update={"transport": "stdio"})
    with pytest.raises(SystemExit, match="needs transport 'streamable-http'"):
        anyio.run(cli.serve, stdio)


def test_oauth_end_to_end_with_a_real_mcp_client(tmp_path: Path) -> None:
    upstream = MCPServer("mail")

    @upstream.tool()
    def read_email(limit: int = 1) -> str:
        """Read inbox emails."""
        return f"{limit} email(s): quarterly update"

    @upstream.tool()
    def delete_email(message_id: str) -> str:
        """Delete an email."""
        return f"deleted {message_id}"

    keys = AuthServer(JWK)
    metadata_url = "http://gateway.test/.well-known/oauth-protected-resource/mcp"

    with gateway(tmp_path) as backend:
        api = InProcessClient(backend)
        guard = ToolGuard(api, session_id=setup_mail_session(backend), content_guard=api)

        async def run() -> dict[str, Any]:
            seen: dict[str, Any] = {}
            async with Client(upstream) as up:
                gw = ASGPGateway(guard, {"mail": up})
                await gw.discover()
                app = gw.build_http_app(
                    path="/mcp",
                    token_verifier=JWTTokenVerifier(SETTINGS, http=keys.client()),
                    resource_url=RESOURCE,
                    authorization_servers=[ISSUER],
                    required_scopes=["mcp:tools"],
                )
                async with app.router.lifespan_context(app):
                    raw = httpx2.AsyncClient(
                        transport=httpx2.ASGITransport(app=app), base_url="http://gateway.test"
                    )
                    async with raw:
                        for name, token in {
                            "missing": None,
                            "expired": mint(exp=int(time.time()) - 120),
                            "wrong_audience": mint(aud="https://other.test/mcp"),
                            "garbage": "not-a-jwt",
                            "no_scope": mint(scope="profile"),
                        }.items():
                            headers = {"Authorization": f"Bearer {token}"} if token else {}
                            seen[name] = await raw.post("/mcp", headers=headers, json={})
                        seen["metadata"] = await raw.get(
                            "/.well-known/oauth-protected-resource/mcp"
                        )
                        seen["hijack"] = await _reuse_session_as_another_principal(raw)

                    authorized = httpx2.AsyncClient(
                        transport=httpx2.ASGITransport(app=app),
                        base_url="http://gateway.test",
                        headers={"Authorization": f"Bearer {mint()}"},
                    )
                    async with authorized:
                        transport = streamable_http_client(RESOURCE, http_client=authorized)
                        async with Client(transport) as agent:
                            seen["tools"] = await agent.list_tools()
                            seen["allowed"] = await agent.call_tool("read_email", {"limit": 2})
                            seen["blocked"] = await agent.call_tool(
                                "delete_email", {"message_id": "m-1"}
                            )
            return seen

        seen = anyio.run(run)

    for name in ("missing", "expired", "wrong_audience", "garbage"):
        response = seen[name]
        assert response.status_code == 401, name
        assert f'resource_metadata="{metadata_url}"' in response.headers["WWW-Authenticate"]
    assert seen["no_scope"].status_code == 403
    assert "insufficient_scope" in seen["no_scope"].headers["WWW-Authenticate"]

    metadata = seen["metadata"].json()
    assert metadata["resource"] == RESOURCE and metadata["authorization_servers"] == [f"{ISSUER}"]
    assert metadata["scopes_supported"] == ["mcp:tools"]

    owner_status, intruder_status = seen["hijack"]
    assert owner_status == 200 and intruder_status in {403, 404}

    assert {tool.name for tool in seen["tools"].tools} == {"read_email", "delete_email"}
    assert not seen["allowed"].is_error and "2 email(s)" in seen["allowed"].content[0].text
    blocked = seen["blocked"]
    assert blocked.is_error and isinstance(blocked.content[0], types.TextContent)
    assert blocked.content[0].text.startswith("Blocked by ASGP")


async def _reuse_session_as_another_principal(raw: httpx2.AsyncClient) -> tuple[int, int]:
    """Alice opens an MCP session; Bob, with his own valid token, tries to use its ID."""
    accept = {"Accept": "application/json, text/event-stream", "MCP-Protocol-Version": "2025-11-25"}
    alice = {**accept, "Authorization": f"Bearer {mint(sub='alice')}"}
    bob = {**accept, "Authorization": f"Bearer {mint(sub='bob', client_id='other-host')}"}
    opened = await raw.post(
        "/mcp",
        headers=alice,
        json={
            "jsonrpc": "2.0",
            "id": 1,
            "method": "initialize",
            "params": {
                "protocolVersion": "2025-11-25",
                "capabilities": {},
                "clientInfo": {"name": "alice-host", "version": "1"},
            },
        },
    )
    session = {"Mcp-Session-Id": opened.headers["Mcp-Session-Id"]}
    listing = {"jsonrpc": "2.0", "id": 2, "method": "tools/list"}
    await raw.post(
        "/mcp",
        headers={**alice, **session},
        json={"jsonrpc": "2.0", "method": "notifications/initialized"},
    )
    owner = await raw.post("/mcp", headers={**alice, **session}, json=listing)
    intruder = await raw.post("/mcp", headers={**bob, **session}, json=listing)
    return owner.status_code, intruder.status_code
