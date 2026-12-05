"""Regression coverage for the documented bare-key deployment upgrade."""

import base64
import json
from types import SimpleNamespace
from uuid import uuid4

from app.core.canonical import canonical_json
from app.services.intent_tokens import IntentTokenService
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey


def test_bare_key_keeps_derived_id_through_documented_rotation():
    old_seed = base64.b64encode(bytes([31]) * 32).decode()
    new_seed = base64.b64encode(bytes([32]) * 32).decode()
    session = SimpleNamespace(
        session_id=uuid4(),
        intent_anchor_hash="a" * 64,
        confirmed_by="owner",
        anchor_version=1,
    )
    original = IntentTokenService(old_seed)
    old_token = original.issue(session).token
    overlap = IntentTokenService(old_seed, previous_signing_keys=f"k2:{new_seed}")
    assert overlap.current_kid == original.current_kid
    assert overlap.verify(old_token, session).valid
    switched = IntentTokenService(f"k2:{new_seed},{old_seed}")
    assert switched.verify(old_token, session).valid
    assert (
        IntentTokenService(f"k2:{new_seed}").verify(old_token, session).code
        == "INTENT_TOKEN_UNKNOWN_KEY"
    )

    parts = old_token.split(".")
    payload = json.loads(base64.urlsafe_b64decode(parts[1] + "=" * (-len(parts[1]) % 4)))
    payload.pop("kid")
    body = canonical_json(payload)

    def encode(data):
        return base64.urlsafe_b64encode(data).rstrip(b"=").decode()

    for seed, valid in [(old_seed, True), (new_seed, False)]:
        key = Ed25519PrivateKey.from_private_bytes(base64.b64decode(seed))
        legacy = f"v1.{encode(body)}.{encode(key.sign(b'v1.' + body))}"
        result = overlap.verify(legacy, session)
        assert result.valid is valid
        if not valid:
            assert result.code == "INTENT_TOKEN_INVALID_SIGNATURE"
