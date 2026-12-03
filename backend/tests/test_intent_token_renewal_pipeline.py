"""ASGP-28: an expired or stale intent token blocks every call, but does not end the session.

Those blocks come from time passing or from the user's own intent change, not from what the
agent tried to do. They still BLOCK and are audited, but they neither raise session risk nor
count toward ``max_blocks_per_session``, so the owner's re-issued token lets the run continue.
Every other token failure (forged, malformed, missing, another session's token) still counts.
"""

from datetime import UTC, datetime, timedelta
from pathlib import Path
from uuid import UUID

from app.main import create_app
from fastapi.testclient import TestClient

ADMIN = "admin-key-0123456789abcdef"
USER = "user-key-0123456789abcdef"
AGENT = "agent-key-0123456789abcdef"
KEYS = f"admin:ops:{ADMIN},user:alice:{USER},agent:test-agent:{AGENT}"


def h(key: str) -> dict[str, str]:
    return {"X-ASGP-Key": key}


def make_client(tmp_path: Path, max_blocks: int = 3) -> TestClient:
    url = f"sqlite+pysqlite:///{(tmp_path / 'tokens.db').as_posix()}"
    return TestClient(
        create_app(
            database_url=url,
            initialize_schema=True,
            auth_mode="required",
            api_keys=KEYS,
            max_blocks_per_session=max_blocks,
        )
    )


def confirmed_session(client: TestClient) -> tuple[str, str]:
    for tool in ({"name": "read_email", "category": "read"}, {"name": "delete_email"}):
        client.post("/api/v1/tools/register", json=tool, headers=h(ADMIN)).raise_for_status()
    draft = client.post(
        "/api/v1/intents/drafts",
        json={"owner": "alice", "intent": "Read my emails"},
        headers=h(AGENT),
    ).json()
    body = client.post(
        f"/api/v1/intents/drafts/{draft['draft_id']}/confirm",
        json={"allowed_tools": ["read_email"]},
        headers=h(USER),
    ).json()
    return body["session"]["session_id"], body["intent_token"]["token"]


def verify(client: TestClient, session_id: str, tool: str, token: str) -> dict:
    response = client.post(
        "/api/v1/actions/verify",
        json={"session_id": session_id, "tool_name": tool, "parameters": {}, "intent_token": token},
        headers=h(AGENT),
    )
    assert response.status_code == 200, response.text
    return response.json()


def session_state(client: TestClient, session_id: str) -> dict:
    return client.get(f"/api/v1/sessions/{session_id}", headers=h(USER)).json()


def expired_token(client: TestClient, session_id: str) -> str:
    services = client.app.state.services
    session = services.store.get_session(UUID(session_id))
    return services.intent_tokens.issue(session, now=datetime.now(UTC) - timedelta(days=2)).token


def test_expired_and_stale_tokens_block_without_ending_the_session(tmp_path: Path) -> None:
    with make_client(tmp_path, max_blocks=3) as client:
        sid, _ = confirmed_session(client)
        expired = [verify(client, sid, "read_email", expired_token(client, sid)) for _ in range(5)]
        after_expiry = session_state(client, sid)
        client.put(
            f"/api/v1/sessions/{sid}/intent",
            json={
                "intent": "Read my emails again",
                "allowed_tools": ["read_email"],
                "expected_current_version": 1,
            },
            headers=h(USER),
        ).raise_for_status()
        old = client.post(f"/api/v1/intents/sessions/{sid}/token", headers=h(USER)).json()
        client.put(
            f"/api/v1/sessions/{sid}/intent",
            json={
                "intent": "Read my emails once more",
                "allowed_tools": ["read_email"],
                "expected_current_version": 2,
            },
            headers=h(USER),
        ).raise_for_status()
        stale = [verify(client, sid, "read_email", old["token"]) for _ in range(5)]
        renewed_token = client.post(f"/api/v1/intents/sessions/{sid}/token", headers=h(USER))
        renewed = verify(client, sid, "read_email", renewed_token.json()["token"])
        audit = client.get(f"/api/v1/audit/{sid}", headers=h(USER)).json()

    assert all(item["reason_codes"] == ["INTENT_TOKEN_EXPIRED"] for item in expired)
    assert all(item["reason_codes"] == ["INTENT_TOKEN_STALE"] for item in stale)
    assert all(item["outcome"] == "BLOCK" and item["risk_delta"] == 0 for item in expired + stale)
    assert after_expiry["status"] == "active" and after_expiry["risk_score"] == 0
    assert renewed["outcome"] == "ALLOW"
    assert sum(event["outcome"] == "BLOCK" for event in audit) == 10  # still audited


def test_token_blocks_do_not_count_toward_later_policy_blocks(tmp_path: Path) -> None:
    with make_client(tmp_path, max_blocks=3) as client:
        sid, token = confirmed_session(client)
        for _ in range(4):
            verify(client, sid, "read_email", expired_token(client, sid))
        policy = [verify(client, sid, "delete_email", token) for _ in range(3)]
        state = session_state(client, sid)

    # The session ends on the third *policy* block, exactly as without the token blocks.
    assert "SESSION_TERMINATED_REPEATED_BLOCKS" not in policy[1]["reason_codes"]
    assert "SESSION_TERMINATED_REPEATED_BLOCKS" in policy[2]["reason_codes"]
    assert state["status"] == "revoked"


def test_other_token_failures_still_count_and_raise_risk(tmp_path: Path) -> None:
    with make_client(tmp_path, max_blocks=3) as client:
        sid, _ = confirmed_session(client)
        forged = [verify(client, sid, "read_email", "v1.forged.token") for _ in range(3)]
        state = session_state(client, sid)

    assert forged[0]["reason_codes"][0] in {
        "INTENT_TOKEN_MALFORMED",
        "INTENT_TOKEN_INVALID_SIGNATURE",
    }
    assert forged[0]["risk_delta"] > 0
    assert "SESSION_TERMINATED_REPEATED_BLOCKS" in forged[2]["reason_codes"]
    assert state["status"] == "revoked"
