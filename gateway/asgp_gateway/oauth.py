"""OAuth access tokens for the Streamable-HTTP gateway (ASGP-23, docs/design/GATEWAY_OAUTH.md).

The gateway is an OAuth 2.1 resource server: it accepts JWT access tokens (RFC 9068) issued by an
external authorization server and checks them locally on every request. That covers the
signature (against the server's published keys), the issuer, the audience (this gateway's resource
URL), expiry and not-before. Any failure, including keys that cannot be fetched, means "no
token", so the request is refused with ``401`` (fail closed).

A token only authenticates the MCP client to the gateway. What the client may do is still
decided by ASGP, against the human-confirmed intent of the session the call runs in.
"""

import asyncio
import logging
import math
import time
from collections.abc import Callable
from typing import Any

import httpx
import jwt
from mcp.server.auth.provider import AccessToken

from asgp_gateway.config import OAuthSettings

logger = logging.getLogger(__name__)

MIN_REFETCH_SECONDS = 30.0
"""A token with an unknown key ID refetches the key set at most this often."""


def _scopes(claims: dict[str, Any]) -> list[str]:
    scope = claims.get("scope")
    if isinstance(scope, str):
        return scope.split()
    scp = claims.get("scp")
    if isinstance(scp, list):
        return [str(item) for item in scp]
    if isinstance(scp, str):
        return scp.split()
    return []


class JWTTokenVerifier:
    """``mcp`` ``TokenVerifier`` for JWT access tokens from one authorization server."""

    def __init__(
        self,
        settings: OAuthSettings,
        *,
        http: httpx.AsyncClient | None = None,
        clock: Callable[[], float] = time.time,
    ) -> None:
        self.settings = settings
        self._http = http
        self._clock = clock
        self._keys: dict[str | None, jwt.PyJWK] = {}
        self._fetched_at = -math.inf
        self._lock = asyncio.Lock()

    async def verify_token(self, token: str) -> AccessToken | None:
        try:
            header = jwt.get_unverified_header(token)
        except jwt.PyJWTError:
            logger.info("Refused a client token: not a JWT")
            return None
        algorithm = header.get("alg")
        if algorithm not in self.settings.algorithms:
            logger.info("Refused a client token: algorithm %r is not accepted", algorithm)
            return None
        key = await self._signing_key(header.get("kid"))
        if key is None:
            logger.info("Refused a client token: no signing key %r", header.get("kid"))
            return None
        try:
            claims = jwt.decode(
                token,
                key.key,
                algorithms=[algorithm],
                audience=self.settings.resource_url,
                issuer=self.settings.issuer,
                leeway=self.settings.leeway_seconds,
                options={"require": ["exp", "iss", "aud"]},
            )
        except jwt.PyJWTError as error:  # bad signature, expired, wrong audience or issuer
            logger.info("Refused a client token: %s", type(error).__name__)
            return None
        subject = claims.get("sub")
        return AccessToken(
            token=token,
            client_id=str(claims.get("client_id") or claims.get("azp") or subject or ""),
            scopes=_scopes(claims),
            expires_at=int(claims["exp"]),
            resource=self.settings.resource_url,  # jwt.decode checked it is in ``aud``
            subject=str(subject) if subject is not None else None,
            claims={"iss": claims["iss"]},
        )

    async def _signing_key(self, kid: str | None) -> jwt.PyJWK | None:
        now = self._clock()
        expired = now - self._fetched_at >= self.settings.jwks_cache_seconds
        unknown = kid not in self._keys and now - self._fetched_at >= MIN_REFETCH_SECONDS
        if expired or unknown:
            await self._refresh(now)
        if kid is None and len(self._keys) == 1:  # a key set with a single key may omit kids
            return next(iter(self._keys.values()))
        return self._keys.get(kid)

    async def _refresh(self, now: float) -> None:
        async with self._lock:
            if self._fetched_at == now:
                return
            self._fetched_at = now  # also on failure: a broken server is not hammered
            try:
                if self._http is not None:
                    response = await self._http.get(self.settings.jwks_url, timeout=5)
                else:
                    async with httpx.AsyncClient(timeout=5) as http:
                        response = await http.get(self.settings.jwks_url)
                response.raise_for_status()
                key_set = jwt.PyJWKSet.from_dict(response.json())
            except Exception as error:  # keep the last good keys; unknown keys still fail
                logger.warning("Could not read the OAuth signing keys: %s", type(error).__name__)
                return
            keys: dict[str | None, jwt.PyJWK] = {}
            for key in key_set.keys:
                if key.key_type == "oct":  # shared secrets are never accepted
                    continue
                keys[key.key_id] = key
            self._keys = keys
