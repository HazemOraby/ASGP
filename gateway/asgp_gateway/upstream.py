"""Reconnectable MCP upstream with environment-backed HTTP authorization."""

import asyncio
import logging
import os
import time
from contextlib import AsyncExitStack
from typing import Any

import anyio
import httpx2
import mcp_types as types
from mcp import Client, MCPError, StdioServerParameters
from mcp.client.streamable_http import streamable_http_client

from asgp_gateway.config import UpstreamServer
from asgp_gateway.gateway import ReportProgress, UpstreamUnavailable

logger = logging.getLogger(__name__)


def _transport_failed(error: Exception) -> bool:
    if isinstance(error, BaseExceptionGroup):
        return any(
            _transport_failed(item) for item in error.exceptions if isinstance(item, Exception)
        )
    if isinstance(error, MCPError):
        return error.code == -32000 and error.message == "Connection closed"
    return isinstance(
        error,
        (anyio.BrokenResourceError, anyio.ClosedResourceError, anyio.EndOfStream,
         httpx2.TransportError, ConnectionError, OSError, EOFError),
    )


class ManagedUpstream:
    def __init__(self, config: UpstreamServer) -> None:
        self.config = config
        self._client: Client | None = None
        self._stack: AsyncExitStack | None = None
        self._tools: types.ListToolsResult | None = None
        self._lock = asyncio.Lock()
        self._failures = 0
        self._retry_after = 0.0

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
            client = await asyncio.wait_for(
                stack.enter_async_context(
                    Client(target, read_timeout_seconds=self.config.timeout_seconds)
                ),
                timeout=self.config.timeout_seconds,
            )
            tools = await asyncio.wait_for(
                client.list_tools(), timeout=self.config.timeout_seconds
            )
        except BaseException:
            await stack.aclose()
            raise
        self._client, self._stack, self._tools = client, stack, tools
        self._failures = 0
        self._retry_after = 0.0
        logger.info("Upstream %s healthy (%d tools)", self.config.name, len(tools.tools))

    async def _close(self) -> None:
        stack, self._client, self._stack = self._stack, None, None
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
            raise UpstreamUnavailable(f"Tool {name} is no longer advertised by {self.config.name}")
        try:
            return await asyncio.wait_for(
                client.call_tool(
                    name,
                    arguments,
                    read_timeout_seconds=self.config.call_timeout_seconds,
                    progress_callback=progress_callback,
                ),
                timeout=self.config.call_timeout_seconds,
            )
        except TimeoutError as error:
            # The tool may have executed; cancelling the wait must not kill a healthy server.
            logger.warning("Upstream %s call timed out", self.config.name)
            raise UpstreamUnavailable(outcome_unknown=True) from error
        except Exception as error:
            logger.warning("Upstream %s failed: %s", self.config.name, type(error).__name__)
            if _transport_failed(error):
                try:
                    await self._recover(client)
                except UpstreamUnavailable:
                    pass
            # A failed call must never be replayed; it may already have taken effect upstream.
            raise UpstreamUnavailable(outcome_unknown=True) from error
