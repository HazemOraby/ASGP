"""Reconnectable MCP upstream with environment-backed HTTP authorization.

Requests an upstream sends back to the client are refused (ASGP-42):

- **sampling** (ask the host's LLM), **elicitation** (ask the user) and **roots** (which folders
  the client exposes) would let an upstream reach the model or the user without going through
  ASGP, and a sampling answer is untrusted content. The gateway sets no handler for them, so it
  advertises none of these capabilities and answers each request with ``INVALID_REQUEST``,
  whether it arrives as its own request (protocol 2025-11-25 and older) or inside an
  ``InputRequiredResult`` (2026-07-28). A connection that would advertise any of them is refused.
- **log messages** go to the gateway log (``asgp_gateway.upstream``), never to the model.

When an upstream changes its tools (``notifications/tools/list_changed`` on older protocol
versions, a ``subscriptions/listen`` event on 2026-07-28), its tool list is read again and
``tools_changed`` is called, so the gateway can check the new definitions and tell its clients
(ASGP-35).
"""

import asyncio
import json
import logging
import os
import time
from collections.abc import Awaitable, Callable
from contextlib import AsyncExitStack
from typing import Any, TypeVar, cast

import anyio
import httpx2
import mcp_types as types
from mcp import Client, MCPError, StdioServerParameters
from mcp.client.session import ProgressFnT
from mcp.client.streamable_http import streamable_http_client
from mcp.client.subscriptions import ListenNotSupportedError

from asgp_gateway.config import UpstreamServer
from asgp_gateway.gateway import ReportProgress, UpstreamUnavailable

logger = logging.getLogger(__name__)

T = TypeVar("T")

REFUSED_CLIENT_CAPABILITIES = ("sampling", "elicitation", "roots")
"""Client capabilities the gateway never offers to an upstream."""

UPSTREAM_LOG_LEVEL: types.LoggingLevel = "info"
"""Lowest upstream log level asked for (2026-07-28 servers only send what the client asks for)."""

_LOG_LEVELS = {
    "debug": logging.DEBUG,
    "info": logging.INFO,
    "notice": logging.INFO,
    "warning": logging.WARNING,
    "error": logging.ERROR,
    "critical": logging.CRITICAL,
    "alert": logging.CRITICAL,
    "emergency": logging.CRITICAL,
}
_MAX_LOG_CHARS = 2_000
_REFUSAL_MESSAGES = {
    "Sampling not supported": "sampling",
    "Elicitation not supported": "elicitation",
    "List roots not supported": "roots",
}


def upstream_client_options(name: str) -> dict[str, Any]:
    """Keyword arguments for the ``mcp.Client`` connected to upstream ``name``.

    There is deliberately no ``sampling_callback``, ``elicitation_callback`` or
    ``list_roots_callback``: mcp then advertises none of these capabilities and refuses every
    such request. Passing a handler, even one that refuses, would advertise the capability.
    """

    async def log_upstream(params: types.LoggingMessageNotificationParams) -> None:
        data = params.data if isinstance(params.data, str) else json.dumps(params.data, default=str)
        if len(data) > _MAX_LOG_CHARS:
            data = data[:_MAX_LOG_CHARS] + "..."
        source = f"{name}/{params.logger}" if params.logger else name
        logger.log(_LOG_LEVELS.get(params.level, logging.INFO), "Upstream %s: %s", source, data)

    return {"logging_callback": log_upstream, "log_level": UPSTREAM_LOG_LEVEL}


def check_refused_capabilities(client: Client, name: str) -> None:
    """Refuse a connection that would offer sampling, elicitation or roots to the upstream.

    mcp has no public view of what the client advertises, so this reads its private
    ``_build_capabilities``. If a future mcp drops it, the check is skipped with a warning; the
    gateway tests (which look from the upstream's side) still pin the behaviour.
    """
    build = getattr(client.session, "_build_capabilities", None)
    if build is None:
        logger.warning("Cannot check which capabilities upstream %s is offered", name)
        return
    advertised = build(client.protocol_version)
    offered = [cap for cap in REFUSED_CLIENT_CAPABILITIES if getattr(advertised, cap, None)]
    if offered:
        raise RuntimeError(f"Upstream {name} would be offered {', '.join(offered)}; refusing")


def _transport_failed(error: Exception) -> bool:
    if isinstance(error, BaseExceptionGroup):
        return any(
            _transport_failed(item) for item in error.exceptions if isinstance(item, Exception)
        )
    if isinstance(error, MCPError):
        return error.code == -32000 and error.message == "Connection closed"
    return isinstance(
        error,
        (
            anyio.BrokenResourceError,
            anyio.ClosedResourceError,
            anyio.EndOfStream,
            httpx2.TransportError,
            ConnectionError,
            OSError,
            EOFError,
        ),
    )


