"""Gateway configuration (JSON file). Secrets come from environment variables, never the file."""

import json
import os
import re
from pathlib import Path
from typing import Literal
from urllib.parse import urlsplit

from pydantic import BaseModel, ConfigDict, Field, model_validator


class UpstreamServer(BaseModel):
    """An MCP server the gateway fronts. Either a stdio command or a Streamable HTTP URL."""

    model_config = ConfigDict(extra="forbid")

    name: str = Field(pattern=r"^[a-zA-Z][a-zA-Z0-9_-]*$", max_length=60)
    command: str | None = None
    args: list[str] = Field(default_factory=list)
    env: dict[str, str] = Field(default_factory=dict)
    url: str | None = None
    headers: dict[str, str] = Field(default_factory=dict)
    timeout_seconds: float = Field(default=10, gt=0, le=120)
    call_timeout_seconds: float = Field(default=300, gt=0, le=3600)

    @model_validator(mode="after")
    def one_transport(self) -> "UpstreamServer":
        if (self.command is None) == (self.url is None):
            raise ValueError(f"Upstream '{self.name}' needs exactly one of command or url")
        if self.url is not None:
            parts = urlsplit(self.url)
            if (
                parts.scheme not in {"http", "https"}
                or not parts.hostname
                or parts.username is not None
                or parts.password is not None
            ):
                raise ValueError(f"Upstream '{self.name}' needs an HTTP(S) URL without credentials")
        elif self.headers:
            raise ValueError(f"Upstream '{self.name}' headers require a URL")
        for header, template in self.headers.items():
            if not re.fullmatch(r"[A-Za-z0-9-]+", header) or not re.fullmatch(
                r"(?:Bearer )?\$\{[A-Za-z_][A-Za-z0-9_]*\}", template
            ):
                raise ValueError(
                    f"Upstream '{self.name}' headers must reference environment variables"
                )
        return self

    def resolved_headers(self) -> dict[str, str]:
        resolved = {}
        for name, template in self.headers.items():
            variable = template[template.index("${") + 2 : -1]
            value = os.getenv(variable)
            if not value:
                raise ValueError(f"Set {variable} for upstream '{self.name}'")
            resolved[name] = template.replace("${" + variable + "}", value)
        return resolved


class ToolPolicy(BaseModel):
    """How a tool is registered in ASGP when ``register_tools`` is on."""

    model_config = ConfigDict(extra="forbid")

    sensitivity: Literal["low", "medium", "high", "critical"] = "medium"
    category: Literal["read", "write", "external", "delete", "payment", "admin", "other"] = "other"
    description: str | None = None
    path_parameters: list[str] | None = None
    destination_parameters: list[str] | None = None


_LOCAL_HOSTS = {"127.0.0.1", "localhost", "::1"}

SigningAlgorithm = Literal[
    "RS256", "RS384", "RS512", "PS256", "PS384", "PS512", "ES256", "ES384", "ES512"
]


class OAuthSettings(BaseModel):
    """The authorization server whose JWT access tokens the gateway accepts (ASGP-23)."""

    model_config = ConfigDict(extra="forbid")

    issuer: str = Field(min_length=1)
    """The authorization server's issuer; a token's ``iss`` must equal it."""
    jwks_url: str
    """Where the authorization server publishes its signing keys (JWKS)."""
    resource_url: str
    """This gateway's public MCP URL (e.g. ``https://gateway.example/mcp``); a token's ``aud``
    must contain it, so tokens issued for other services are refused (RFC 8707)."""
    authorization_servers: list[str] | None = None
    """Advertised in the protected resource metadata; defaults to ``[issuer]``."""
    required_scopes: list[str] = Field(default_factory=list)
    algorithms: list[SigningAlgorithm] = Field(
        default_factory=lambda: list[SigningAlgorithm](["RS256", "ES256"]), min_length=1
    )
    """Accepted signing algorithms: asymmetric only, never ``none`` or HMAC."""
    leeway_seconds: int = Field(default=30, ge=0, le=300)
    jwks_cache_seconds: float = Field(default=300, gt=0, le=86_400)

    @model_validator(mode="after")
    def safe_urls(self) -> "OAuthSettings":
        jwks = urlsplit(self.jwks_url)
        if jwks.scheme != "https" and not (jwks.scheme == "http" and jwks.hostname in _LOCAL_HOSTS):
            raise ValueError("oauth.jwks_url must use https (http only on a loopback host)")
        if urlsplit(self.resource_url).scheme not in {"http", "https"}:
            raise ValueError("oauth.resource_url must be an http(s) URL")
        return self

    @property
    def advertised_servers(self) -> list[str]:
        return self.authorization_servers or [self.issuer]


