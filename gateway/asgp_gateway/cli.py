"""``asgp-gateway --config gateway.json`` — run the MCP gateway over stdio.

Point Claude Desktop, Cursor or any MCP client at this command instead of the real MCP servers.
Secrets are read from environment variables named in the config (defaults: ``ASGP_AGENT_KEY``,
``ASGP_INTENT_TOKEN``, ``ASGP_SESSION_ID``, ``ASGP_ADMIN_KEY`` for optional registration).
"""

import argparse
import logging
import os
import sys
from contextlib import AsyncExitStack
from pathlib import Path
from typing import Any

import anyio
import httpx
import uvicorn
from asgp_sdk.client import ASGPClient
from asgp_sdk.guard import ToolGuard
from mcp import Client, StdioServerParameters
from mcp.server.lowlevel import NotificationOptions
from mcp.server.stdio import stdio_server

from asgp_gateway.config import GatewayConfig
from asgp_gateway.gateway import ASGPGateway, UpstreamUnavailable
from asgp_gateway.metadata import fingerprint, load_pins, save_pins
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


def build_guard(config: GatewayConfig) -> ToolGuard:
    agent_key = os.getenv(config.asgp.agent_key_env)
    if not agent_key:
        raise SystemExit(f"Set {config.asgp.agent_key_env} to an ASGP agent API key")
    client = ASGPClient(
        config.asgp.base_url,
        timeout_seconds=config.asgp.timeout_seconds,
        api_key=agent_key,
        intent_token=os.getenv(config.asgp.intent_token_env) or None,
    )
    return ToolGuard(
        client,
        session_id=config.asgp.resolved_session_id(),
        intent_token=client.intent_token,
        content_guard=client if config.scan_results else None,
        max_blocks=config.asgp.max_blocks,
        approval_timeout_seconds=config.asgp.approval_timeout_seconds,
    )


def registered_tool_names(config: GatewayConfig) -> list[str]:
    """Names of the tools registered in ASGP (``GET /api/v1/tools`` with the agent key)."""
    response = httpx.get(
        f"{config.asgp.base_url.rstrip('/')}/api/v1/tools",
        headers={"X-ASGP-Key": os.getenv(config.asgp.agent_key_env) or ""},
        timeout=config.asgp.timeout_seconds,
    )
    response.raise_for_status()
    return [str(tool["name"]) for tool in response.json()]


def scan_tool_text(config: GatewayConfig, text: str, *, admin: bool = False) -> bool:
    """Check untrusted metadata with ASGP; scanner failures fail closed."""
    key_env = config.asgp.admin_key_env if admin else config.asgp.agent_key_env
    try:
        response = httpx.post(
            f"{config.asgp.base_url.rstrip('/')}/api/v1/content/scan",
            json={"content": text},
            headers={"X-ASGP-Key": os.getenv(key_env) or ""},
            timeout=config.asgp.timeout_seconds,
        )
        response.raise_for_status()
        return response.json().get("suspicious") is False
    except (httpx.HTTPError, ValueError):
        logger.warning("Tool metadata scan unavailable; withholding tool")
        return False


def register_tools(config: GatewayConfig, gateway: ASGPGateway) -> list[str]:
    """Register configured tools in ASGP (admin key). Unlisted tools stay unregistered → BLOCK."""
    admin_key = os.getenv(config.asgp.admin_key_env)
    if not admin_key:
        raise SystemExit(f"register_tools needs {config.asgp.admin_key_env}")
    registered: list[str] = []
    pins = load_pins(gateway.lock_file) if gateway.lock_file else {}
    for exposed, route in gateway.routes.items():
        if gateway.hidden_reasons.get(exposed) == "TOOL_METADATA_QUARANTINED":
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
        response = httpx.post(
            f"{config.asgp.base_url.rstrip('/')}/api/v1/tools/register",
            json=body,
            headers={"X-ASGP-Key": admin_key},
            timeout=config.asgp.timeout_seconds,
        )
        response.raise_for_status()
        registered.append(exposed)
        if gateway.lock_file:
            pins[exposed] = fingerprint(route.tool.model_copy(update={"name": route.original_name}))
            save_pins(gateway.lock_file, pins)
    return registered


async def serve(config: GatewayConfig) -> None:
    guard = build_guard(config)
    async with AsyncExitStack() as stack:
        upstreams: dict[str, ManagedUpstream] = {}
        for upstream in config.upstreams:
            managed = ManagedUpstream(upstream)
            stack.push_async_callback(managed.aclose)
            upstreams[upstream.name] = managed
            try:
                await managed.start()
            except UpstreamUnavailable:
                pass  # keep serving healthy upstreams; retry this one on tools/list
        gateway = ASGPGateway(
            guard,
            upstreams,
            scan_results=config.scan_results,
            registered_tools=(
                (lambda: registered_tool_names(config)) if config.expose == "registered" else None
            ),
            refresh_seconds=config.tools_refresh_seconds,
            metadata_scan=lambda text: scan_tool_text(config, text),
            lock_file=Path(config.tool_lock_file) if config.tool_lock_file else None,
        )
        routes = await gateway.discover()
        logger.info("Fronting %d tools from %d upstream servers", len(routes), len(upstreams))
        if config.register_tools:
            logger.info("Registered in ASGP: %s", register_tools(config, gateway))
        await gateway.refresh_registered(force=True)
        if config.expose == "registered":
            logger.info("Advertising %d registered tool(s)", len(gateway.visible_names()))
        if config.transport == "streamable-http":
            app = gateway.build_http_app(
                path=config.path,
                bearer_token=resolve_http_bearer_token(config),
            )
            server_config = uvicorn.Config(
                app,
                host=config.host,
                port=config.port,
                log_level=logging.getLevelName(logger.getEffectiveLevel()).lower(),
            )
            await uvicorn.Server(server_config).serve()
            return
        server = gateway.build_server()
        read_stream, write_stream = await stack.enter_async_context(stdio_server())
        options = server.create_initialization_options(
            NotificationOptions(tools_changed=config.expose == "registered")
        )
        await server.run(read_stream, write_stream, options)


async def register(config: GatewayConfig) -> list[str]:
    """Discover and register configured tools without creating an agent session."""
    if not os.getenv(config.asgp.admin_key_env):
        raise SystemExit(f"asgp-gateway register needs {config.asgp.admin_key_env}")
    async with AsyncExitStack() as stack:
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
        gateway = ASGPGateway(
            None,
            upstreams,
            scan_results=config.scan_results,
            metadata_scan=lambda text: scan_tool_text(config, text, admin=True),
            lock_file=Path(config.tool_lock_file) if config.tool_lock_file else None,
        )
        await gateway.discover()
        return register_tools(config, gateway)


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