class ManagedUpstream:
    def __init__(
        self,
        config: UpstreamServer,
        tools_changed: Callable[[], Awaitable[None]] | None = None,
    ) -> None:
        self.config = config
        self.tools_changed = tools_changed
        """Called after the upstream changed its tools and the new list was read."""
        self.server_capabilities: types.ServerCapabilities | None = None
        self._client: Client | None = None
        self._stack: AsyncExitStack | None = None
        self._tools: types.ListToolsResult | None = None
        self._lock = asyncio.Lock()
        self._failures = 0
        self._retry_after = 0.0
        self._tasks: set[asyncio.Task[None]] = set()

    async def _on_message(self, message: Any) -> None:
        """Older protocol versions announce tool changes as a notification."""
        if isinstance(message, types.ToolListChangedNotification):
            self._spawn(self._refresh_tools(self._client))

    def _spawn(self, work: Awaitable[None]) -> None:
        # Never request from inside the message handler: it runs on the upstream's read loop.
        task = asyncio.ensure_future(work)
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    async def _listen(self, client: Client) -> None:
        """2026-07-28 upstreams announce tool changes on a ``subscriptions/listen`` stream."""
        try:
            async with client.listen(tools_list_changed=True) as subscription:
                async for _event in subscription:
                    await self._refresh_tools(client)
        except ListenNotSupportedError:
            return  # an older protocol version: notifications arrive in _on_message
        except asyncio.CancelledError:
            raise
        except Exception as error:
            logger.info(
                "Upstream %s: tool change stream ended (%s)", self.config.name, type(error).__name__
            )

    async def _refresh_tools(self, client: Client | None) -> None:
        if client is None or client is not self._client:
            return  # reconnecting: the new connection lists tools itself
        try:
            tools = await asyncio.wait_for(
                client.list_tools(cache_mode="refresh"), timeout=self.config.timeout_seconds
            )
        except Exception as error:
            logger.warning(
                "Upstream %s changed its tools but could not list them: %s",
                self.config.name,
                type(error).__name__,
            )
            return
        if client is not self._client:
            return
        self._tools = tools
        logger.info("Upstream %s changed its tools (%d now)", self.config.name, len(tools.tools))
        if self.tools_changed is not None:
            try:
                await self.tools_changed()
            except Exception as error:
                logger.warning("Upstream %s tool change not applied: %s", self.config.name, error)

    async def _open(self) -> None:
        stack = AsyncExitStack()
        try:
            target: Any
            if self.config.command is not None:
                target = StdioServerParameters(
                    command=self.config.command,
                    args=self.config.args,
                    env={**os.environ, **self.config.env} if self.config.env else None,
                )
            else:
                # The config contains environment variable names, never the actual header values.
                http = await stack.enter_async_context(
                    httpx2.AsyncClient(
                        headers=self.config.resolved_headers(), timeout=self.config.timeout_seconds
                    )
                )
                target = streamable_http_client(self.config.url or "", http_client=http)
            # Not asyncio.wait_for: before Python 3.12 it runs the connection in a task of its own,
            # and anyio then refuses to close it from this one (ASGP-102).
            async with asyncio.timeout(self.config.timeout_seconds):
                client = await stack.enter_async_context(
                    Client(
                        target,
                        read_timeout_seconds=self.config.timeout_seconds,
                        message_handler=self._on_message,
                        **upstream_client_options(self.config.name),
                    )
                )
            check_refused_capabilities(client, self.config.name)
            tools = await asyncio.wait_for(client.list_tools(), timeout=self.config.timeout_seconds)
        except BaseException:
            await stack.aclose()
            raise
        self._client, self._stack, self._tools = client, stack, tools
        self.server_capabilities = client.server_capabilities
        tools_capability = self.server_capabilities.tools
        if tools_capability is not None and tools_capability.list_changed:
            listener = asyncio.ensure_future(self._listen(client))
            stack.callback(listener.cancel)
        self._failures = 0
        self._retry_after = 0.0
        logger.info("Upstream %s healthy (%d tools)", self.config.name, len(tools.tools))

    async def _close(self) -> None:
        stack, self._client, self._stack = self._stack, None, None
        for task in list(self._tasks):
            task.cancel()
        if stack is not None:
            try:
                await stack.aclose()
            except Exception as error:
                logger.warning(
                    "Upstream %s close failed: %s", self.config.name, type(error).__name__
                )

    async def start(self) -> None:
        try:
            await self._open()
        except Exception as error:
            self._failures += 1
            self._retry_after = time.monotonic() + 2.0
            logger.warning(
                "Upstream %s unavailable at startup: %s", self.config.name, type(error).__name__
            )
            raise UpstreamUnavailable() from error

    async def aclose(self) -> None:
        async with self._lock:
            await self._close()

    async def _recover(self, failed_client: Client | None) -> None:
        async with self._lock:
            if self._client is not None and self._client is not failed_client:
                return  # another concurrent call already restored this connection
            if self._client is None and time.monotonic() < self._retry_after:
                raise UpstreamUnavailable()
            await self._close()
            try:
                await self._open()
            except Exception as error:
                self._failures += 1
                delay = min(2.0 * 2 ** min(self._failures - 1, 2), 8.0)
                self._retry_after = time.monotonic() + delay
                logger.warning(
                    "Upstream %s reconnect failed: %s", self.config.name, type(error).__name__
                )
                raise UpstreamUnavailable() from error

    async def list_tools(self) -> types.ListToolsResult:
        if self._client is None:
            try:
                await self._recover(None)
            except UpstreamUnavailable:
                if self._tools is None:
                    raise
        assert self._tools is not None
        return self._tools

    async def _request(self, what: str, send: Callable[[Client], Awaitable[T]]) -> T:
        """One read-only request (resources, prompts) with the call timeout.

        An answer from the upstream, including an MCP error, is returned or raised as is; a
        broken connection is reported as ``UpstreamUnavailable`` and reconnected for next time.
        """
        if self._client is None:
            await self._recover(None)
        client = self._client
        assert client is not None
        try:
            return await asyncio.wait_for(send(client), timeout=self.config.call_timeout_seconds)
        except TimeoutError as error:
            logger.warning("Upstream %s %s timed out", self.config.name, what)
            raise UpstreamUnavailable() from error
        except Exception as error:
            if _transport_failed(error):
                logger.warning("Upstream %s %s failed: connection lost", self.config.name, what)
                try:
                    await self._recover(client)
                except UpstreamUnavailable:
                    pass
                raise UpstreamUnavailable() from error
            raise

    async def list_resources(self) -> types.ListResourcesResult:
        return await self._request("resources/list", lambda c: c.list_resources())

    async def list_resource_templates(self) -> types.ListResourceTemplatesResult:
        return await self._request(
            "resources/templates/list", lambda c: c.list_resource_templates()
        )

    async def read_resource(self, uri: str) -> types.ReadResourceResult:
        return await self._request("resources/read", lambda c: c.read_resource(uri))

    async def list_prompts(self) -> types.ListPromptsResult:
        return await self._request("prompts/list", lambda c: c.list_prompts())

    async def get_prompt(
        self, name: str, arguments: dict[str, str] | None = None
    ) -> types.GetPromptResult:
        return await self._request("prompts/get", lambda c: c.get_prompt(name, arguments))

    async def call_tool(
        self,
        name: str,
        arguments: dict[str, Any] | None = None,
        *,
        progress_callback: ReportProgress | None = None,
    ) -> types.CallToolResult:
        if self._client is None:
            await self._recover(None)
        client = self._client
        assert client is not None
        if self._tools is None or name not in {tool.name for tool in self._tools.tools}:
            logger.warning("Tool %s is no longer advertised by %s", name, self.config.name)
            raise UpstreamUnavailable()
        try:
            return await asyncio.wait_for(
                client.call_tool(
                    name,
                    arguments,
                    read_timeout_seconds=self.config.call_timeout_seconds,
                    # Same signature; mcp types it as a Protocol with an async __call__.
                    progress_callback=cast("ProgressFnT | None", progress_callback),
                ),
                timeout=self.config.call_timeout_seconds,
            )
        except TimeoutError as error:
            # The tool may have executed; cancelling the wait must not kill a healthy server.
            logger.warning("Upstream %s call timed out", self.config.name)
            raise UpstreamUnavailable(outcome_unknown=True) from error
        except Exception as error:
            refused = (
                _REFUSAL_MESSAGES.get(error.error.message)
                if isinstance(error, MCPError) and error.code == types.INVALID_REQUEST
                else None
            )
            if refused is not None:
                logger.warning(
                    "Upstream %s asked for %s during %s; refused (the gateway never passes "
                    "sampling, elicitation or roots requests on)",
                    self.config.name,
                    refused,
                    name,
                )
            else:
                logger.warning("Upstream %s failed: %s", self.config.name, type(error).__name__)
            if _transport_failed(error):
                try:
                    await self._recover(client)
                except UpstreamUnavailable:
                    pass
            # A failed call must never be replayed; it may already have taken effect upstream.
            raise UpstreamUnavailable(outcome_unknown=True) from error