class ASGPConnection(BaseModel):
    model_config = ConfigDict(extra="forbid")

    base_url: str = "http://127.0.0.1:8000"
    session_id: str | None = None
    agent_key_env: str = "ASGP_AGENT_KEY"
    admin_key_env: str = "ASGP_ADMIN_KEY"
    intent_token_env: str = "ASGP_INTENT_TOKEN"
    intent_token_file: str | None = None
    """A file holding the intent token, read again on every call, so the session owner can renew
    an expired or stale token by replacing the file, without restarting the MCP host. Takes
    precedence over ``intent_token_env``."""
    intent_token_file_env: str = "ASGP_INTENT_TOKEN_FILE"
    """Environment variable naming the token file; overrides ``intent_token_file``."""
    session_id_env: str = "ASGP_SESSION_ID"
    approval_timeout_seconds: float = Field(default=120, gt=0, le=3600)
    approval_poll_seconds: float = Field(default=2, gt=0, le=60)
    """How often the gateway checks a pending approval (and sends a progress notification)."""
    approval_max_unavailable_polls: int = Field(default=5, ge=1, le=100)
    """Approval checks in a row that may fail because ASGP is unreachable before the wait ends
    with ``ASGP_UNAVAILABLE``; the wait also ends at ``approval_timeout_seconds``."""
    max_blocks: int = Field(default=5, ge=1)
    max_unavailable: int = Field(default=10, ge=1)
    """Consecutive calls ASGP could not verify (outage, rate limit) before the run is stopped."""
    timeout_seconds: float = Field(default=20, gt=0, le=120)
    """How long one ASGP request may take. Keep it longer than the backend's judge timeout
    (``ASGP_JUDGE_TIMEOUT_SECONDS``, 10 s by default) plus the other stages, or a slow judge call
    fails closed here while the backend still records a decision (ASGP-99)."""
    max_retries: int = Field(default=2, ge=0, le=10)
    """Retries for connection errors, ``5xx`` and ``429`` before a call fails closed."""
    max_retry_after_seconds: float = Field(default=10, ge=0, le=120)
    """Longest ``Retry-After`` the gateway waits for; a longer one fails the call at once."""

    def resolved_intent_token_file(self) -> str | None:
        return os.getenv(self.intent_token_file_env) or self.intent_token_file

    def resolved_session_id(self) -> str:
        session_id = os.getenv(self.session_id_env) or self.session_id
        if not session_id:
            raise ValueError(f"Set {self.session_id_env} or asgp.session_id in the config")
        return session_id


class GatewayConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")

    asgp: ASGPConnection = Field(default_factory=ASGPConnection)
    upstreams: list[UpstreamServer] = Field(min_length=1)
    tools: dict[str, ToolPolicy] = Field(default_factory=dict)
    register_tools: bool = False
    expose: Literal["registered", "all"] = "registered"
    """``registered``: advertise only tools registered in ASGP. ``all``: every upstream tool."""
    tools_refresh_seconds: float = Field(default=30, gt=0, le=3600)
    scan_results: bool = True
    tool_lock_file: str | None = None
    transport: Literal["stdio", "streamable-http"] = "stdio"
    host: str = "127.0.0.1"
    port: int = Field(default=8090, ge=1, le=65535)
    path: str = Field(default="/mcp", pattern=r"^/[a-zA-Z0-9/_-]*$")
    bearer_token_env: str = "ASGP_GATEWAY_BEARER_TOKEN"
    client_auth: Literal["static", "oauth"] = "static"
    """How Streamable-HTTP clients authenticate (ASGP-23). ``static``: the shared bearer token in
    ``bearer_token_env``. ``oauth``: JWT access tokens from the authorization server in
    ``oauth`` (docs/design/GATEWAY_OAUTH.md)."""
    oauth: "OAuthSettings | None" = None
    per_client_sessions: bool = False
    """Streamable-HTTP only (ASGP-20): each client names its own ASGP session and intent token in
    the ``X-ASGP-Session`` / ``X-ASGP-Intent-Token`` headers and gets its own guard, instead of
    every client sharing ``asgp.session_id``. Calls without usable headers are blocked."""
    client_session_idle_seconds: float = Field(default=1800, gt=0, le=86_400)
    """A client's guard is released after this long without a tool call."""
    max_client_sessions: int = Field(default=1000, ge=1, le=100_000)
    """Most client guards kept at once; beyond it the least recently used one is released."""

    @model_validator(mode="after")
    def unique_upstreams(self) -> "GatewayConfig":
        names = [upstream.name for upstream in self.upstreams]
        if len(names) != len(set(names)):
            raise ValueError("Upstream names must be unique")
        return self

    @model_validator(mode="after")
    def oauth_settings_present(self) -> "GatewayConfig":
        if self.client_auth == "oauth" and self.oauth is None:
            raise ValueError('client_auth "oauth" needs the "oauth" settings')
        return self

    @classmethod
    def load(cls, path: str | Path) -> "GatewayConfig":
        return cls.model_validate(json.loads(Path(path).read_text(encoding="utf-8")))
