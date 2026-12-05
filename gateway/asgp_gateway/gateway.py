"""ASGP MCP gateway (DESIGN.md §5 "Proxy = MCP gateway").

An MCP server that sits in front of one or more upstream MCP servers. It re-publishes their
tools and routes every ``tools/call`` through ASGP before forwarding:

- ALLOW → forwarded to the upstream server; the result is optionally scanned by content
  ingress before the agent sees it (``scan_results``). Text blocks and every key and string of
  ``structuredContent`` are scanned; structured output that is not clean, or cannot be fully
  scanned, is withheld and the result becomes an error.
- BLOCK → never reaches the upstream; returned as ``isError`` with ``Blocked by ASGP: …``.
- ESCALATE → the call waits for the human decision (with a timeout) and fails closed. While it
  waits, ASGP is polled and MCP progress notifications are sent to clients that asked for them
  (a ``progressToken``), so the host can show that a human approval is pending. A timeout or a
  rejection is returned as ``APPROVAL_TIMEOUT`` / ``APPROVAL_REJECTED``, not as a policy block.
- Unknown tools, gateway errors and upstream errors never fall through to execution.

Progress the upstream reports for an allowed call is relayed to the client (numbers only; the
upstream's message text is untrusted and is replaced by the gateway's own). When the client
cancels a call (``notifications/cancelled``), a pending approval wait stops without consuming
the approval, the upstream is never called afterwards, an upstream call in flight is cancelled
upstream too, and the gateway logs what happened.

With a ``registered_tools`` source (the CLI's default ``expose: "registered"``), ``tools/list``
only advertises tools registered in ASGP, so the model is not offered tools that would always
be blocked. The list is refreshed at most every ``refresh_seconds`` on ``tools/list`` and
``tools/call``; when it changes during a call, clients get ``notifications/tools/list_changed``
(in-session on older protocol versions, on a ``subscriptions/listen`` stream on 2026-07-28+).
A hidden tool that is called anyway still goes through ASGP, which blocks it while it is
unregistered (fail closed, and audited).

Upstream resources and prompts are proxied too (ASGP-35). Every ``resources/read`` is checked
by ASGP as the tool ``read_resource`` with ``{"uri": ...}`` (blocked until it is registered);
prompts are picked by the user and not checked. Text from both is scanned like a tool result,
and content that cannot be scanned is withheld. When an upstream changes its tools, they are
discovered again with the same metadata checks and clients are told.

This works for agents you don't own (Claude Desktop, Cursor, any MCP client) with only a config
change. It is bypass-resistant **only if** the upstream servers are reachable solely through the
gateway (e.g. launched by it over stdio, or bound to a private network).
"""

import asyncio
import contextlib
import hmac
import logging
import math
import time
import weakref
from collections.abc import (
    AsyncIterator,
    Awaitable,
    Callable,
    Iterable,
    Mapping,
    MutableMapping,
    Sequence,
)
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Protocol
from uuid import uuid4

import mcp_types as types
from asgp_sdk.client import get_request_id, reset_request_id, set_request_id
from asgp_sdk.contracts import DecisionOutcome
from asgp_sdk.guard import (
    APPROVAL_TIMEOUT,
    BLOCK_PREFIX,
    ApprovalOutcome,
    GuardDecision,
    RunTerminated,
    ToolGuard,
)
from mcp import MCPError
from mcp.server import Server
from mcp.server.auth.middleware.auth_context import AuthContextMiddleware
from mcp.server.auth.middleware.bearer_auth import BearerAuthBackend, RequireAuthMiddleware
from mcp.server.auth.provider import TokenVerifier
from mcp.server.auth.routes import build_resource_metadata_url, create_protected_resource_routes
from mcp.server.streamable_http import MCP_SESSION_ID_HEADER
from mcp.server.streamable_http_manager import StreamableHTTPSessionManager
from mcp.server.subscriptions import InMemorySubscriptionBus, ListenHandler, ToolsListChanged
from mcp_types.version import MODERN_PROTOCOL_VERSIONS
from pydantic import AnyHttpUrl
from starlette.applications import Starlette
from starlette.middleware import Middleware
from starlette.middleware.authentication import AuthenticationMiddleware
from starlette.requests import Request
from starlette.responses import JSONResponse
from starlette.routing import BaseRoute, Match
from starlette.types import Receive, Scope, Send

from asgp_gateway.clients import ClientGuards
from asgp_gateway.metadata import (
    MetadataScanOutcome,
    fingerprint,
    load_pins,
    scan_metadata,
)

logger = logging.getLogger(__name__)


class UpstreamUnavailable(Exception):
    """A disconnected upstream cannot safely serve this tool call."""

    def __init__(self, *, outcome_unknown: bool = False) -> None:
        super().__init__("upstream unavailable")
        self.outcome_unknown = outcome_unknown


def _client_principal(request: Any) -> str | None:
    """The OAuth client behind this request (subject, else client ID), or None without OAuth."""
    scope = getattr(request, "scope", None)
    user = scope.get("user") if isinstance(scope, dict) else None
    access_token = getattr(user, "access_token", None)
    if access_token is None:
        return None
    identity = getattr(access_token, "subject", None) or getattr(access_token, "client_id", None)
    return str(identity) if identity else None


class _ExactASGIRoute(BaseRoute):
    """Route an exact MCP endpoint path directly to its ASGI request handler."""

    def __init__(self, path: str, app: Any, methods: set[str]) -> None:
        self.path = path
        self.app = app
        self.methods = methods

    def matches(self, scope: Scope) -> tuple[Match, dict[str, Any]]:
        if scope.get("path") != self.path:
            return Match.NONE, {}
        if scope.get("method") not in self.methods:
            return Match.PARTIAL, {}
        return Match.FULL, {"endpoint": self.app}

    async def handle(self, scope: Scope, receive: Receive, send: Send) -> None:
        await self.app(scope, receive, send)


class UpstreamClient(Protocol):
    """What the gateway needs from an upstream connection (``mcp.Client`` satisfies it)."""

    async def list_tools(self) -> types.ListToolsResult: ...  # pragma: no cover

    async def call_tool(
        self,
        name: str,
        arguments: dict[str, Any] | None = None,
        *,
        progress_callback: "ReportProgress | None" = None,
    ) -> types.CallToolResult: ...  # pragma: no cover

    async def list_resources(self) -> types.ListResourcesResult: ...  # pragma: no cover

    async def list_resource_templates(
        self,
    ) -> types.ListResourceTemplatesResult: ...  # pragma: no cover

    async def read_resource(self, uri: str) -> types.ReadResourceResult: ...  # pragma: no cover

    async def list_prompts(self) -> types.ListPromptsResult: ...  # pragma: no cover

    async def get_prompt(
        self, name: str, arguments: dict[str, str] | None = None
    ) -> types.GetPromptResult: ...  # pragma: no cover


