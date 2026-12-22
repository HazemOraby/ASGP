"""``asgp-gateway --config gateway.json`` — run the MCP gateway over stdio.

Point Claude Desktop, Cursor or any MCP client at this command instead of the real MCP servers.
Secrets are read from environment variables named in the config (defaults: ``ASGP_AGENT_KEY``,
``ASGP_INTENT_TOKEN``, ``ASGP_SESSION_ID``, ``ASGP_ADMIN_KEY`` for optional registration).
``ASGP_INTENT_TOKEN_FILE`` (or ``asgp.intent_token_file``) names a file to read the intent token
from on every call instead, so an expired or stale token can be renewed without a restart.
"""

import argparse
import functools
import logging
import os
import sys
from contextlib import AsyncExitStack
from pathlib import Path
from typing import Any, NoReturn
from uuid import UUID

import anyio
from asgp_sdk.client import ASGPClient, AsyncASGPClient
from asgp_sdk.contracts import ActionRequest
from asgp_sdk.exceptions import (
    BackendIncompatible,
    IntentTokenUnavailable,
    RequestRejected,
    VerificationUnavailable,
)
from asgp_sdk.guard import ToolGuard
from asgp_sdk.tokens import IntentTokenFile, IntentTokenSource
from mcp import Client, StdioServerParameters
from mcp.server.lowlevel import NotificationOptions
from mcp.server.stdio import stdio_server

from asgp_gateway.clients import ClientGuards
from asgp_gateway.config import GatewayConfig
from asgp_gateway.gateway import READ_RESOURCE_TOOL, ASGPGateway, UpstreamUnavailable
from asgp_gateway.metadata import (
    MetadataScanOutcome,
    fingerprint,
    load_pins,
    save_pins,
)
from asgp_gateway.upstream import ManagedUpstream

logger = logging.getLogger("asgp_gateway")

LOOPBACK_HOSTS = frozenset({"127.0.0.1", "localhost", "::1"})


def resolve_http_bearer_token(config: GatewayConfig) -> str | None:
    """Return the Streamable-HTTP bearer token; refuse a non-loopback bind without one."""
    token = os.getenv(config.bearer_token_env) or None
    if token is None and config.host not in LOOPBACK_HOSTS:
        raise SystemExit(
            f"Refusing to serve MCP on {config.host} without a bearer token: "
            f"set {config.bearer_token_env} or bind to 127.0.0.1"
        )
    return token


def resolve_http_auth(config: GatewayConfig) -> dict[str, Any]:
    """``build_http_app`` arguments for the configured client authentication (ASGP-23)."""
    if config.client_auth == "static":
        return {"bearer_token": resolve_http_bearer_token(config)}
    assert config.oauth is not None  # the config requires it for "oauth"
    if os.getenv(config.bearer_token_env):
        raise SystemExit(
            f'client_auth is "oauth": unset {config.bearer_token_env} '
            "(clients authenticate one way at a time)"
        )
    from asgp_gateway.oauth import JWTTokenVerifier  # OAuth mode only (start-up time)

    return {
        "token_verifier": JWTTokenVerifier(config.oauth),
        "resource_url": config.oauth.resource_url,
        "authorization_servers": config.oauth.advertised_servers,
        "required_scopes": config.oauth.required_scopes,
    }


def resolve_intent_token_source(config: GatewayConfig) -> IntentTokenSource:
    """The token file (read on every call) if one is configured, else the environment token."""
    path = config.asgp.resolved_intent_token_file()
    if path is None:
        return os.getenv(config.asgp.intent_token_env) or None
    source = IntentTokenFile(path)
    try:
        source()  # fail at start-up, not on the first tool call, if the file is not usable
    except IntentTokenUnavailable as error:
        raise SystemExit(str(error)) from error
    if os.getenv(config.asgp.intent_token_env):
        logger.warning(
            "Both %s and an intent token file are set; using the file %s",
            config.asgp.intent_token_env,
            path,
        )
    logger.info("Reading the intent token from %s on every call", path)
    return source


def build_client(config: GatewayConfig, key_env: str, role: str) -> ASGPClient:
    """An ``ASGPClient`` with the key in ``key_env``; exits before any request if it is unset."""
    key = os.getenv(key_env)
    if not key:
        raise SystemExit(f"Set {key_env} to an ASGP {role} API key")
    return ASGPClient(
        config.asgp.base_url,
        timeout_seconds=config.asgp.timeout_seconds,
        api_key=key,
        max_retries=config.asgp.max_retries,
        max_retry_after_seconds=config.asgp.max_retry_after_seconds,
    )


