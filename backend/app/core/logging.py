import json
import logging
import re
from collections.abc import Mapping
from contextvars import ContextVar, Token
from datetime import UTC, datetime
from typing import Any
from uuid import uuid4

REQUEST_ID_HEADER = "X-Request-ID"
TEXT_LOG_FORMAT = "%(asctime)s %(levelname)s %(name)s %(message)s"

SENSITIVE_KEY_PATTERN = re.compile(
    r"(authorization|api[-_]?key|access[-_]?token|refresh[-_]?token|password|secret|private[-_]?key)",
    re.IGNORECASE,
)

_request_id_var: ContextVar[str | None] = ContextVar("asgp_request_id", default=None)
_session_id_var: ContextVar[str | None] = ContextVar("asgp_session_id", default=None)
_decision_var: ContextVar[str | None] = ContextVar("asgp_decision", default=None)
_deciding_layer_var: ContextVar[str | None] = ContextVar("asgp_deciding_layer", default=None)


def get_request_id() -> str | None:
    return _request_id_var.get()


def normalize_request_id(raw: str | None) -> str:
    """Reuse a safe incoming request ID or generate a fresh UUID4."""
    if raw is not None:
        candidate = raw.strip()
        if 1 <= len(candidate) <= 128 and all(33 <= ord(ch) <= 126 for ch in candidate):
            return candidate
    return str(uuid4())


def bind_log_context(
    *,
    request_id: str | None = None,
    session_id: str | None = None,
    decision: str | None = None,
    deciding_layer: str | None = None,
) -> list[tuple[ContextVar[str | None], Token[str | None]]]:
    tokens: list[tuple[ContextVar[str | None], Token[str | None]]] = []
    if request_id is not None:
        tokens.append((_request_id_var, _request_id_var.set(request_id)))
    if session_id is not None:
        tokens.append((_session_id_var, _session_id_var.set(session_id)))
    if decision is not None:
        tokens.append((_decision_var, _decision_var.set(decision)))
    if deciding_layer is not None:
        tokens.append((_deciding_layer_var, _deciding_layer_var.set(deciding_layer)))
    return tokens


def reset_log_context(tokens: list[tuple[ContextVar[str | None], Token[str | None]]]) -> None:
    for var, token in reversed(tokens):
        var.reset(token)


def redact(value: Any, *, _depth: int = 0) -> Any:
    """Create a bounded safe representation for logs and Phase 2 audit storage."""
    if _depth >= 8:
        return "[REDACTED:MAX_DEPTH]"
    if isinstance(value, Mapping):
        return {
            str(key): (
                "[REDACTED]"
                if SENSITIVE_KEY_PATTERN.search(str(key))
                else redact(item, _depth=_depth + 1)
            )
            for key, item in value.items()
        }
    if isinstance(value, list):
        return [redact(item, _depth=_depth + 1) for item in value[:100]]
    if isinstance(value, tuple):
        return tuple(redact(item, _depth=_depth + 1) for item in value[:100])
    if isinstance(value, str) and len(value) > 256:
        return f"{value[:256]}[TRUNCATED]"
    return value


class JsonLogFormatter(logging.Formatter):
    """Single-line structured JSON formatter for production log aggregation."""

    def format(self, record: logging.LogRecord) -> str:
        payload: dict[str, Any] = {
            "timestamp": datetime.fromtimestamp(record.created, tz=UTC).isoformat(),
            "level": record.levelname,
            "logger": record.name,
            "message": record.getMessage(),
            "request_id": getattr(record, "request_id", None) or _request_id_var.get(),
            "session_id": getattr(record, "session_id", None) or _session_id_var.get(),
            "decision": getattr(record, "decision", None) or _decision_var.get(),
            "deciding_layer": getattr(record, "deciding_layer", None)
            or _deciding_layer_var.get(),
        }
        if record.exc_info:
            payload["exception"] = self.formatException(record.exc_info)
        return json.dumps(payload, default=str)


def configure_logging(level: str, *, log_format: str = "text") -> None:
    resolved_level = getattr(logging, level.upper(), logging.INFO)
    formatter: logging.Formatter = (
        JsonLogFormatter()
        if log_format.strip().lower() == "json"
        else logging.Formatter(TEXT_LOG_FORMAT)
    )
    root = logging.getLogger()
    root.setLevel(resolved_level)
    if not root.handlers:
        handler = logging.StreamHandler()
        handler.setFormatter(formatter)
        root.addHandler(handler)
    else:
        for handler in root.handlers:
            handler.setFormatter(formatter)


class RequestIDMiddleware:
    """Pure ASGI middleware that binds X-Request-ID to contextvars and response headers."""

    def __init__(self, app: Any) -> None:
        self.app = app

    async def __call__(self, scope: dict[str, Any], receive: Any, send: Any) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        incoming: str | None = None
        for key, value in scope.get("headers", ()):
            if key.lower() == b"x-request-id":
                incoming = value.decode("latin-1")
                break
        request_id = normalize_request_id(incoming)
        tokens = bind_log_context(request_id=request_id)

        async def send_wrapper(message: dict[str, Any]) -> None:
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
            await self.app(scope, receive, send_wrapper)
        finally:
            reset_log_context(tokens)