@dataclass(frozen=True)
class Route:
    upstream: str
    original_name: str
    tool: types.Tool


@dataclass(frozen=True)
class PromptRoute:
    upstream: str
    original_name: str


METADATA_SCAN_CONCURRENCY = 8
"""Tool metadata scans in flight at once during discovery (each is one ASGP request)."""
READ_RESOURCE_TOOL = "read_resource"
"""The tool ASGP checks for every ``resources/read``, with arguments ``{"uri": <uri>}``.

Register it (low sensitivity, category ``read``) to let clients read upstream resources; while
it is unregistered every read is blocked (``UNREGISTERED_TOOL``), like any unknown tool."""

RESOURCE_WITHHELD_NOTICE = "[ASGP withheld binary resource content from scanning]"
PROMPT_WITHHELD_NOTICE = "[ASGP withheld non-text prompt content ({kind}) from scanning]"


RegisteredTools = Callable[[], Iterable[str]]
"""Returns the names of the tools registered in ASGP (blocking; run in a worker thread)."""

ReportProgress = Callable[[float, float | None, str | None], Awaitable[None]]
"""Sends one MCP progress notification for the current request (a no-op without a token)."""

CancelRequested = Callable[[], bool]
"""True once the client has cancelled the current request."""


class _Stage:
    """How far a governed request got, for the log when the client cancels it."""

    def __init__(self) -> None:
        self.name = "verification"


class ClientCancelled(Exception):
    """The client cancelled the call; nothing more is done for it."""


class _ProgressRelay:
    """The progress notifications of one client request, best effort.

    MCP requires every value to be larger than the last, so the upstream's progress counts on
    from where the approval wait stopped, and a value that would go backwards is dropped.
    """

    def __init__(self, report: ReportProgress | None) -> None:
        self._report = report
        self.last: float | None = None

    async def send(self, progress: float, total: float | None, message: str) -> None:
        if self._report is None or not math.isfinite(progress):
            return
        if self.last is not None and progress <= self.last:
            return
        self.last = progress
        try:
            await self._report(progress, total, message)
        except Exception as error:  # best effort: never changes the decision
            logger.debug("progress notification not sent: %s", error)

    def upstream(self, tool: str) -> ReportProgress:
        """A ``progress_callback`` for the upstream call of ``tool``."""
        offset = self.last or 0.0
        message = f"Upstream tool {tool} is running"

        async def relay(progress: float, total: float | None, _message: str | None) -> None:
            # The upstream's message is untrusted text: only its numbers are passed on.
            if total is not None and not (math.isfinite(total) and total >= progress):
                total = None
            await self.send(offset + progress, None if total is None else offset + total, message)

        return relay


def _require(guard: ToolGuard | None) -> ToolGuard:
    """The guard for a call; there is always one (shared, or this client's in per-client mode)."""
    if guard is None:  # fail closed: a call without a guard is never forwarded
        raise RuntimeError("ASGPGateway has no guard for this call")
    return guard


STRUCTURED_QUARANTINE_NOTICE = "[ASGP quarantined this structured tool output]"

# ToolGuard.scan_result scans (and returns) at most this many characters; longer structured text
# is scanned in overlapping chunks so a payload across a chunk boundary is still seen whole.
_SCAN_CHUNK_SIZE = 100_000
_SCAN_OVERLAP = 2_000
# Bounds on structured output. Past any of them the output is withheld, never partly scanned.
_MAX_STRUCTURED_DEPTH = 32
_MAX_STRUCTURED_STRINGS = 10_000
_MAX_STRUCTURED_CHARS = 1_000_000


def _log_governance(
    name: str, decision: GuardDecision, approval: ApprovalOutcome | None, started: float
) -> None:
    """One line per call: how long the governance step held it, and where the time went (KPI)."""
    if not logger.isEnabledFor(logging.INFO):
        return
    client_latency = getattr(decision, "client_latency_ms", None)
    server_latency = getattr(decision, "server_latency_ms", None)
    parts = [f"ASGP round trip {client_latency or 0:.1f} ms"]
    if server_latency is not None:
        parts.append(f"backend pipeline {server_latency:.1f} ms")
    if approval is not None:
        parts.append(f"approval wait {approval.waited_ms or 0:.1f} ms")
    outcome = decision.outcome.value
    if approval is not None:
        outcome = "ALLOW (approved)" if approval.approved else approval.reason_code or "DENIED"
    logger.info(
        "Governance for %s: %s in %.1f ms (%s)",
        name,
        outcome,
        (time.perf_counter() - started) * 1000,
        ", ".join(parts),
    )


def _error(text: str) -> types.CallToolResult:
    return types.CallToolResult(content=[types.TextContent(type="text", text=text)], is_error=True)


def _structured_strings(value: Any) -> list[str] | None:
    """Every object key and string value in ``value``, in document order.

    Returns None (unscannable) when the output is deeper, has more strings or more characters
    than the bounds, or holds anything that is not plain JSON. Unlike parameter analysis, which
    may skip what it cannot reach, nothing here is silently left out of the scan.
    """
    strings: list[str] = []
    total = 0

    def add(text: str) -> bool:
        nonlocal total
        total += len(text)
        strings.append(text)
        return len(strings) <= _MAX_STRUCTURED_STRINGS and total <= _MAX_STRUCTURED_CHARS

    def collect(node: Any, depth: int) -> bool:
        if depth > _MAX_STRUCTURED_DEPTH:
            return False
        if isinstance(node, str):
            return add(node)
        if isinstance(node, dict):
            return all(
                isinstance(key, str) and add(key) and collect(item, depth + 1)
                for key, item in node.items()
            )
        if isinstance(node, (list, tuple)):
            return all(collect(item, depth + 1) for item in node)
        return node is None or isinstance(node, (bool, int, float))

    return strings if collect(value, 0) else None


