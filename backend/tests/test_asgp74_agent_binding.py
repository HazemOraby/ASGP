"""ASGP-74: a session is bound to its agent key; other agent keys can't use it."""

from pathlib import Path
from uuid import uuid4

import pytest
from app.main import create_app
from fastapi.testclient import TestClient

ADMIN = "admin-key-0123456789abcdef"
ALICE = "alice-key-0123456789abcdef"
AGENT_A = "agent-a-key-0123456789abcd"
AGENT_B = "agent-b-key-0123456789abcd"
KEYS = f"admin:ops:{ADMIN},user:alice:{ALICE},agent:agent-a:{AGENT_A},agent:agent-b:{AGENT_B}"
API = "/api/v1"


def h(key: str) -> dict[str, str]:
    return {"X-ASGP-Key": key}


@pytest.fixture
def client(tmp_path: Path) -> TestClient:
    url = f"sqlite+pysqlite:///{(tmp_path / 'binding.db').as_posix()}"
    app = create_app(database_url=url, initialize_schema=True, auth_mode="required", api_keys=KEYS)
    test_client = TestClient(app)
    for tool in (
        {"name": "read_file", "category": "read"},
        {"name": "send_email", "sensitivity": "high", "category": "external"},
    ):
        assert test_client.post(f"{API}/tools/register", json=tool, headers=h(ADMIN)).is_success
    return test_client


def drafted_session(
    client: TestClient, intent: str = "Read the report and email it to the reviewer"
) -> tuple[dict, str]:
    """Agent A drafts, Alice confirms: (session, intent token)."""
    draft = client.post(
        f"{API}/intents/drafts",
        json={
            "owner": "alice",
            "intent": intent,
            "candidate_tools": ["read_file", "send_email"],
            "allowed_destinations": ["reviewer@example.test"],
        },
        headers=h(AGENT_A),
    )
    assert draft.status_code == 201, draft.text
    confirmed = client.post(
        f"{API}/intents/drafts/{draft.json()['draft_id']}/confirm",
        json={"allowed_tools": ["read_file", "send_email"], "forbidden_tools": []},
        headers=h(ALICE),
    )
    assert confirmed.status_code == 201, confirmed.text
    body = confirmed.json()
    return body["session"], body["intent_token"]["token"]


def verify(client: TestClient, key: str, session: dict, token: str, tool: str, **params) -> dict:
    response = client.post(
        f"{API}/actions/verify",
        json={
            "session_id": session["session_id"],
            "tool_name": tool,
            "parameters": params,
            "intent_token": token,
        },
        headers=h(key),
    )
    assert response.status_code == 200, response.text
    return response.json()


def test_a_drafted_session_is_bound_to_the_drafting_agent(client: TestClient) -> None:
    session, token = drafted_session(client)
    assert session["agent"] == "agent-a"

    assert verify(client, AGENT_A, session, token, "read_file", limit=1)["outcome"] == "ALLOW"
    # Agent B holds the session ID and even the valid intent token, and is still refused.
    other = verify(client, AGENT_B, session, token, "read_file", limit=1)
    assert other["outcome"] == "BLOCK"
    assert other["reason_codes"] == ["SESSION_AGENT_MISMATCH"]


def test_another_agent_cant_read_or_consume_the_sessions_approvals(client: TestClient) -> None:
    session, token = drafted_session(client, "Send the approved report to the reviewer")
    decision = verify(
        client, AGENT_A, session, token, "send_email", recipient="reviewer@example.test"
    )
    assert decision["outcome"] == "ESCALATE"
    approval_id = decision["approval_id"]
    resolved = client.post(
        f"{API}/approvals/{approval_id}/resolve", json={"resolution": "approved"}, headers=h(ALICE)
    )
    assert resolved.status_code == 200, resolved.text

    assert client.get(f"{API}/approvals/{approval_id}", headers=h(AGENT_B)).status_code == 404
    consume = {"action_id": decision["action_id"]}
    stolen = client.post(f"{API}/approvals/{approval_id}/consume", json=consume, headers=h(AGENT_B))
    assert stolen.status_code == 404
    # The bound agent still gets and consumes its approval.
    assert client.get(f"{API}/approvals/{approval_id}", headers=h(AGENT_A)).status_code == 200
    used = client.post(f"{API}/approvals/{approval_id}/consume", json=consume, headers=h(AGENT_A))
    assert used.status_code == 200, used.text


def test_another_agent_cant_submit_content_for_the_session(client: TestClient) -> None:
    session, _ = drafted_session(client)
    body = {"session_id": session["session_id"], "source": "email", "content": "notes"}
    missing = {**body, "session_id": str(uuid4())}
    assert client.post(f"{API}/content/ingress", json=body, headers=h(AGENT_A)).status_code == 200
    refused = client.post(f"{API}/content/ingress", json=body, headers=h(AGENT_B))
    assert refused.status_code == 404
    gone = client.post(f"{API}/content/ingress", json=missing, headers=h(AGENT_B))
    assert refused.json() == gone.json()  # can't tell it from a missing session


def test_a_human_can_bind_a_direct_session_to_one_agent(client: TestClient) -> None:
    body = {"intent": "Read the quarterly report", "allowed_tools": ["read_file"]}
    bound = client.post(f"{API}/sessions", json={**body, "agent": "agent-b"}, headers=h(ALICE))
    assert bound.status_code == 201 and bound.json()["agent"] == "agent-b"
    for name in ("alice", "nobody"):  # a user key, or no key at all
        wrong = client.post(f"{API}/sessions", json={**body, "agent": name}, headers=h(ALICE))
        assert wrong.status_code == 422
    # Without "agent" the session is not bound (as before ASGP-74).
    open_session = client.post(f"{API}/sessions", json=body, headers=h(ALICE)).json()
    assert open_session["agent"] is None

    session = bound.json()
    assert verify(client, AGENT_A, session, None, "read_file", limit=1)["reason_codes"] == [
        "SESSION_AGENT_MISMATCH"
    ]
    assert verify(client, AGENT_B, session, None, "read_file", limit=1)["outcome"] == "ALLOW"
    assert verify(client, AGENT_A, open_session, None, "read_file", limit=1)["outcome"] == "ALLOW"


def test_the_bound_agent_cant_be_changed_with_the_intent(client: TestClient) -> None:
    session, _ = drafted_session(client)
    update = {
        "intent": "Read the report",
        "allowed_tools": ["read_file"],
        "expected_current_version": 1,
        "agent": "agent-b",
    }
    response = client.put(
        f"{API}/sessions/{session['session_id']}/intent", json=update, headers=h(ALICE)
    )
    assert response.status_code == 422
