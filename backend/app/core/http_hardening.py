"""Pure ASGI HTTP hardening middlewares: security headers, body size limits, and timeouts."""

import json
import logging
from typing import Any

import anyio

JSON_CSP = "default-src 'none'; frame-ancestors 'none'"
HSTS_VALUE = "max-age=31536000; includeSubDomains"

_logger = logging.getLogger(__name__)


def _is_json_content_type(raw_headers: list[tuple[bytes, bytes]]) -> bool:
    for name, value in raw_headers:
        if name.lower() == b"content-type":
            media = value.decode("latin-1").partition(";")[0].strip().lower()
            return media == "application/json" or media.endswith("+json")
    return False


def _parse_content_length(raw_headers: list[tuple[bytes, bytes]]) -> int | None:
    values = [value for name, value in raw_headers if name.lower() == b"content-length"]
    if not values:
        return None
    parsed: list[int] = []
    for raw in values:
        text = raw.decode("latin-1").strip()
        if not text or not text.isascii() or not text.isdigit():
            raise ValueError("Invalid Content-Length header")
        parsed.append(int(text))
    if len(set(parsed)) > 1:
        raise ValueError("Conflicting Content-Length headers")
    return parsed[0]


async def _send_json(send: Any, status: int, detail: str) -> None:
    body = json.dumps({"detail": detail}).encode("utf-8")
    await send(
        {
            "type": "http.response.start",
            "status": status,
            "headers": [
                (b"content-type", b"application/json"),
                (b"content-length", str(len(body)).encode("ascii")),
            ],
        }
    )
    await send({"type": "http.response.body", "body": body})


class SecurityHeadersMiddleware:
    """Attach baseline security headers (plus JSON CSP and optional HSTS) to every response."""

    def __init__(self, app: Any, *, hsts_enabled: bool = False) -> None:
        self.app = app
        self.hsts_enabled = hsts_enabled

    async def __call__(self, scope: dict[str, Any], receive: Any, send: Any) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        async def send_wrapper(message: dict[str, Any]) -> None:
            if message["type"] == "http.response.start":
                headers = list(message.get("headers", []))
                present = {name.lower() for name, _ in headers}
                defaults = [
                    (b"x-content-type-options", b"nosniff"),
                    (b"referrer-policy", b"no-referrer"),
                    (b"x-frame-options", b"DENY"),
                ]
                if _is_json_content_type(headers):
                    defaults.append((b"content-security-policy", JSON_CSP.encode("ascii")))
                if self.hsts_enabled:
                    defaults.append((b"strict-transport-security", HSTS_VALUE.encode("ascii")))
                for key, value in defaults:
                    if key not in present:
                        headers.append((key, value))
                message = {**message, "headers": headers}
            await send(message)

        await self.app(scope, receive, send_wrapper)


class RequestLimitMiddleware:
    """Enforce request body size limits before JSON/Pydantic parsing and bound request duration."""

    def __init__(self, app: Any, *, max_body_bytes: int, timeout_seconds: float) -> None:
        self.app = app
        self.max_body_bytes = max_body_bytes
        self.timeout_seconds = timeout_seconds

    async def __call__(self, scope: dict[str, Any], receive: Any, send: Any) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        raw_headers = list(scope.get("headers", []))
        try:
            declared_length = _parse_content_length(raw_headers)
        except ValueError as error:
            await _send_json(send, 400, str(error))
            return

        if declared_length is not None and declared_length > self.max_body_bytes:
            await _send_json(send, 413, "Request body too large")
            return

        has_te = any(name.lower() == b"transfer-encoding" for name, _ in raw_headers)
        method = scope.get("method", "GET").upper()
        may_have_body = (
            (declared_length is not None and declared_length > 0)
            or has_te
            or method in {"POST", "PUT", "PATCH"}
        )

        response_started = False

        async def send_wrapper(message: dict[str, Any]) -> None:
            nonlocal response_started
            if message["type"] == "http.response.start":
                response_started = True
            await send(message)

        try:
            with anyio.fail_after(self.timeout_seconds):
                if may_have_body:
                    buffered: list[dict[str, Any]] = []
                    total = 0
                    while True:
                        message = await receive()
                        if message["type"] == "http.disconnect":
                            return
                        if message["type"] == "http.request":
                            chunk = message.get("body", b"")
                            total += len(chunk)
                            if total > self.max_body_bytes:
                                await _send_json(send, 413, "Request body too large")
                                return
                            buffered.append(message)
                            if not message.get("more_body", False):
                                break
                        else:
                            buffered.append(message)

                    index = 0

                    async def replay_receive() -> dict[str, Any]:
                        nonlocal index
                        if index < len(buffered):
                            item = buffered[index]
                            index += 1
                            return item
                        return await receive()

                    await self.app(scope, replay_receive, send_wrapper)
                else:
                    await self.app(scope, receive, send_wrapper)
        except TimeoutError:
            if not response_started:
                await _send_json(send, 504, "Request timed out")
            else:
                _logger.warning("Request timed out after response had already started")
