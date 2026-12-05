"""Per-client ASGP sessions for the Streamable-HTTP gateway (ASGP-20).

One gateway process can serve several MCP clients over HTTP. In per-client mode each client
names its own ASGP session and intent token in two request headers:

- ``X-ASGP-Session``: the ASGP session ID a human confirmed for this client;
- ``X-ASGP-Intent-Token``: that session's signed intent token.

The gateway keeps one ``ToolGuard`` per ASGP session, so blocks, run termination, approvals and
the audit trail of one client never affect another. Fail closed: a call without usable headers
is blocked and never reaches ASGP or the upstream.

A guard belongs to one client: it is keyed by the ASGP session, the intent token and, with OAuth,
the authenticated client (ASGP-73). A request with another token or from another OAuth client
gets its own guard, so it can never change, borrow or exhaust the guard of a client that shares
the session ID (a forged token used to overwrite the victim's token, end its run through blocks,
or race it for its valid token). An MCP session (``mcp-session-id``) stays bound to the ASGP
session it first used; a request that names another ASGP session on the same MCP session is
blocked. On its own MCP session a client may send a renewed token (ASGP-28) without
reconnecting: its guard, with its block count, moves to the new token. Guards are dropped
when their MCP sessions end (``DELETE``), after ``idle_seconds`` without a call, or, beyond
``max_sessions``, least recently used first.
"""

import base64
import binascii
import hashlib
import json
import logging
import threading
import time
from collections import OrderedDict
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from uuid import UUID

from asgp_sdk.guard import ToolGuard
from asgp_sdk.tokens import IntentTokenProvider

logger = logging.getLogger(__name__)

SESSION_HEADER = "x-asgp-session"
TOKEN_HEADER = "x-asgp-intent-token"

SESSION_MISSING = "ASGP_CLIENT_SESSION_MISSING"
SESSION_INVALID = "ASGP_CLIENT_SESSION_INVALID"
SESSION_CHANGED = "ASGP_CLIENT_SESSION_CHANGED"
TOKEN_MISSING = "INTENT_TOKEN_MISSING"
TOKEN_MALFORMED = "INTENT_TOKEN_MALFORMED"
TOKEN_SESSION_MISMATCH = "INTENT_TOKEN_SESSION_MISMATCH"

_Key = tuple[str | None, str, str]
"""(authenticated client, ASGP session ID, SHA-256 of the intent token)."""

GuardFactory = Callable[[str, IntentTokenProvider], ToolGuard]
"""Builds the guard for one ASGP session; the provider returns that client's latest token."""


@dataclass
class _Client:
    guard: ToolGuard
    token: str
    last_used: float
    session_id: str = ""
    mcp_sessions: set[str] = field(default_factory=set)


def _token_session(token: str) -> str | None:
    """The session ID inside an intent token's payload (not verified: ASGP verifies it)."""
    parts = token.split(".")
    if len(parts) != 3 or parts[0] != "v1":
        return None
    try:
        body = base64.urlsafe_b64decode(parts[1] + "=" * (-len(parts[1]) % 4))
        payload = json.loads(body)
    except (binascii.Error, ValueError):
        return None
    sid = payload.get("sid") if isinstance(payload, dict) else None
    return sid if isinstance(sid, str) else None