def check_backend(client: ASGPClient) -> None:
    """Exit with one readable line unless ``client`` reaches a supported ASGP backend.

    Called before any upstream is started, so a gateway that cannot be governed never serves
    tools (fail closed).
    """
    try:
        info = client.check_backend()
    except BackendIncompatible as error:
        raise SystemExit(f"asgp-gateway: {error}") from None
    except RequestRejected as error:
        raise SystemExit(
            f"asgp-gateway: the ASGP backend at {client.base_url} refused the health check "
            f"(HTTP {error.status_code})"
        ) from None
    except VerificationUnavailable:
        raise SystemExit(
            f"asgp-gateway: the ASGP backend at {client.base_url} is unreachable; start it "
            "(or fix asgp.base_url) and try again"
        ) from None
    logger.info("ASGP backend %s at %s", info.version, info.base_url)


def build_async_client(config: GatewayConfig) -> AsyncASGPClient:
    """The agent's ``AsyncASGPClient`` for verification, approvals and scanning (ASGP-48).

    Async, so a waiting call holds no thread and cancelling it stops an approval wait before
    the approval is consumed. Exits before any request if the agent key is unset.
    """
    key = os.getenv(config.asgp.agent_key_env)
    if not key:
        raise SystemExit(f"Set {config.asgp.agent_key_env} to an ASGP agent API key")
    return AsyncASGPClient(
        config.asgp.base_url,
        timeout_seconds=config.asgp.timeout_seconds,
        api_key=key,
        max_retries=config.asgp.max_retries,
        max_retry_after_seconds=config.asgp.max_retry_after_seconds,
    )


def new_guard(
    config: GatewayConfig,
    client: AsyncASGPClient,
    session_id: str,
    intent_token: IntentTokenSource,
) -> ToolGuard:
    return ToolGuard(
        client,
        session_id=session_id,
        intent_token=intent_token,
        content_guard=client if config.scan_results else None,
        max_blocks=config.asgp.max_blocks,
        max_unavailable=config.asgp.max_unavailable,
        approval_timeout_seconds=config.asgp.approval_timeout_seconds,
    )


def build_guard(config: GatewayConfig, client: AsyncASGPClient | None = None) -> ToolGuard:
    """The one guard every client shares (stdio, and HTTP without ``per_client_sessions``)."""
    return new_guard(
        config,
        client if client is not None else build_async_client(config),
        config.asgp.resolved_session_id(),
        resolve_intent_token_source(config),
    )


def scan_tool_metadata(scanner: ASGPClient, text: str) -> MetadataScanOutcome:
    """Return a tri-state result so temporary scanner outages are never cached."""
    try:
        result = scanner.scan_content(text, source="mcp-tool-metadata")
    except Exception:
        return MetadataScanOutcome.UNAVAILABLE
    return MetadataScanOutcome.QUARANTINED if result.suspicious else MetadataScanOutcome.CLEAN


def build_client_guards(
    config: GatewayConfig, client: AsyncASGPClient | None = None
) -> tuple[ClientGuards, AsyncASGPClient]:
    """Per-client mode (ASGP-20): one shared ASGP client, one guard per client session."""
    shared = client if client is not None else build_async_client(config)
    guards = ClientGuards(
        lambda session_id, token: new_guard(config, shared, session_id, token),
        idle_seconds=config.client_session_idle_seconds,
        max_sessions=config.max_client_sessions,
    )
    return guards, shared


def registered_tool_names(client: ASGPClient) -> list[str]:
    """Names of the tools registered in ASGP, read with the agent key (SDK retries apply)."""
    return client.list_tool_names()


def register_tools(
    config: GatewayConfig, gateway: ASGPGateway, admin: ASGPClient | None = None
) -> list[str]:
    """Register configured tools in ASGP (admin key). Unlisted tools stay unregistered → BLOCK."""
    if admin is None:
        with build_client(config, config.asgp.admin_key_env, "admin") as owned:
            return register_tools(config, gateway, owned)
    registered: list[str] = []
    pins = load_pins(gateway.lock_file) if gateway.lock_file else {}
    for exposed, route in gateway.routes.items():
        if gateway.hidden_reasons.get(exposed) in {
            "TOOL_METADATA_QUARANTINED",
            "TOOL_METADATA_UNAVAILABLE",
        }:
            continue
        policy = config.tools.get(exposed)
        if policy is None:
            continue
        body: dict[str, Any] = {
            "name": exposed,
            "description": (policy.description or route.tool.description or "")[:500],
            "sensitivity": policy.sensitivity,
            "category": policy.category,
        }
        if policy.path_parameters is not None:
            body["path_parameters"] = policy.path_parameters
        if policy.destination_parameters is not None:
            body["destination_parameters"] = policy.destination_parameters
        admin.register_tool(body)
        registered.append(exposed)
        if gateway.lock_file:
            pins[exposed] = fingerprint(route.tool.model_copy(update={"name": route.original_name}))
            save_pins(gateway.lock_file, pins)
    read = config.tools.get(READ_RESOURCE_TOOL)
    if read is not None and READ_RESOURCE_TOOL not in gateway.routes:
        # Resource reads are checked as this tool (ASGP-35); it has no upstream definition.
        body = {
            "name": READ_RESOURCE_TOOL,
            "description": read.description or "Read an MCP resource from an upstream server",
            "sensitivity": read.sensitivity,
            "category": read.category,
        }
        if read.path_parameters is not None:
            body["path_parameters"] = read.path_parameters
        admin.register_tool(body)
        registered.append(READ_RESOURCE_TOOL)
    return registered


