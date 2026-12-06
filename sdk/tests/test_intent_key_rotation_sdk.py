import base64
import json
import time
from uuid import uuid4

import httpx
import pytest
from asgp_sdk.client import ASGPClient
from asgp_sdk.contracts import IntentPublicKeyEntry, IntentPublicKeyResult
from asgp_sdk.guard import RunTerminated, ToolGuard
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey


def _b64url(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def _pub_b64(priv: Ed25519PrivateKey) -> str:
    raw = priv.public_key().public_bytes(
        encoding=serialization.Encoding.Raw, format=serialization.PublicFormat.Raw
    )
    return base64.b64encode(raw).decode("ascii")


def _make_token(priv: Ed25519PrivateKey, session_id: str, kid: str | None) -> str:
    payload: dict[str, object] = {
        "ah": "0" * 64,
        "cb": "alice",
        "exp": int(time.time()) + 600,
        "iat": int(time.time()),
        "jti": "jti-1",
        "sid": session_id,
        "ver": 1,
    }
    if kid is not None:
        payload["kid"] = kid
    body = json.dumps(payload, separators=(",", ":"), sort_keys=True).encode("utf-8")
    sig = priv.sign(b"v1." + body)
    return f"v1.{_b64url(body)}.{_b64url(sig)}"


def test_sdk_require_intent_selects_public_key_by_kid_and_fails_closed() -> None:
    priv_old = Ed25519PrivateKey.generate()
    priv_new = Ed25519PrivateKey.generate()
    priv_retired = Ed25519PrivateKey.generate()
    pub_old = _pub_b64(priv_old)
    pub_new = _pub_b64(priv_new)

    pub_result = IntentPublicKeyResult(
        algorithm="Ed25519",
        kid="k2",
        public_key=pub_new,
        keys=(
            IntentPublicKeyEntry(kid="k2", algorithm="Ed25519", public_key=pub_new),
            IntentPublicKeyEntry(kid="k1", algorithm="Ed25519", public_key=pub_old),
        ),
    )

    session_id = uuid4()
    client = ASGPClient("http://localhost:8000")

    # Old token signed by k1 succeeds during overlap
    tok_old = _make_token(priv_old, str(session_id), "k1")
    guard_old = ToolGuard(client, session_id=session_id, intent_token=tok_old)
    check_old = guard_old.require_intent(pub_result)
    assert check_old.valid and check_old.signature_checked

    # New token signed by k2 succeeds
    tok_new = _make_token(priv_new, str(session_id), "k2")
    guard_new = ToolGuard(client, session_id=session_id, intent_token=tok_new)
    check_new = guard_new.require_intent(pub_result)
    assert check_new.valid and check_new.signature_checked

    # Retired/unknown kid fails closed
    tok_retired = _make_token(priv_retired, str(session_id), "k0")
    guard_retired = ToolGuard(client, session_id=session_id, intent_token=tok_retired)
    with pytest.raises(RunTerminated) as exc_unknown:
        guard_retired.require_intent(pub_result)
    assert exc_unknown.value.reason_code == "INTENT_TOKEN_UNKNOWN_KEY"

    # Legacy tokens without kid remain valid when signed by the current key.
    tok_no_kid = _make_token(priv_new, str(session_id), None)
    guard_no_kid = ToolGuard(client, session_id=session_id, intent_token=tok_no_kid)
    assert guard_no_kid.require_intent(pub_result).valid

    # A legacy token signed by another key fails as an invalid signature.
    tok_legacy_wrong_key = _make_token(priv_retired, str(session_id), None)
    guard_legacy_wrong_key = ToolGuard(
        client, session_id=session_id, intent_token=tok_legacy_wrong_key
    )
    with pytest.raises(RunTerminated) as exc_invalid:
        guard_legacy_wrong_key.require_intent(pub_result)
    assert exc_invalid.value.reason_code == "INTENT_TOKEN_INVALID_SIGNATURE"


def test_sdk_get_intent_public_key_parses_multiple_keys() -> None:
    priv1 = Ed25519PrivateKey.generate()
    priv2 = Ed25519PrivateKey.generate()
    pub1, pub2 = _pub_b64(priv1), _pub_b64(priv2)

    def handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={
                "algorithm": "Ed25519",
                "kid": "k2",
                "public_key": pub2,
                "keys": [
                    {"kid": "k2", "algorithm": "Ed25519", "public_key": pub2},
                    {"kid": "k1", "algorithm": "Ed25519", "public_key": pub1},
                ],
            },
        )

    client = ASGPClient(
        "http://localhost:8000",
        http_client=httpx.Client(transport=httpx.MockTransport(handler)),
    )
    res = client.get_intent_public_key()
    assert res.kid == "k2"
    assert res.key_for("k1") == pub1
    assert res.key_for("k2") == pub2
    assert res.key_for("missing") is None


def test_sdk_legacy_token_with_a_mapping_tries_every_listed_key() -> None:
    """ASGP-79: a token without a kid is not checked against an arbitrary first entry."""
    priv_current = Ed25519PrivateKey.generate()
    priv_previous = Ed25519PrivateKey.generate()
    keys = {"k1": _pub_b64(priv_previous), "k2": _pub_b64(priv_current)}
    session_id = uuid4()
    guard = ToolGuard(
        ASGPClient("http://localhost:8000"),
        session_id=session_id,
        intent_token=_make_token(priv_current, str(session_id), kid=None),
    )
    # The signing key is listed second; the first-entry lookup used to reject this token.
    result = guard.check_intent(keys)
    assert result.valid and result.signature_checked

    forged = ToolGuard(
        ASGPClient("http://localhost:8000"),
        session_id=session_id,
        intent_token=_make_token(Ed25519PrivateKey.generate(), str(session_id), kid=None),
    )
    assert forged.check_intent(keys).reason_code == "INTENT_TOKEN_INVALID_SIGNATURE"
    assert forged.check_intent({}).reason_code == "INTENT_TOKEN_UNKNOWN_KEY"