def _offers(client: Any, capability: str) -> bool:
    """False only when the upstream's capabilities are known and do not include
    ``capability`` (``resources`` or ``prompts``)."""
    try:
        capabilities = client.server_capabilities
    except Exception:  # unknown (not connected yet, or not an mcp.Client): just ask
        return True
    if capabilities is None:
        return True
    return getattr(capabilities, capability, None) is not None


async def _notify_tools_changed(ctx: Any, bus: InMemorySubscriptionBus) -> None:
    """Best effort: tell clients to re-list tools (it is not part of any decision)."""
    try:
        await bus.publish(ToolsListChanged())  # 2026-07-28+: subscriptions/listen streams
    except Exception as error:
        logger.debug("tools list change not published: %s", error)
    try:
        await ctx.session.send_tool_list_changed()  # older protocol versions: in-session
    except Exception as error:  # the client may not support it; the next tools/list is fresh
        logger.debug("tools/list_changed not sent: %s", error)


class ASGPGateway:
    def __init__(
        self,
        guard: ToolGuard | None,
        upstreams: Mapping[str, UpstreamClient],
        *,
        scan_results: bool = True,
        name: str = "asgp-gateway",
        registered_tools: RegisteredTools | None = None,
        refresh_seconds: float = 30.0,
        clock: Callable[[], float] = time.monotonic,
        metadata_scan: Callable[[str], bool | MetadataScanOutcome] | None = None,
        lock_file: Path | None = None,
        approval_poll_seconds: float = 2.0,
        max_unavailable_polls: int = 5,
        client_guards: ClientGuards | None = None,
    ) -> None:
        self.guard = guard
        self.client_guards = client_guards
        """Per-client mode (ASGP-20): each HTTP client's headers select its own guard."""
        self.upstreams = dict(upstreams)
        self.scan_results = scan_results
        self.name = name
        self.routes: dict[str, Route] = {}
        self.registered_tools = registered_tools
        self.refresh_seconds = refresh_seconds
        self.approval_poll_seconds = approval_poll_seconds
        self.max_unavailable_polls = max_unavailable_polls
        """Approval checks in a row that may fail because ASGP is unreachable before the wait
        ends with ``ASGP_UNAVAILABLE`` (the wait also ends at the approval timeout)."""
        self._clock = clock
        self._registered: frozenset[str] = frozenset()  # nothing known yet: advertise nothing
        self._fetched_at = -math.inf
        self._refresh_lock = asyncio.Lock()
        self._events = InMemorySubscriptionBus()
        self.metadata_scan = metadata_scan
        self.lock_file = lock_file
        self.hidden_reasons: dict[str, str] = {}
        self._metadata_scan_cache: dict[str, bool] = {}
        self.resource_routes: dict[str, str] = {}
        """Resource URI → upstream, from the last ``resources/list``."""
        self.template_routes: list[tuple[str, str]] = []
        """(literal URI prefix of a resource template, upstream), from the last listing."""
        self.prompt_routes: dict[str, PromptRoute] = {}
        self._connections: weakref.WeakSet[Any] = weakref.WeakSet()
        """Older-protocol client connections, told about upstream tool changes outside a
        request (2026-07-28 clients get them on their ``subscriptions/listen`` stream)."""
        self._tools_changed_lock = asyncio.Lock()
        self._ready = asyncio.Event()
        self._ready.set()
        """Cleared while start-up (upstreams, discovery) still runs in the background: every
        MCP request then waits for it, so no tool is advertised before its checks pass."""

    def starting(self) -> None:
        """Start-up has begun in the background: hold requests until :meth:`started`."""
        self._ready.clear()

    def started(self) -> None:
        self._ready.set()

    async def until_started(self) -> None:
        await self._ready.wait()

    async def discover(self) -> dict[str, Route]:
        """Collect upstream tools. Name clashes are exposed as ``<upstream>__<tool>``."""
        listed: list[tuple[str, types.Tool]] = []
        for upstream_name, client in self.upstreams.items():
            try:
                result = await client.list_tools()
            except UpstreamUnavailable:
                logger.warning("Upstream %s unavailable during discovery", upstream_name)
                continue
            listed += [(upstream_name, tool) for tool in result.tools]
        counts: dict[str, int] = {}
        for _, tool in listed:
            counts[tool.name] = counts.get(tool.name, 0) + 1
        routes: dict[str, Route] = {}
        hidden: dict[str, str] = {}
        try:
            pins = load_pins(self.lock_file) if self.lock_file else {}
        except (ValueError, OSError) as error:
            logger.warning("Invalid tool lock file: %s", error)
            pins = {}
        # The metadata scans are ASGP round trips: run them side by side (ASGP-60).
        scans = asyncio.Semaphore(METADATA_SCAN_CONCURRENCY)

        async def withheld_reason(tool: types.Tool) -> str | None:
            async with scans:
                return await asyncio.to_thread(self._metadata_withheld, tool, fingerprint(tool))

        reasons = await asyncio.gather(*(withheld_reason(tool) for _, tool in listed))
        for (upstream_name, tool), withheld in zip(listed, reasons, strict=True):
            exposed = tool.name if counts[tool.name] == 1 else f"{upstream_name}__{tool.name}"
            tool_fingerprint = fingerprint(tool)
            if withheld is not None:
                hidden[exposed] = withheld
                logger.warning("Tool %s hidden: %s", exposed, withheld)
            elif self.lock_file is not None and pins.get(exposed) != tool_fingerprint:
                hidden[exposed] = "TOOL_DEFINITION_CHANGED"
                logger.warning("Tool definition unpinned or changed: %s", exposed)
            tool_copy = tool.model_copy(update={"name": exposed})
            routes[exposed] = Route(upstream_name, tool.name, tool_copy)
        self.routes = routes
        self.hidden_reasons = hidden
        return routes

    def _metadata_withheld(self, tool: types.Tool, tool_fingerprint: str) -> str | None:
        """Why the tool must stay hidden, or None if its metadata scanned clean.

        Each definition is scanned once per fingerprint. Only a definite answer (clean or
        quarantined) is cached: a scanner outage hides the tool now (fail closed) and the next
        listing or call scans it again, so a short ASGP blip never hides a tool for good.
        """
        if self.metadata_scan is None:
            return None
        if tool_fingerprint not in self._metadata_scan_cache:
            outcome = scan_metadata(tool, self.metadata_scan)
            if outcome is MetadataScanOutcome.UNAVAILABLE:
                return "TOOL_METADATA_UNAVAILABLE"
            self._metadata_scan_cache[tool_fingerprint] = outcome is MetadataScanOutcome.CLEAN
        return None if self._metadata_scan_cache[tool_fingerprint] else "TOOL_METADATA_QUARANTINED"

    async def _refresh_called_route(self, name: str) -> None:
        """Re-check only the called upstream tool, never the entire catalog.

        The upstream protocol does not expose a single-tool lookup, so this lists only the
        relevant upstream. The expensive ASGP content check remains cached by fingerprint.
        """
        route = self.routes.get(name)
        if route is None:
            return
        try:
            result = await self.upstreams[route.upstream].list_tools()
        except UpstreamUnavailable:
            return
        current = next((tool for tool in result.tools if tool.name == route.original_name), None)
        if current is None:
            self.hidden_reasons[name] = "TOOL_DEFINITION_CHANGED"
            return
        current_fingerprint = fingerprint(current)
        withheld = await asyncio.to_thread(self._metadata_withheld, current, current_fingerprint)
        if withheld is not None:
            self.hidden_reasons[name] = withheld
            return
        try:
            pins = load_pins(self.lock_file) if self.lock_file else {}
        except (ValueError, OSError):
            pins = {}
        if self.lock_file is not None and pins.get(name) != current_fingerprint:
            self.hidden_reasons[name] = "TOOL_DEFINITION_CHANGED"
            return
        self.hidden_reasons.pop(name, None)
        tool_copy = current.model_copy(update={"name": name})
        self.routes[name] = Route(route.upstream, route.original_name, tool_copy)

    def visible_names(self) -> list[str]:
        """Exposed tool names the gateway advertises right now."""
        return [
            name
            for name in self.routes
            if name not in self.hidden_reasons
            and (self.registered_tools is None or name in self._registered)
        ]

    async def refresh_registered(self, *, force: bool = False) -> bool:
        """Re-read the ASGP tool registry if it is due. True if the advertised list changed.

        If the registry cannot be read, the last known list is kept (nothing is advertised if it
        was never read); calls still go through ASGP, so this never lets a call through.
        """
        if self.registered_tools is None:
            return False
        async with self._refresh_lock:
            now = self._clock()
            if not force and now - self._fetched_at < self.refresh_seconds:
                return False
            before = self.visible_names()
            self._fetched_at = now
            try:
                names = await asyncio.to_thread(self.registered_tools)
                self._registered = frozenset(str(name) for name in names)
            except Exception as error:
                logger.warning("Could not read the ASGP tool registry: %s", error)
                return False
            return self.visible_names() != before

    async def list_tools(self) -> types.ListToolsResult:
        # A list refresh also re-discovers tools after a previously unavailable server recovers.
        await self.discover()
        await self.refresh_registered()
        return types.ListToolsResult(
            tools=[self.routes[name].tool for name in self.visible_names()]
        )

    async def wait_for_approval(
        self,
        decision: GuardDecision,
        report_progress: "ReportProgress | _ProgressRelay | None" = None,
        cancelled: CancelRequested | None = None,
        guard: ToolGuard | None = None,
    ) -> ApprovalOutcome:
        """Poll ASGP until the human decides or ``guard.approval_timeout_seconds`` runs out.

        Between polls a progress notification (seconds waited out of the timeout) tells the
        client that the call is alive and waiting for a human. A check that fails because ASGP
        is unreachable does not end the wait: up to ``max_unavailable_polls`` such checks in a
        row are tolerated, then the wait ends with ``ASGP_UNAVAILABLE``. Fails closed: only an
        approval that is granted and consumed for this exact action lets the call through.

        Each poll only looks the approval up. It is consumed once it is granted and the client
        has not cancelled, so a cancelled wait leaves the approval unused. When the client gives
        up, this raises ``ClientCancelled`` (or the task's cancellation) after logging it.
        """
        relay = (
            report_progress
            if isinstance(report_progress, _ProgressRelay)
            else _ProgressRelay(report_progress)
        )
        guard = _require(guard or self.guard)
        timeout = guard.approval_timeout_seconds
        started = time.monotonic()
        measured_from = time.perf_counter()
        logger.info(
            "Tool call %s waits up to %g s for human approval %s (action %s)",
            decision.tool_name,
            timeout,
            decision.approval_id,
            decision.action_id,
        )
        failed_checks = 0
        consuming = False
        try:
            while True:
                outcome = await guard.acheck_approval(decision, consume=False)
                if outcome.status == "granted":
                    if cancelled is not None and cancelled():
                        raise ClientCancelled
                    consuming = True
                    outcome = await guard.aconsume_approval(decision)
                    consuming = False
                if outcome.status == "unavailable":
                    failed_checks += 1
                    logger.warning(
                        "Approval %s: ASGP unreachable (%d of %d checks in a row)",
                        decision.approval_id,
                        failed_checks,
                        self.max_unavailable_polls,
                    )
                    if failed_checks >= self.max_unavailable_polls:  # fail closed
                        return guard.record_approval(decision, outcome, measured_from)
                elif outcome.status != "pending":
                    logger.info(
                        "Approval %s ended: %s",
                        decision.approval_id,
                        outcome.reason_code or "APPROVED",
                    )
                    return guard.record_approval(decision, outcome, measured_from)
                else:
                    failed_checks = 0
                elapsed = time.monotonic() - started
                remaining = timeout - elapsed
                if remaining <= 0:
                    logger.info("Approval %s timed out after %g s", decision.approval_id, timeout)
                    return guard.record_approval(
                        decision, guard.approval_denied(APPROVAL_TIMEOUT), measured_from
                    )
                # Progress must increase with every notification.
                floor = relay.last if relay.last is not None else -1.0
                note = " (ASGP is unreachable right now, still waiting)" if failed_checks else ""
                await relay.send(
                    max(round(elapsed, 1), floor + 0.1),
                    timeout,
                    f"Waiting for human approval in the ASGP dashboard{note} "
                    f"({math.ceil(remaining)} s left, approval {decision.approval_id})",
                )
                await asyncio.sleep(min(self.approval_poll_seconds, remaining))
        except (asyncio.CancelledError, ClientCancelled):
            if consuming:
                logger.warning(
                    "Approval %s: the client cancelled while the approval was being consumed; "
                    "it may be used up. The call was not sent upstream.",
                    decision.approval_id,
                )
            else:
                logger.warning(
                    "Approval %s: the client cancelled the wait; the approval was not used and "
                    "the call was not sent upstream.",
                    decision.approval_id,
                )
            raise

    async def call_tool(
        self,
        name: str,
        arguments: dict[str, Any] | None,
        report_progress: ReportProgress | None = None,
        cancelled: CancelRequested | None = None,
        guard: ToolGuard | None = None,
    ) -> types.CallToolResult:
        """Verify the call, wait for a human approval if needed, forward it, scan the result.

        ``report_progress`` sends progress to the client (the approval wait, then the upstream's
        own progress). When the client cancels (the task is cancelled, or ``cancelled()``
        turns true), nothing more is done for the call and it is never sent upstream later.
        """
        guard = _require(guard or self.guard)
        request_id = get_request_id() or str(uuid4())
        token = set_request_id(request_id)
        try:
            await self._refresh_called_route(name)
            if name in self.hidden_reasons:
                logger.info(
                    "Gateway tool call rejected: request_id=%s tool=%s outcome=BLOCK reason=%s",
                    request_id,
                    name,
                    self.hidden_reasons[name],
                )
                return _error(f"{BLOCK_PREFIX}: {self.hidden_reasons[name]}")
            route = self.routes.get(name)
            if route is None:
                logger.info(
                    "Gateway tool call rejected: request_id=%s tool=%s outcome=BLOCK "
                    "reason=UNKNOWN_TOOL",
                    request_id,
                    name,
                )
                return _error(f"{BLOCK_PREFIX}: UNKNOWN_TOOL")
            relay = _ProgressRelay(report_progress)
            stage = _Stage()
            try:
                # A tool hidden from tools/list still goes through ASGP below, which blocks it
                # while it is unregistered. Nothing here can let a call skip verification.
                refusal = await self._govern(name, arguments or {}, relay, cancelled, guard, stage)
                if refusal is not None:
                    return _error(refusal)
                if cancelled is not None and cancelled():
                    stage.name = "before the upstream call"
                    raise ClientCancelled
                stage.name = "upstream"
                return await self._forward(route, name, arguments, relay, guard)
            except (asyncio.CancelledError, ClientCancelled) as error:
                if stage.name == "upstream":
                    logger.warning(
                        "Tool call %s cancelled by the client during the upstream call; the "
                        "cancellation was passed to upstream %s (the call may have taken effect)",
                        name,
                        route.upstream,
                    )
                elif stage.name != "approval":  # the approval wait logs its own cancellation
                    logger.warning(
                        "Tool call %s cancelled by the client (%s); it was not sent upstream",
                        name,
                        stage.name,
                    )
                if isinstance(error, ClientCancelled):
                    return _error("Cancelled by the client; the call was not sent upstream")
                raise
        finally:
            reset_request_id(token)

    async def _govern(
        self,
        name: str,
        arguments: dict[str, Any],
        relay: "_ProgressRelay",
        cancelled: CancelRequested | None,
        guard: ToolGuard,
        stage: "_Stage",
    ) -> str | None:
        """Ask ASGP, waiting for a human if it escalates. None if the request may go ahead,
        otherwise the message to answer with instead (it never goes upstream)."""
        started = time.perf_counter()
        try:
            decision = await guard.acheck(name, arguments)
        except RunTerminated as error:
            return f"{BLOCK_PREFIX}: {error.reason_code}"
        approval: ApprovalOutcome | None = None
        if decision.outcome is DecisionOutcome.ESCALATE:
            stage.name = "approval"
            approval = await self.wait_for_approval(decision, relay, cancelled, guard)
        _log_governance(name, decision, approval, started)
        logger.info(
            "Gateway tool call verified: request_id=%s tool=%s outcome=%s",
            get_request_id() or "",
            name,
            decision.outcome.value,
        )
        if approval is not None and not approval.approved:
            return approval.message
        if approval is None and decision.outcome is not DecisionOutcome.ALLOW:
            return decision.message
        return None

    async def _forward(
        self,
        route: Route,
        name: str,
        arguments: dict[str, Any] | None,
        relay: _ProgressRelay,
        guard: ToolGuard,
    ) -> types.CallToolResult:
        try:
            result = await self.upstreams[route.upstream].call_tool(
                route.original_name, arguments or {}, progress_callback=relay.upstream(name)
            )
        except UpstreamUnavailable as error:
            await self.discover()  # publish the re-discovered catalog if reconnect succeeded
            if error.outcome_unknown:
                return _error(
                    f"Upstream {route.upstream} did not complete the call; "
                    "the outcome is unknown. Check before retrying."
                )
            return _error(f"Upstream {route.upstream} unavailable; the call was not sent")
        except Exception as error:
            logger.warning("Upstream %s failed for %s: %s", route.upstream, name, error)
            return _error(f"Upstream tool error: {type(error).__name__}")
        if not self.scan_results:
            return result
        return await self._scan(name, result, guard)

    async def _scan(
        self, name: str, result: types.CallToolResult, guard: ToolGuard | None = None
    ) -> types.CallToolResult:
        guard = _require(guard or self.guard)
        source = f"mcp:{name}"
        content: list[Any] = []
        quarantined = False
        for block in result.content:
            if isinstance(block, types.TextContent):
                scanned = await guard.ascan_result(block.text, source=source)
                # Clean ingress returns the scanned text unchanged; anything else is a notice.
                quarantined = quarantined or scanned != block.text[:_SCAN_CHUNK_SIZE]
                content.append(block.model_copy(update={"text": scanned}))
            else:
                content.append(
                    types.TextContent(
                        type="text",
                        text=f"[ASGP withheld non-text tool output ({block.type}) from scanning]",
                    )
                )
        update: dict[str, Any] = {"content": content}
        structured = result.structured_content
        if structured is not None and (
            quarantined or not await self._structured_clean(structured, source, guard)
        ):
            # Fail closed: the agent never sees structured output that did not scan clean. The
            # result becomes an error so clients do not expect output matching the tool's schema.
            content.append(types.TextContent(type="text", text=STRUCTURED_QUARANTINE_NOTICE))
            update.update(structured_content=None, is_error=True)
        return result.model_copy(update=update)

    async def _structured_clean(
        self, value: Any, source: str, guard: ToolGuard | None = None
    ) -> bool:
        """True only if every key and string in ``value`` was scanned and found clean."""
        guard = _require(guard or self.guard)
        try:
            strings = _structured_strings(value)
            if strings is None:
                return False
            text = "\n".join(strings)
            step = _SCAN_CHUNK_SIZE - _SCAN_OVERLAP
            for start in range(0, len(text), step):
                chunk = text[start : start + _SCAN_CHUNK_SIZE]
                if await guard.ascan_result(chunk, source=source) != chunk:
                    return False
                if start + _SCAN_CHUNK_SIZE >= len(text):
                    break
        except Exception as error:
            logger.warning("Structured output of %s not scanned: %s", source, error)
            return False
        return True

    async def upstream_tools_changed(self, upstream_name: str) -> None:
        """Upstream ``upstream_name`` changed its tools (``notifications/tools/list_changed``).

        Tools are discovered again with the same checks as at start-up (metadata scan and
        pins), so a new or changed definition stays hidden until it scans clean and, with a
        lock file, is pinned. Clients are told only if what they can see changed.
        """
        async with self._tools_changed_lock:  # one announcement per change, not one per notice
            before = self._advertised()
            await self.discover()
            if self._advertised() == before:
                return
        logger.info("Upstream %s changed its tools; telling clients", upstream_name)
        await self._broadcast_tools_changed()

    def _advertised(self) -> list[dict[str, Any]]:
        return [self.routes[name].tool.model_dump() for name in self.visible_names()]

    async def _broadcast_tools_changed(self) -> None:
        """Best effort, outside any request: ``subscriptions/listen`` streams (2026-07-28+)
        and every older-protocol client connection seen so far."""
        try:
            await self._events.publish(ToolsListChanged())
        except Exception as error:
            logger.debug("tools list change not published: %s", error)
        for connection in list(self._connections):
            try:
                await connection.outbound.notify("notifications/tools/list_changed", None)
            except Exception as error:  # a closed connection; its next list is fresh anyway
                logger.debug("tools/list_changed not sent: %s", error)

    async def _listings(self, kind: str) -> list[tuple[str, Any]]:
        """``(upstream, result)`` of ``list_<kind>`` for every upstream that answers it.

        An upstream without the capability, or that cannot answer now, is skipped: a listing
        only decides what a client sees, never what runs.
        """
        listed: list[tuple[str, Any]] = []
        capability = "prompts" if kind == "prompts" else "resources"
        for upstream_name, client in self.upstreams.items():
            lister = getattr(client, f"list_{kind}", None)
            if lister is None or not _offers(client, capability):
                continue
            try:
                listed.append((upstream_name, await lister()))
            except Exception as error:
                logger.warning(
                    "Upstream %s could not list %s: %s",
                    upstream_name,
                    kind.replace("_", " "),
                    type(error).__name__,
                )
        return listed

    async def list_resources(self) -> types.ListResourcesResult:
        resources: list[types.Resource] = []
        routes: dict[str, str] = {}
        for upstream_name, result in await self._listings("resources"):
            for resource in result.resources:
                uri = str(resource.uri)
                if uri in routes:
                    logger.warning(
                        "Resource %s is offered by %s and %s; reads go to %s",
                        uri,
                        routes[uri],
                        upstream_name,
                        routes[uri],
                    )
                    continue
                routes[uri] = upstream_name
                resources.append(resource)
        self.resource_routes = routes
        return types.ListResourcesResult(resources=resources)

    async def list_resource_templates(self) -> types.ListResourceTemplatesResult:
        templates: list[types.ResourceTemplate] = []
        routes: list[tuple[str, str]] = []
        for upstream_name, result in await self._listings("resource_templates"):
            for template in result.resource_templates:
                templates.append(template)
                routes.append((template.uri_template.split("{", 1)[0], upstream_name))
        self.template_routes = routes
        return types.ListResourceTemplatesResult(resource_templates=templates)

    async def _resource_upstream(self, uri: str) -> str | None:
        """The upstream that serves ``uri``: the one that listed it, else the one whose
        template has the longest matching prefix, else the only upstream offering resources.
        None when that is unknown or ambiguous."""
        if uri not in self.resource_routes:
            await self.list_resources()
            await self.list_resource_templates()
        if uri in self.resource_routes:
            return self.resource_routes[uri]
        matching = [(len(p), up) for p, up in self.template_routes if p and uri.startswith(p)]
        if matching:
            longest = max(length for length, _ in matching)
            upstreams = {up for length, up in matching if length == longest}
            return upstreams.pop() if len(upstreams) == 1 else None
        offering = [
            name
            for name, client in self.upstreams.items()
            if hasattr(client, "read_resource") and _offers(client, "resources")
        ]
        return offering[0] if len(offering) == 1 else None

    async def read_resource(
        self,
        uri: str,
        report_progress: ReportProgress | None = None,
        cancelled: CancelRequested | None = None,
        guard: ToolGuard | None = None,
    ) -> types.ReadResourceResult:
        """Check the read with ASGP as ``read_resource`` ``{"uri": uri}``, forward it only if
        allowed (after a human approval if it escalates), and scan what comes back.

        A refusal is an MCP error (``Blocked by ASGP: …`` or the approval outcome); the
        upstream is never asked for a resource ASGP did not allow.
        """
        guard = _require(guard or self.guard)
        upstream = await self._resource_upstream(uri)
        if upstream is None:
            raise MCPError(types.INVALID_PARAMS, f"{BLOCK_PREFIX}: UNKNOWN_RESOURCE")
        relay = _ProgressRelay(report_progress)
        try:
            refusal = await self._govern(
                READ_RESOURCE_TOOL, {"uri": uri}, relay, cancelled, guard, _Stage()
            )
            if refusal is None and cancelled is not None and cancelled():
                raise ClientCancelled
        except ClientCancelled:
            logger.warning("Resource read %s cancelled by the client; it was not sent", uri)
            raise MCPError(
                types.INVALID_REQUEST, "Cancelled by the client; the resource was not read"
            ) from None
        if refusal is not None:
            raise MCPError(types.INVALID_REQUEST, refusal)
        try:
            result = await self.upstreams[upstream].read_resource(uri)
        except UpstreamUnavailable:
            raise MCPError(
                types.INTERNAL_ERROR, f"Upstream {upstream} unavailable; the resource was not read"
            ) from None
        except Exception as error:  # the upstream's message is untrusted: never pass it on
            logger.warning("Upstream %s failed to read %s: %s", upstream, uri, error)
            raise MCPError(
                types.INTERNAL_ERROR, f"Upstream resource error: {type(error).__name__}"
            ) from None
        if not self.scan_results:
            return result
        source = f"mcp-resource:{uri}"
        contents: list[types.TextResourceContents | types.BlobResourceContents] = []
        for item in result.contents:
            if isinstance(item, types.TextResourceContents):
                scanned = await guard.ascan_result(item.text, source=source)
                contents.append(item.model_copy(update={"text": scanned}))
            else:  # binary content cannot be scanned: withhold it (fail closed)
                contents.append(
                    types.TextResourceContents(
                        uri=item.uri, mime_type="text/plain", text=RESOURCE_WITHHELD_NOTICE
                    )
                )
        return result.model_copy(update={"contents": contents})

    async def list_prompts(self) -> types.ListPromptsResult:
        """Upstream prompts; a name offered by several upstreams becomes
        ``<upstream>__<name>``, as for tools."""
        listed = [
            (upstream_name, prompt)
            for upstream_name, result in await self._listings("prompts")
            for prompt in result.prompts
        ]
        counts: dict[str, int] = {}
        for _, prompt in listed:
            counts[prompt.name] = counts.get(prompt.name, 0) + 1
        prompts: list[types.Prompt] = []
        routes: dict[str, PromptRoute] = {}
        for upstream_name, prompt in listed:
            exposed = prompt.name if counts[prompt.name] == 1 else f"{upstream_name}__{prompt.name}"
            routes[exposed] = PromptRoute(upstream_name, prompt.name)
            prompts.append(prompt.model_copy(update={"name": exposed}))
        self.prompt_routes = routes
        return types.ListPromptsResult(prompts=prompts)

    async def get_prompt(
        self,
        name: str,
        arguments: dict[str, str] | None = None,
        guard: ToolGuard | None = None,
    ) -> types.GetPromptResult:
        """Forward ``prompts/get`` and scan what comes back.

        A prompt is picked by the user in the host, so it is not checked by ASGP like a tool
        call; its text still reaches the model, so it is scanned like a tool result.
        """
        guard = _require(guard or self.guard)
        if name not in self.prompt_routes:
            await self.list_prompts()
        route = self.prompt_routes.get(name)
        if route is None:
            raise MCPError(types.INVALID_PARAMS, f"Unknown prompt: {name}")
        try:
            result = await self.upstreams[route.upstream].get_prompt(route.original_name, arguments)
        except UpstreamUnavailable:
            raise MCPError(
                types.INTERNAL_ERROR,
                f"Upstream {route.upstream} unavailable; the prompt was not fetched",
            ) from None
        except Exception as error:  # the upstream's message is untrusted: never pass it on
            logger.warning("Upstream %s failed to get prompt %s: %s", route.upstream, name, error)
            raise MCPError(
                types.INTERNAL_ERROR, f"Upstream prompt error: {type(error).__name__}"
            ) from None
        if not self.scan_results:
            return result
        source = f"mcp-prompt:{name}"
        messages: list[types.PromptMessage] = []
        for message in result.messages:
            content: Any = message.content
            if isinstance(content, types.TextContent):
                scanned = await guard.ascan_result(content.text, source=source)
                content = content.model_copy(update={"text": scanned})
            elif isinstance(content, types.EmbeddedResource) and isinstance(
                content.resource, types.TextResourceContents
            ):
                scanned = await guard.ascan_result(content.resource.text, source=source)
                resource = content.resource.model_copy(update={"text": scanned})
                content = content.model_copy(update={"resource": resource})
            else:  # images, audio, binary resources and links are not scanned: withhold them
                content = types.TextContent(
                    type="text", text=PROMPT_WITHHELD_NOTICE.format(kind=content.type)
                )
            messages.append(message.model_copy(update={"content": content}))
        update: dict[str, Any] = {"messages": messages}
        if result.description:
            update["description"] = await guard.ascan_result(result.description, source=source)
        return result.model_copy(update=update)

    def build_server(self) -> Server:
        async def on_list_tools(ctx: Any, _params: Any) -> types.ListToolsResult:
            self._remember(ctx)
            await self.until_started()
            return await self.list_tools()

        async def on_list_resources(ctx: Any, _params: Any) -> types.ListResourcesResult:
            self._remember(ctx)
            await self.until_started()
            return await self.list_resources()

        async def on_list_resource_templates(
            ctx: Any, _params: Any
        ) -> types.ListResourceTemplatesResult:
            self._remember(ctx)
            await self.until_started()
            return await self.list_resource_templates()

        async def on_read_resource(
            ctx: Any, params: types.ReadResourceRequestParams
        ) -> types.ReadResourceResult:
            self._remember(ctx)
            await self.until_started()
            guard = self._request_guard(ctx)
            cancel_requested = getattr(ctx, "cancel_requested", None)
            return await self.read_resource(
                str(params.uri),
                report_progress=ctx.session.report_progress,
                cancelled=cancel_requested.is_set if cancel_requested is not None else None,
                guard=guard,
            )

        async def on_list_prompts(ctx: Any, _params: Any) -> types.ListPromptsResult:
            self._remember(ctx)
            await self.until_started()
            return await self.list_prompts()

        async def on_get_prompt(
            ctx: Any, params: types.GetPromptRequestParams
        ) -> types.GetPromptResult:
            self._remember(ctx)
            await self.until_started()
            return await self.get_prompt(
                params.name, params.arguments, guard=self._request_guard(ctx)
            )

        async def on_call_tool(
            ctx: Any, params: types.CallToolRequestParams
        ) -> types.CallToolResult:
            self._remember(ctx)
            await self.until_started()
            if await self.refresh_registered():
                await _notify_tools_changed(ctx, self._events)
            guard = self.guard
            if self.client_guards is not None:
                resolved = self._client_guard(ctx)
                if isinstance(resolved, str):  # fail closed: no usable session for this client
                    return _error(f"{BLOCK_PREFIX}: {resolved}")
                guard = resolved
            cancel_requested = getattr(ctx, "cancel_requested", None)
            return await self.call_tool(
                params.name,
                params.arguments,
                report_progress=ctx.session.report_progress,
                cancelled=cancel_requested.is_set if cancel_requested is not None else None,
                guard=guard,
            )

        return Server(
            self.name,
            instructions="Tools are governed by ASGP: some calls may be blocked or need approval.",
            on_list_tools=on_list_tools,
            on_call_tool=on_call_tool,
            on_list_resources=on_list_resources,
            on_list_resource_templates=on_list_resource_templates,
            on_read_resource=on_read_resource,
            on_list_prompts=on_list_prompts,
            on_get_prompt=on_get_prompt,
            # The advertised tools change with the registry and with upstream tool changes.
            on_subscriptions_listen=ListenHandler(self._events),
        )

    def _remember(self, ctx: Any) -> None:
        """Keep an older-protocol client's connection (weakly) so upstream tool changes can be
        announced to it outside a request.

        mcp builds a new ``ServerSession`` for every request; the connection behind it lives as
        long as the client, but is only reachable through the private ``_connection``. If a
        future mcp drops it, those clients simply see the change on their next ``tools/list``.
        """
        connection = getattr(getattr(ctx, "session", None), "_connection", None)
        if connection is None or not hasattr(connection, "outbound"):
            return
        if getattr(connection, "protocol_version", None) in MODERN_PROTOCOL_VERSIONS:
            return  # told on its subscriptions/listen stream
        try:
            self._connections.add(connection)
        except TypeError:
            pass

    def _request_guard(self, ctx: Any) -> ToolGuard:
        """The guard for this request; per-client mode without a usable session is refused."""
        if self.client_guards is None:
            return _require(self.guard)
        resolved = self._client_guard(ctx)
        if isinstance(resolved, str):  # fail closed: no usable session for this client
            raise MCPError(types.INVALID_REQUEST, f"{BLOCK_PREFIX}: {resolved}")
        return resolved

    def _client_guard(self, ctx: Any) -> ToolGuard | str:
        """Per-client mode: the guard named by this request's ``X-ASGP-*`` headers."""
        assert self.client_guards is not None
        request = getattr(ctx, "request", None)
        headers = getattr(request, "headers", None)
        if headers is None:
            return self.client_guards.resolve(None)
        return self.client_guards.resolve(
            dict(headers), headers.get(MCP_SESSION_ID_HEADER), _client_principal(request)
        )

    def build_http_app(
        self,
        *,
        path: str = "/mcp",
        json_response: bool = False,
        stateless: bool = False,
        bearer_token: str | None = None,
        token_verifier: TokenVerifier | None = None,
        resource_url: str | None = None,
        authorization_servers: Sequence[str] = (),
        required_scopes: Sequence[str] = (),
    ) -> Starlette:
        """Build a Starlette ASGI app serving this gateway over Streamable-HTTP.

        Clients authenticate with the static ``bearer_token``, or, with a ``token_verifier``,
        with OAuth access tokens issued for ``resource_url`` (ASGP-23): missing or invalid
        tokens get ``401`` and missing ``required_scopes`` ``403``, both with a
        ``WWW-Authenticate`` header that points to the protected resource metadata (RFC 9728)
        served under ``/.well-known/oauth-protected-resource``.

        ``json_response=False`` (default) lets a long call (an approval wait) stream progress
        notifications and keep-alive pings over SSE; quick calls still get a plain JSON reply on
        2026-07-28 clients. With ``json_response=True`` progress notifications are dropped.
        """
        server = self.build_server()
        session_manager = StreamableHTTPSessionManager(
            app=server,
            json_response=json_response,
            stateless=stateless,
        )

        @contextlib.asynccontextmanager
        async def lifespan(_: Starlette) -> AsyncIterator[None]:
            async with session_manager.run():
                yield

        mount_path = path if path.startswith("/") else f"/{path}"
        expected_token = bearer_token.encode("utf-8") if bearer_token else b""

        async def handle_request(scope: Any, receive: Any, send: Any) -> None:
            incoming_id: str | None = None
            for key, value in scope.get("headers", ()):
                if key.lower() == b"x-request-id":
                    candidate = value.decode("latin-1").strip()
                    if 1 <= len(candidate) <= 128 and all(33 <= ord(ch) <= 126 for ch in candidate):
                        incoming_id = candidate
                    break
            request_id = incoming_id or str(uuid4())
            token = set_request_id(request_id)

            async def send_with_request_id(message: MutableMapping[str, Any]) -> None:
                if message["type"] == "http.response.start":
                    headers = [
                        (k, v)
                        for k, v in message.get("headers", ())
                        if k.lower() != b"x-request-id"
                    ]
                    headers.append((b"x-request-id", request_id.encode("ascii")))
                    message = {**message, "headers": headers}
                await send(message)

            try:
                if bearer_token:
                    request = Request(scope, receive=receive)
                    authorization = request.headers.get("authorization", "")
                    scheme, _, value = authorization.partition(" ")
                    presented = value.encode("utf-8")
                    if scheme.lower() != "bearer" or not hmac.compare_digest(
                        presented, expected_token
                    ):
                        response = JSONResponse(
                            {"detail": "Missing or invalid bearer token"},
                            status_code=401,
                            headers={
                                "WWW-Authenticate": "Bearer",
                                "X-Request-ID": request_id,
                            },
                        )
                        await response(scope, receive, send_with_request_id)
                        return
                await session_manager.handle_request(scope, receive, send_with_request_id)
                if self.client_guards is not None and scope.get("method") == "DELETE":
                    ended = Request(scope).headers.get(MCP_SESSION_ID_HEADER)
                    if ended:  # the client closed its MCP session: release its guard
                        self.client_guards.release(ended)
            finally:
                reset_request_id(token)

        methods = {"GET", "POST", "DELETE"}
        if token_verifier is None:
            return Starlette(
                routes=[_ExactASGIRoute(mount_path, handle_request, methods)],
                lifespan=lifespan,
            )
        if bearer_token:
            raise ValueError("Use either the static bearer token or OAuth, not both")
        if not resource_url or not authorization_servers:
            raise ValueError("OAuth needs the gateway's resource URL and an authorization server")
        resource = AnyHttpUrl(resource_url)
        protected = RequireAuthMiddleware(
            handle_request, list(required_scopes), build_resource_metadata_url(resource)
        )
        metadata = create_protected_resource_routes(
            resource,
            [AnyHttpUrl(server) for server in authorization_servers],
            scopes_supported=list(required_scopes) or None,
            resource_name=self.name,
        )
        return Starlette(
            routes=[_ExactASGIRoute(mount_path, protected, methods), *metadata],
            middleware=[
                Middleware(
                    AuthenticationMiddleware,
                    backend=BearerAuthBackend(token_verifier, resource_server_url=resource),
                ),
                Middleware(AuthContextMiddleware),
            ],
            lifespan=lifespan,
        )