async def serve(config: GatewayConfig) -> None:
    if config.per_client_sessions and config.transport != "streamable-http":
        raise SystemExit("per_client_sessions needs transport 'streamable-http'")
    if config.client_auth == "oauth" and config.transport != "streamable-http":
        raise SystemExit("client_auth 'oauth' needs transport 'streamable-http'")
    # Checked before anything starts: a misconfigured client authentication never serves.
    http_auth = resolve_http_auth(config) if config.transport == "streamable-http" else {}
    agent = build_client(config, config.asgp.agent_key_env, "agent")
    verifier = build_async_client(config)
    client_guards: ClientGuards | None = None
    guard: ToolGuard | None = None
    if config.per_client_sessions:
        client_guards, _ = build_client_guards(config, verifier)
    else:
        guard = build_guard(config, verifier)
    check_backend(agent)  # before any upstream starts: never serve tools without ASGP
    async with AsyncExitStack() as stack:
        stack.callback(agent.close)
        stack.push_async_callback(verifier.aclose)
        upstreams: dict[str, ManagedUpstream] = {}
        for upstream in config.upstreams:
            managed = ManagedUpstream(upstream)
            stack.push_async_callback(managed.aclose)
            upstreams[upstream.name] = managed
        gateway = ASGPGateway(
            guard,
            upstreams,
            scan_results=config.scan_results,
            registered_tools=(
                (lambda: registered_tool_names(agent)) if config.expose == "registered" else None
            ),
            refresh_seconds=config.tools_refresh_seconds,
            metadata_scan=lambda text: scan_tool_metadata(agent, text),
            lock_file=Path(config.tool_lock_file) if config.tool_lock_file else None,
            approval_poll_seconds=config.asgp.approval_poll_seconds,
            max_unavailable_polls=config.asgp.approval_max_unavailable_polls,
            client_guards=client_guards,
        )
        for name, managed in upstreams.items():  # an upstream tool change reaches the clients
            managed.tools_changed = functools.partial(gateway.upstream_tools_changed, name)
        if config.transport == "streamable-http":
            await start_up(config, gateway, upstreams)
            import uvicorn  # only the HTTP transport needs it (start-up time, ASGP-60)

            app = gateway.build_http_app(path=config.path, **http_auth)
            server_config = uvicorn.Config(
                app,
                host=config.host,
                port=config.port,
                log_level=logging.getLevelName(logger.getEffectiveLevel()).lower(),
            )
            await uvicorn.Server(server_config).serve()
            return
        # stdio: answer the host's initialize at once and finish starting in the background.
        # Hosts that wait a fixed time for MCP servers (headless Claude Code: 5 s) would
        # otherwise give up while a slow upstream (npx) starts. Every request waits for
        # start-up, so no tool is listed or called before its checks have passed (ASGP-60).
        gateway.starting()
        server = gateway.build_server()
        read_stream, write_stream = await stack.enter_async_context(stdio_server())
        # The advertised tools can change: with the registry and with upstream tool changes.
        options = server.create_initialization_options(NotificationOptions(tools_changed=True))
        async with anyio.create_task_group() as tasks:
            finished = anyio.Event()
            started = anyio.Event()

            async def answer_requests() -> None:
                try:
                    await server.run(read_stream, write_stream, options)
                finally:
                    finished.set()
                    if not started.is_set():
                        tasks.cancel_scope.cancel()  # the host has gone: stop starting up

            tasks.start_soon(answer_requests)
            # Upstreams are opened here, in this task, which also closes them (anyio requires it).
            await start_up(config, gateway, upstreams)
            started.set()
            await finished.wait()
            # Close them before the task group exits: their cancel scopes were entered inside the
            # group's, so they must exit first. Closing them later, from the exit stack, raised
            # "Attempted to exit a cancel scope that isn't the current task's current cancel
            # scope" on every normal disconnect (ASGP-101). Nothing cancels this task once
            # start-up is done, so the close runs to the end.
            for managed in upstreams.values():
                await managed.aclose()


