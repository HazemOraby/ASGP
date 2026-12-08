"""Signed intent tokens (DESIGN.md §6 step 1, §19 "Intent token").

After a human confirms a scope, the gateway signs ``(session, anchor version, anchor hash,
confirmed_by, expiry, token id)`` with its own Ed25519 key. SDK adapters and the MCP gateway
carry the token on every tool call; the pipeline verifies it before any other rule, so a call
can only be authorized against the exact scope a human confirmed. Anyone holding the public key
can verify a token offline.

Format: ``v1.<base64url(canonical JSON payload)>.<base64url(signature)>``.
"""

import base64
import binascii
import hashlib
import json
import logging
import re
import secrets
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import (
    Ed25519PrivateKey,
    Ed25519PublicKey,
)

from app.core.audit_export import sign_export
from app.core.canonical import canonical_json
from app.domain.intents import IntentToken
from app.domain.sessions import Session

logger = logging.getLogger(__name__)
VERSION = "v1"
_KID_PATTERN = re.compile(r"^[A-Za-z0-9._-]{1,64}$")

RENEWABLE_TOKEN_CODES = frozenset({"INTENT_TOKEN_EXPIRED", "INTENT_TOKEN_STALE"})
"""Token blocks that time or the user's own intent change cause, and that only the owner's
re-issued token lifts (ASGP-28). They still BLOCK, but they say nothing about the agent's
behaviour, so they neither raise session risk nor count toward ending the session. Forged,
malformed, missing or other-session tokens are not in this set and are treated as usual."""


def _b64e(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def _b64d(text: str) -> bytes:
    return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))


def _pub_b64(public_key: Ed25519PublicKey) -> str:
    raw = public_key.public_bytes(
        encoding=serialization.Encoding.Raw, format=serialization.PublicFormat.Raw
    )
    return base64.b64encode(raw).decode("ascii")


def _derive_kid(public_key: Ed25519PublicKey) -> str:
    raw = public_key.public_bytes(
        encoding=serialization.Encoding.Raw, format=serialization.PublicFormat.Raw
    )
    return hashlib.sha256(raw).hexdigest()[:16]


def _load_seed(b64_text: str) -> Ed25519PrivateKey:
    try:
        seed = base64.b64decode(b64_text, validate=True)
    except (binascii.Error, ValueError) as error:
        raise ValueError("ASGP_INTENT_SIGNING_KEY must be base64") from error
    if len(seed) != 32:
        raise ValueError("ASGP_INTENT_SIGNING_KEY must decode to a 32-byte seed")
    return Ed25519PrivateKey.from_private_bytes(seed)


def _parse_key_spec(spec: str) -> list[tuple[str | None, str]]:
    entries: list[tuple[str | None, str]] = []
    for raw in spec.replace(";", ",").split(","):
        item = raw.strip()
        if not item:
            continue
        if ":" in item:
            kid, key_b64 = (part.strip() for part in item.split(":", 1))
            if not _KID_PATTERN.match(kid):
                raise ValueError("Intent signing key id must match ^[A-Za-z0-9._-]{1,64}$")
            if not key_b64:
                raise ValueError("Intent signing key entry is missing its base64 seed")
            entries.append((kid, key_b64))
        else:
            entries.append((None, item))
    return entries


@dataclass(frozen=True)
class ActivePublicKey:
    kid: str
    public_key_b64: str
    algorithm: str = "Ed25519"


@dataclass(frozen=True)
class TokenCheck:
    valid: bool
    code: str