class ClientGuards:
    """The guards of the connected clients, keyed by ASGP session ID."""

    def __init__(
        self,
        factory: GuardFactory,
        *,
        idle_seconds: float = 1800,
        max_sessions: int = 1000,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self.factory = factory
        self.idle_seconds = idle_seconds
        self.max_sessions = max_sessions
        self._clock = clock
        self._clients: OrderedDict[_Key, _Client] = OrderedDict()
        self._bindings: dict[str, _Key] = {}  # mcp-session-id -> guard key
        self._lock = threading.Lock()

    def __len__(self) -> int:
        return len(self._clients)

    def resolve(
        self,
        headers: Mapping[str, str] | None,
        mcp_session_id: str | None = None,
        principal: str | None = None,
    ) -> ToolGuard | str:
        """The guard for this request's client, or the reason code to block it with.

        ``principal`` is the authenticated HTTP client (the OAuth subject or client ID), or
        ``None`` when every client shares one static bearer token.
        """
        if headers is None:
            return SESSION_MISSING
        lowered = {key.lower(): value for key, value in headers.items()}
        raw_session = (lowered.get(SESSION_HEADER) or "").strip()
        token = (lowered.get(TOKEN_HEADER) or "").strip()
        if not raw_session:
            return SESSION_MISSING
        try:
            session_id = str(UUID(raw_session))
        except ValueError:
            return SESSION_INVALID
        if not token:
            return TOKEN_MISSING
        token_session = _token_session(token)
        if token_session is None:
            return TOKEN_MALFORMED
        if token_session != session_id:
            return TOKEN_SESSION_MISMATCH
        key: _Key = (principal, session_id, hashlib.sha256(token.encode("utf-8")).hexdigest())

        with self._lock:
            now = self._clock()
            self._sweep(now)
            if mcp_session_id is not None:
                bound = self._bindings.get(mcp_session_id)
                if bound is not None and (bound[0], bound[1]) != (principal, session_id):
                    return SESSION_CHANGED
                if bound is not None and bound != key and bound in self._clients:
                    self._renew(bound, key, token)  # a renewed token on the client's own session
            client = self._clients.get(key)
            if client is None:
                client = self._create(key, token, now)
            client.last_used = now
            self._clients.move_to_end(key)
            if mcp_session_id is not None:
                self._bindings[mcp_session_id] = key
                client.mcp_sessions.add(mcp_session_id)
            return client.guard

    def release(self, mcp_session_id: str) -> None:
        """The MCP session ended: forget its binding, and its guard if no session still uses it."""
        with self._lock:
            key = self._bindings.pop(mcp_session_id, None)
            client = self._clients.get(key) if key else None
            if client is None or key is None:
                return
            client.mcp_sessions.discard(mcp_session_id)
            if not client.mcp_sessions:
                self._drop(key)

    # --- internals (called with the lock held) --------------------------------------------

    def _renew(self, old: _Key, new: _Key, token: str) -> None:
        """Move a client's guard to its renewed token, keeping its block count and approvals."""
        client = self._clients.pop(old)
        if new in self._clients:  # that token already has a guard: keep it, retire this one
            for mcp_session_id in client.mcp_sessions:
                self._bindings[mcp_session_id] = new
                self._clients[new].mcp_sessions.add(mcp_session_id)
            return
        client.token = token
        self._clients[new] = client
        for mcp_session_id in client.mcp_sessions:
            self._bindings[mcp_session_id] = new

    def _create(self, key: _Key, token: str, now: float) -> _Client:
        while len(self._clients) >= self.max_sessions:
            oldest = next(iter(self._clients))
            logger.warning("Too many client sessions: dropping the least recently used one")
            self._drop(oldest)
        holder: dict[str, _Client] = {}

        def current_token() -> str:
            return holder["client"].token

        session_id = key[1]
        client = _Client(
            guard=self.factory(session_id, current_token),
            token=token,
            last_used=now,
            session_id=session_id,
        )
        holder["client"] = client
        self._clients[key] = client
        logger.info("New client guard for ASGP session %s", session_id)
        return client

    def _sweep(self, now: float) -> None:
        expired = [
            key
            for key, client in self._clients.items()
            if now - client.last_used > self.idle_seconds
        ]
        for key in expired:
            self._drop(key)

    def _drop(self, key: _Key) -> None:
        client = self._clients.pop(key, None)
        if client is None:
            return
        for mcp_session_id in client.mcp_sessions:
            if self._bindings.get(mcp_session_id) == key:
                del self._bindings[mcp_session_id]
        logger.info("Released client guard for ASGP session %s", client.session_id)