async def start_up(
    config: GatewayConfig, gateway: ASGPGateway, upstreams: dict[str, ManagedUpstream]
) -> None:
    """Start the upstreams, discover and check their tools, read the registry.

    Requests wait until this has finished. If it fails, nothing is advertised (fail closed).
    """
    try:
        # One after another, in this task: an upstream connection must be closed by the task
        # that opened it.
        for managed in upstreams.values():
            try:
                await managed.start()
            except UpstreamUnavailable:
                pass  # keep serving healthy upstreams; retry this one on tools/list
        routes = await gateway.discover()
        logger.info("Fronting %d tools from %d upstream servers", len(routes), len(upstreams))
        if config.register_tools:
            logger.info("Registered in ASGP: %s", register_tools(config, gateway))
        await gateway.refresh_registered(force=True)
        if config.expose == "registered":
            logger.info("Advertising %d registered tool(s)", len(gateway.visible_names()))
    except Exception:
        logger.exception("Start-up failed: no tools are advertised")
        gateway.routes = {}
    finally:
        gateway.started()


class _DiscoveryOnly:
    """Verifier for ``asgp-gateway register``, which only discovers tools and calls none.

    Any call made through it would be refused, so ``ToolGuard`` blocks it (fail closed).
    """

    def verify(self, request: ActionRequest) -> NoReturn:
        raise RuntimeError("asgp-gateway register does not call tools")


async def register(config: GatewayConfig) -> list[str]:
    """Discover and register configured tools without creating an agent session."""
    admin = build_client(config, config.asgp.admin_key_env, "admin")
    async with AsyncExitStack() as stack:
        stack.callback(admin.close)
        check_backend(admin)
        upstreams: dict[str, Any] = {}
        for upstream in config.upstreams:
            target: Any = upstream.url
            if upstream.command is not None:
                target = StdioServerParameters(
                    command=upstream.command,
                    args=upstream.args,
                    env={**os.environ, **upstream.env} if upstream.env else None,
                )
            upstreams[upstream.name] = await stack.enter_async_context(Client(target))
        discovery_only = ToolGuard(_DiscoveryOnly(), session_id=UUID(int=0))
        gateway = ASGPGateway(
            discovery_only,
            upstreams,
            scan_results=config.scan_results,
            # Scanned before registration too, so a poisoned tool is never registered or pinned.
            metadata_scan=lambda text: scan_tool_metadata(admin, text),
            lock_file=Path(config.tool_lock_file) if config.tool_lock_file else None,
        )
        await gateway.discover()
        return register_tools(config, gateway, admin)


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description="ASGP MCP gateway (stdio or streamable-http)")
    parser.add_argument(
        "action",
        nargs="?",
        choices=("register",),
        help="Register tools before drafting an intent",
    )
    parser.add_argument("--config", required=True, help="Path to gateway JSON config")
    parser.add_argument(
        "--transport",
        choices=("stdio", "streamable-http"),
        default=None,
        help="Override transport from config",
    )
    parser.add_argument("--host", default=None, help="Bind host for streamable-http")
    parser.add_argument("--port", type=int, default=None, help="Bind port for streamable-http")
    parser.add_argument("--path", default=None, help="Mount path for streamable-http (e.g. /mcp)")
    parser.add_argument("--log-level", default="WARNING")
    args = parser.parse_args(argv)
    # stdout carries the MCP protocol in stdio mode; logs go to stderr.
    logging.basicConfig(stream=sys.stderr, level=args.log_level.upper())
    config = GatewayConfig.load(args.config)
    if config.tool_lock_file is None:
        config = config.model_copy(
            update={"tool_lock_file": str(Path(args.config).resolve()) + ".lock.json"}
        )
    updates: dict[str, Any] = {}
    if args.transport is not None:
        updates["transport"] = args.transport
    if args.host is not None:
        updates["host"] = args.host
    if args.port is not None:
        updates["port"] = args.port
    if args.path is not None:
        updates["path"] = args.path
    if updates:
        config = config.model_copy(update=updates)
    if args.action == "register":
        registered = anyio.run(register, config)
        print(f"Registered {len(registered)} tool(s): {', '.join(registered)}")
        return
    if config.transport == "streamable-http":
        resolve_http_bearer_token(config)  # fail fast, before connecting upstreams
    anyio.run(serve, config)


if __name__ == "__main__":  # pragma: no cover
    main()