class IntentTokenService:
    def __init__(
        self,
        signing_key_b64: str = "",
        ttl_seconds: int = 3600,
        *,
        previous_signing_keys: str = "",
    ) -> None:
        primary_entries = _parse_key_spec(signing_key_b64)
        extra_entries = _parse_key_spec(previous_signing_keys)

        if primary_entries:
            first_kid, first_b64 = primary_entries[0]
            self._key = _load_seed(first_b64)
            self._public = self._key.public_key()
            self._current_kid = first_kid or _derive_kid(self._public)
            verify_specs = [*primary_entries[1:], *extra_entries]
        else:
            logger.warning(
                "ASGP_INTENT_SIGNING_KEY is not set: using an ephemeral intent signing key. "
                "Issued intent tokens become invalid when the gateway restarts."
            )
            self._key = Ed25519PrivateKey.generate()
            self._public = self._key.public_key()
            self._current_kid = _derive_kid(self._public)
            verify_specs = extra_entries

        self._verify_keys: dict[str, Ed25519PublicKey] = {self._current_kid: self._public}
        for raw_kid, key_b64 in verify_specs:
            pub = _load_seed(key_b64).public_key()
            kid = raw_kid or _derive_kid(pub)
            if kid in self._verify_keys:
                raise ValueError(f"Duplicate intent signing key id: {kid}")
            self._verify_keys[kid] = pub

        self._active_public_keys = tuple(
            ActivePublicKey(kid=kid, public_key_b64=_pub_b64(pub))
            for kid, pub in self._verify_keys.items()
        )
        self.ttl = timedelta(seconds=ttl_seconds)

    @property
    def current_kid(self) -> str:
        return self._current_kid

    @property
    def public_key_b64(self) -> str:
        return _pub_b64(self._public)

    @property
    def active_public_keys(self) -> tuple[ActivePublicKey, ...]:
        return self._active_public_keys

    def sign_audit_export(self, document: dict[str, Any]) -> dict[str, Any]:
        """Sign an audit export with the current key (ASGP-86). The export domain prefix
        (``asgp-audit-export/v1``) keeps it from ever verifying as an intent token."""
        return sign_export(document, self._key, self._current_kid)

    def issue(self, session: Session, *, now: datetime | None = None) -> IntentToken:
        issued = now or datetime.now(UTC)
        expires = issued + self.ttl
        payload = {
            "ah": session.intent_anchor_hash,
            "cb": session.confirmed_by,
            "exp": int(expires.timestamp()),
            "iat": int(issued.timestamp()),
            "jti": secrets.token_urlsafe(12),
            "kid": self._current_kid,
            "sid": str(session.session_id),
            "ver": session.anchor_version,
        }
        body = canonical_json(payload)
        signature = self._key.sign(VERSION.encode() + b"." + body)
        return IntentToken(
            token=f"{VERSION}.{_b64e(body)}.{_b64e(signature)}",
            session_id=session.session_id,
            anchor_version=session.anchor_version,
            anchor_hash=session.intent_anchor_hash,
            expires_at=datetime.fromtimestamp(payload["exp"], UTC),
            public_key=self.public_key_b64,
            kid=self._current_kid,
        )

    def verify(self, token: str | None, session: Session) -> TokenCheck:
        if not token:
            return TokenCheck(False, "INTENT_TOKEN_MISSING")
        parts = token.split(".")
        if len(parts) != 3 or parts[0] != VERSION:
            return TokenCheck(False, "INTENT_TOKEN_MALFORMED")
        try:
            body, signature = _b64d(parts[1]), _b64d(parts[2])
            payload = json.loads(body)
        except (binascii.Error, ValueError):
            return TokenCheck(False, "INTENT_TOKEN_MALFORMED")
        if not isinstance(payload, dict):
            return TokenCheck(False, "INTENT_TOKEN_MALFORMED")
        kid = payload.get("kid")
        # Tokens issued before key IDs were introduced have no kid. They remain
        # valid only when signed by the current key; a token signed by any
        # other key still fails closed as an invalid signature.
        verify_key = (
            self._public if not isinstance(kid, str) or not kid else self._verify_keys.get(kid)
        )
        if verify_key is None:
            return TokenCheck(False, "INTENT_TOKEN_UNKNOWN_KEY")
        try:
            verify_key.verify(signature, VERSION.encode() + b"." + body)
        except InvalidSignature:
            return TokenCheck(False, "INTENT_TOKEN_INVALID_SIGNATURE")
        if payload.get("sid") != str(session.session_id):
            return TokenCheck(False, "INTENT_TOKEN_SESSION_MISMATCH")
        expires = payload.get("exp")
        if not isinstance(expires, int) or expires <= int(datetime.now(UTC).timestamp()):
            return TokenCheck(False, "INTENT_TOKEN_EXPIRED")
        if (
            payload.get("ver") != session.anchor_version
            or payload.get("ah") != session.intent_anchor_hash
        ):
            return TokenCheck(False, "INTENT_TOKEN_STALE")
        return TokenCheck(True, "INTENT_TOKEN_VALID")
