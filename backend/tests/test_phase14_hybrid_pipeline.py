"""Branch Phase 2: intent drafting + confirmation, signed intent tokens."""

import base64
import json
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from app.main import create_app
from app.services.intent_tokens import IntentTokenService
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey
from fastapi.testclient import TestClient

ADMIN = "admin-key-0123456789abcdef"
USER = "user-key-0123456789abcdef"
AGENT = "agent-key-0123456789abcdef"
KEYS = f"admin:ops:{ADMIN},user:alice:{USER},agent:mail-agent:{AGENT}"


def h(key: str) -> dict[str, str]:
    return {"X-ASGP-Key": key}


def make_client(tmp_path: Path, **kwargs) -> TestClient:
    url = f"sqlite+pysqlite:///{(tmp_path / 'hybrid.db').as_posix()}"
    return TestClient(
        create_app(
            database_url=url,
            initialize_schema=True,
            auth_mode="required",
            api_keys=KEYS,
            **kwargs,
        )
    )


def register_mail_tools(client: TestClient) -> None:
    for tool in (
        {"name": "read_email", "description": "Read emails from the inbox", "category": "read"},
        {
            "name": "send_email",
            "description": "Send an email",
            "category": "external",
            "sensitivity": "high",
        },
        {"name": "delete_email", "description": "Delete an email", "category": "delete"},
        {"name": "write_note", "description": "Write a local note", "category": "write"},
    ):
        client.post("/api/v1/tools/register", json=tool, headers=h(ADMIN)).raise_for_status()


def verify(client: TestClient, session_id: str, tool: str, params=None, token=None) -> dict:
    body = {"session_id": session_id, "tool_name": tool, "parameters": params or {}}
    if token is not None:
        body["intent_token"] = token
    response = client.post("/api/v1/actions/verify", json=body, headers=h(AGENT))
    assert response.status_code == 200, response.text
    return response.json()


# --- 2.1 + 2.2 drafting, confirmation and intent tokens ------------------------------------


def test_agent_drafts_human_confirms_and_token_binds_calls(tmp_path: Path) -> None:
    with make_client(tmp_path) as client:
        register_mail_tools(client)
        draft = client.post(
            "/api/v1/intents/drafts",
            json={"intent": "Summarize my last 5 emails"},
            headers=h(AGENT),
        ).json()
        self_confirm = client.post(
            f"/api/v1/intents/drafts/{draft['draft_id']}/confirm", json={}, headers=h(AGENT)
        )
        confirmed = client.post(
            f"/api/v1/intents/drafts/{draft['draft_id']}/confirm", json={}, headers=h(USER)
        )
        again = client.post(
            f"/api/v1/intents/drafts/{draft['draft_id']}/confirm", json={}, headers=h(USER)
        )
        body = confirmed.json()
        sid, token = body["session"]["session_id"], body["intent_token"]["token"]
        no_token = verify(client, sid, "read_email", {"limit": 5})
        with_token = verify(client, sid, "read_email", {"limit": 5}, token)
        send = verify(client, sid, "send_email", {"to": "x@example.test"}, token)
        stored = client.get(f"/api/v1/intents/drafts/{draft['draft_id']}", headers=h(AGENT))

    assert draft["status"] == "pending"
    assert draft["allowed_tools"] == ["read_email"]
    assert set(draft["forbidden_tools"]) == {"send_email", "delete_email"}
    assert draft["created_by"] == "mail-agent"
    assert "Forbidden: " in draft["summary"]
    assert self_confirm.status_code == 403
    assert confirmed.status_code == 201
    assert body["session"]["confirmed_by"] == "alice"
    assert body["session"]["requires_intent_token"] is True
    assert again.status_code == 409
    assert no_token["reason_codes"] == ["INTENT_TOKEN_MISSING"]
    assert with_token["outcome"] == "ALLOW"
    assert send["reason_codes"] == ["TOOL_EXPLICITLY_FORBIDDEN"]
    assert stored.json()["status"] == "confirmed"
    assert stored.json()["session_id"] == sid


def test_high_impact_tool_requested_by_intent_needs_approval_each_time(tmp_path: Path) -> None:
    with make_client(tmp_path) as client:
        register_mail_tools(client)
        draft = client.post(
            "/api/v1/intents/drafts",
            json={
                "intent": "Read the latest email and send a reply to the reviewer",
                "allowed_destinations": ["reviewer@example.test"],
            },
            headers=h(AGENT),
        ).json()
        confirmed = client.post(
            f"/api/v1/intents/drafts/{draft['draft_id']}/confirm", json={}, headers=h(USER)
        ).json()
        token = confirmed["intent_token"]["token"]
        sid = confirmed["session"]["session_id"]
        decision = verify(client, sid, "send_email", {"to": "reviewer@example.test"}, token)

    assert "send_email" in draft["allowed_tools"]
    assert draft["approval_required_tools"] == ["send_email"]
    assert "delete_email" in draft["forbidden_tools"]
    assert decision["outcome"] == "ESCALATE"


