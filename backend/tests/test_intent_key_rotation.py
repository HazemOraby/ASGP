import base64
import json
from datetime import UTC, datetime, timedelta
from pathlib import Path
from uuid import uuid4

import pytest
from app.core.canonical import canonical_json
from app.core.config import get_settings
from app.main import create_app
from app.services.container import PipelineOptions
from app.services.intent_tokens import IntentTokenService
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from fastapi.testclient import TestClient

ADMIN_KEY = "admin-rot-key-000001"
USER_KEY = "user-rot-key-0000002"
AGENT_KEY = "agent-rot-key-000003"
KEYS = f"admin:ops:{ADMIN_KEY},user:alice:{USER_KEY},agent:runner:{AGENT_KEY}"


def _seed_b64(byte_val: int) -> str:
    return base64.b64encode(bytes([byte_val]) * 32).decode("ascii")


def _b64url(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def _b64url_decode(text: str) -> bytes:
    return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))


def _setup_session(client: TestClient) -> str:
    client.post(
        "/api/v1/tools/register",
        json={"name": "read_doc", "sensitivity": "low", "category": "read"},
        headers={"X-ASGP-Key": ADMIN_KEY},
    )
    resp = client.post(
        "/api/v1/sessions",
        json={
            "intent": "Read documents",
            "allowed_tools": ["read_doc"],
        },
        headers={"X-ASGP-Key": USER_KEY},
    )
    assert resp.status_code == 201
    return resp.json()["session_id"]


def test_intent_key_rotation_overlap_retirement_and_missing_kid(tmp_path: Path) -> None:
    db_url = f"sqlite+pysqlite:///{(tmp_path / 'rot.db').as_posix()}"
    seed1 = _seed_b64(11)
    seed2 = _seed_b64(22)

    # Phase 1: Sign with k1 only
    app1 = create_app(
        database_url=db_url,
        initialize_schema=True,
        auth_mode="required",
        api_keys=KEYS,
        pipeline=PipelineOptions(
            require_intent_token=True, intent_signing_key=f"k1:{seed1}"
        ),
    )

    with TestClient(app1) as c1:
        session_id = _setup_session(c1)
        tok1_resp = c1.post(
            f"/api/v1/intents/sessions/{session_id}/token",
            headers={"X-ASGP-Key": USER_KEY},
        )
        assert tok1_resp.status_code == 200
        tok1 = tok1_resp.json()
        assert tok1["kid"] == "k1"
        payload1 = json.loads(_b64url_decode(tok1["token"].split(".")[1]))
        assert payload1["kid"] == "k1"

        pub1 = c1.get("/api/v1/intents/public-key").json()
        assert pub1["kid"] == "k1"
        assert [entry["kid"] for entry in pub1["keys"]] == ["k1"]

    # Phase 2: Switch signing to k2, keep k1 active for overlap verification
    app2 = create_app(
        database_url=db_url,
        initialize_schema=False,
        auth_mode="required",
        api_keys=KEYS,
        pipeline=PipelineOptions(
            require_intent_token=True, intent_signing_key=f"k2:{seed2},k1:{seed1}"
        ),
    )

    with TestClient(app2) as c2:
        pub2 = c2.get("/api/v1/intents/public-key").json()
        assert pub2["kid"] == "k2"
        assert [entry["kid"] for entry in pub2["keys"]] == ["k2", "k1"]

        # Old token (k1) still works during the overlap
        verify_old = c2.post(
            "/api/v1/actions/verify",
            json={
                "session_id": session_id,
                "tool_name": "read_doc",
                "parameters": {},
                "intent_token": tok1["token"],
            },
            headers={"X-ASGP-Key": AGENT_KEY},
        )
        assert verify_old.status_code == 200
        assert verify_old.json()["outcome"] == "ALLOW"

        # New token is signed with k2 and also works
        tok2 = c2.post(
            f"/api/v1/intents/sessions/{session_id}/token",
            headers={"X-ASGP-Key": USER_KEY},
        ).json()
        assert tok2["kid"] == "k2"
        verify_new = c2.post(
            "/api/v1/actions/verify",
            json={
                "session_id": session_id,
                "tool_name": "read_doc",
                "parameters": {},
                "intent_token": tok2["token"],
            },
            headers={"X-ASGP-Key": AGENT_KEY},
        )
        assert verify_new.status_code == 200
        assert verify_new.json()["outcome"] == "ALLOW"

    # Phase 3: Retire k1 -> k1 token is refused, k2 token keeps working
    app3 = create_app(
        database_url=db_url,
        initialize_schema=False,
        auth_mode="required",
        api_keys=KEYS,
        pipeline=PipelineOptions(
            require_intent_token=True, intent_signing_key=f"k2:{seed2}"
        ),
    )

    with TestClient(app3) as c3:
        pub3 = c3.get("/api/v1/intents/public-key").json()
        assert [entry["kid"] for entry in pub3["keys"]] == ["k2"]

        retired = c3.post(
            "/api/v1/actions/verify",
            json={
                "session_id": session_id,
                "tool_name": "read_doc",
                "parameters": {},
                "intent_token": tok1["token"],
            },
            headers={"X-ASGP-Key": AGENT_KEY},
        )
        assert retired.status_code == 200
        assert retired.json()["outcome"] == "BLOCK"
        assert retired.json()["reason_codes"] == ["INTENT_TOKEN_UNKNOWN_KEY"]

        # Token missing kid fails closed even when signed with k2's private key
        priv2 = Ed25519PrivateKey.from_private_bytes(base64.b64decode(seed2))
        now = datetime.now(UTC)
        body = canonical_json(
            {
                "ah": tok2["anchor_hash"],
                "cb": "alice",
                "exp": int((now + timedelta(minutes=10)).timestamp()),
                "iat": int(now.timestamp()),
                "jti": "no-kid-jti",
                "sid": session_id,
                "ver": tok2["anchor_version"],
            }
        )
        sig = priv2.sign(b"v1." + body)
        missing_kid_token = f"v1.{_b64url(body)}.{_b64url(sig)}"
        no_kid = c3.post(
            "/api/v1/actions/verify",
            json={
                "session_id": session_id,
                "tool_name": "read_doc",
                "parameters": {},
                "intent_token": missing_kid_token,
            },
            headers={"X-ASGP-Key": AGENT_KEY},
        )
        assert no_kid.status_code == 200
        assert no_kid.json()["outcome"] == "BLOCK"
        assert no_kid.json()["reason_codes"] == ["INTENT_TOKEN_MISSING_KID"]


def test_previous_signing_keys_env_and_duplicate_kid_validation(monkeypatch) -> None:
    seed1 = _seed_b64(1)
    seed2 = _seed_b64(2)
    monkeypatch.setenv("ASGP_INTENT_SIGNING_KEY", f"k2:{seed2}")
    monkeypatch.setenv("ASGP_INTENT_PREVIOUS_SIGNING_KEYS", f"k1:{seed1}")
    get_settings.cache_clear()
    try:
        settings = get_settings()
        svc = IntentTokenService(
            settings.intent_signing_key,
            previous_signing_keys=settings.intent_previous_signing_keys,
        )
        assert svc.current_kid == "k2"
        assert [k.kid for k in svc.active_public_keys] == ["k2", "k1"]
    finally:
        get_settings.cache_clear()

    with pytest.raises(ValueError, match="Duplicate intent signing key id"):
        IntentTokenService(f"dup:{seed1},dup:{seed2}")

    # Default single key without explicit kid still gets a deterministic kid
    single = IntentTokenService(seed1)
    assert len(single.current_kid) == 16
    assert single.active_public_keys[0].kid == single.current_kid
    assert uuid4()  # sanity