def test_human_can_edit_or_reject_a_draft(tmp_path: Path) -> None:
    with make_client(tmp_path) as client:
        register_mail_tools(client)
        first = client.post(
            "/api/v1/intents/drafts", json={"intent": "Summarize emails"}, headers=h(AGENT)
        ).json()
        edited = client.post(
            f"/api/v1/intents/drafts/{first['draft_id']}/confirm",
            json={"allowed_tools": ["read_email", "write_note"]},
            headers=h(USER),
        ).json()
        second = client.post(
            "/api/v1/intents/drafts", json={"intent": "Summarize emails"}, headers=h(AGENT)
        ).json()
        rejected = client.post(
            f"/api/v1/intents/drafts/{second['draft_id']}/reject", headers=h(USER)
        ).json()
        invalid = client.post(
            "/api/v1/intents/drafts", json={"intent": "Do nothing useful"}, headers=h(AGENT)
        ).json()
        empty_confirm = client.post(
            f"/api/v1/intents/drafts/{invalid['draft_id']}/confirm", json={}, headers=h(USER)
        )

    assert sorted(edited["session"]["allowed_tools"]) == ["read_email", "write_note"]
    assert rejected["status"] == "rejected"
    assert rejected["resolved_by"] == "alice"
    assert empty_confirm.status_code == 422  # a scope needs at least one allowed tool


def test_intent_token_rejects_forgery_other_sessions_stale_and_expired(tmp_path: Path) -> None:
    with make_client(tmp_path) as client:
        register_mail_tools(client)

        def confirmed_session() -> tuple[str, str]:
            draft = client.post(
                "/api/v1/intents/drafts", json={"intent": "Read emails"}, headers=h(AGENT)
            ).json()
            body = client.post(
                f"/api/v1/intents/drafts/{draft['draft_id']}/confirm", json={}, headers=h(USER)
            ).json()
            return body["session"]["session_id"], body["intent_token"]["token"]

        sid, token = confirmed_session()
        other_sid, other_token = confirmed_session()
        version, payload, signature = token.split(".")
        forged_payload = json.loads(base64.urlsafe_b64decode(payload + "=="))
        forged_payload["ver"] = 99
        forged = ".".join(
            (
                version,
                base64.urlsafe_b64encode(json.dumps(forged_payload).encode()).decode().rstrip("="),
                signature,
            )
        )
        results = {
            "forged": verify(client, sid, "read_email", {}, forged),
            "garbage": verify(client, sid, "read_email", {}, "not-a-token"),
            "other_session": verify(client, sid, "read_email", {}, other_token),
        }
        client.put(
            f"/api/v1/sessions/{sid}/intent",
            json={
                "intent": "Read emails and write notes",
                "allowed_tools": ["read_email", "write_note"],
                "expected_current_version": 1,
            },
            headers=h(USER),
        ).raise_for_status()
        results["stale"] = verify(client, sid, "read_email", {}, token)
        reissued = client.post(f"/api/v1/intents/sessions/{sid}/token", headers=h(USER)).json()
        results["reissued"] = verify(client, sid, "write_note", {}, reissued["token"])
        agent_reissue = client.post(f"/api/v1/intents/sessions/{sid}/token", headers=h(AGENT))
        service = client.app.state.services.intent_tokens
        session = client.app.state.services.store.get_session(other_sid)
        expired = service.issue(session, now=datetime.now(UTC) - timedelta(days=2)).token
        results["expired"] = verify(client, other_sid, "read_email", {}, expired)
        public = client.get("/api/v1/intents/public-key").json()

    assert results["forged"]["reason_codes"] == ["INTENT_TOKEN_INVALID_SIGNATURE"]
    assert results["garbage"]["reason_codes"] == ["INTENT_TOKEN_MALFORMED"]
    assert results["other_session"]["reason_codes"] == ["INTENT_TOKEN_SESSION_MISMATCH"]
    assert results["stale"]["reason_codes"] == ["INTENT_TOKEN_STALE"]
    # The re-issued token is accepted; the four forged/stale attempts above raised session
    # suspicion to 80, so the call still goes to a human instead of being allowed silently.
    assert results["reissued"]["reason_codes"] == ["SESSION_RISK_REQUIRES_REVIEW"]
    assert results["expired"]["reason_codes"] == ["INTENT_TOKEN_EXPIRED"]
    assert agent_reissue.status_code == 403
    # Offline verification with only the published public key.
    _, body, sig = reissued["token"].split(".")
    Ed25519PublicKey.from_public_bytes(base64.b64decode(public["public_key"])).verify(
        base64.urlsafe_b64decode(sig + "=="), b"v1." + base64.urlsafe_b64decode(body + "==")
    )


def test_configured_signing_key_is_stable_and_validated() -> None:
    seed = base64.b64encode(b"\x01" * 32).decode()
    assert IntentTokenService(seed).public_key_b64 == IntentTokenService(seed).public_key_b64
    with pytest.raises(ValueError):
        IntentTokenService(base64.b64encode(b"short").decode())


# --- 2.3 embedding layer --------------------------------------------------------------------
