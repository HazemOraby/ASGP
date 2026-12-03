"""Design v4: session ownership (FR-3.2) and owner-only access (FR-3.3 and related)."""

from pathlib import Path

import pytest
from app.main import create_app
from fastapi.testclient import TestClient

ADMIN = "admin-key-0123456789abcdef"
ALICE = "alice-key-0123456789abcdef"
BOB = "bob-key-0123456789abcdefgh"
AGENT = "agent-key-0123456789abcdef"
KEYS = f"admin:ops:{ADMIN},user:alice:{ALICE},user:bob:{BOB},agent:test-agent:{AGENT}"
API = "/api/v1"


def h(key: str) -> dict[str, str]:
    return {"X-ASGP-Key": key}


@pytest.fixture
def client(tmp_path: Path) -> TestClient:
    url = f"sqlite+pysqlite:///{(tmp_path / 'ownership.db').as_posix()}"
    app = create_app(database_url=url, initialize_schema=True, auth_mode="required", api_keys=KEYS)
    test_client = TestClient(app)
    for tool in (
        {"name": "read_file", "category": "read"},
        {"name": "send_email", "sensitivity": "high", "category": "external"},
    ):
        assert test_client.post(f"{API}/tools/register", json=tool, headers=h(ADMIN)).is_success
    return test_client


def create_session(client: TestClient, key: str, **extra) -> dict:
    body = {"intent": "Read the quarterly report", "allowed_tools": ["read_file"], **extra}
    response = client.post(f"{API}/sessions", json=body, headers=h(key))
    assert response.status_code == 201, response.text
    return response.json()


def test_direct_creation_records_the_creating_user_as_owner(client: TestClient) -> None:
    assert create_session(client, ALICE)["owner"] == "alice"
    assert create_session(client, BOB)["owner"] == "bob"
    # An administrator who creates a session owns it like any other user.
    assert create_session(client, ADMIN)["owner"] == "ops"


def test_draft_confirmation_records_the_confirming_user_as_owner(client: TestClient) -> None:
    draft = client.post(
        f"{API}/intents/drafts",
        json={"owner": "bob", "intent": "Read the quarterly report"},
        headers=h(AGENT),
    )
    assert draft.status_code == 201, draft.text
    confirmed = client.post(
        f"{API}/intents/drafts/{draft.json()['draft_id']}/confirm", json={}, headers=h(BOB)
    )
    assert confirmed.status_code == 201, confirmed.text
    session = confirmed.json()["session"]
    # The agent requested the draft, but the confirming human owns the session.
    assert session["owner"] == "bob"
    assert session["confirmed_by"] == "bob"


# --- Owner-only access (FR-2.7, FR-3.3, FR-10.4, FR-12.2, FR-13.5, NFR-03) -------------------


def escalated(client: TestClient, owner_key: str) -> dict:
    """A session owned by ``owner_key`` with one action waiting for human approval."""
    session = create_session(
        client,
        owner_key,
        intent="Send the approved report to the reviewer",
        allowed_tools=["send_email"],
        allowed_destinations=["reviewer@example.test"],
    )
    decision = client.post(
        f"{API}/actions/verify",
        json={
            "session_id": session["session_id"],
            "tool_name": "send_email",
            "parameters": {"recipient": "reviewer@example.test"},
        },
        headers=h(AGENT),
    )
    assert decision.status_code == 200, decision.text
    assert decision.json()["outcome"] == "ESCALATE", decision.text
    return {"session_id": session["session_id"], "approval_id": decision.json()["approval_id"]}


def test_session_list_shows_only_the_callers_own_sessions(client: TestClient) -> None:
    alice_session = create_session(client, ALICE)["session_id"]
    bob_session = create_session(client, BOB)["session_id"]

    def listed(key: str) -> list[str]:
        response = client.get(f"{API}/sessions", headers=h(key))
        assert response.status_code == 200
        return [item["session_id"] for item in response.json()]

    assert listed(ALICE) == [alice_session]
    assert listed(BOB) == [bob_session]
    assert listed(ADMIN) == []  # the admin role gives no view of other users' sessions


def test_session_routes_answer_404_to_everyone_but_the_owner(client: TestClient) -> None:
    state = escalated(client, ALICE)
    sid = state["session_id"]
    update = {
        "intent": "Send anything to anyone at all",
        "allowed_tools": ["send_email"],
        "allowed_destinations": ["attacker@example.test"],
        "expected_current_version": 1,
    }
    routes = {
        "view": lambda key: client.get(f"{API}/sessions/{sid}", headers=h(key)),
        "update_intent": lambda key: client.put(
            f"{API}/sessions/{sid}/intent", json=update, headers=h(key)
        ),
        "reissue_token": lambda key: client.post(
            f"{API}/intents/sessions/{sid}/token", headers=h(key)
        ),
        "audit": lambda key: client.get(f"{API}/audit/{sid}", headers=h(key)),
        "audit_verify": lambda key: client.post(f"{API}/audit/{sid}/verify", headers=h(key)),
        "risk": lambda key: client.get(f"{API}/risk/{sid}", headers=h(key)),
        "findings": lambda key: client.get(f"{API}/findings/{sid}", headers=h(key)),
        "revoke": lambda key: client.post(f"{API}/sessions/{sid}/revoke", headers=h(key)),
    }
    for name, call in routes.items():
        for key in (BOB, ADMIN):
            response = call(key)
            assert response.status_code == 404, (name, key, response.text)
            assert response.json() == {"detail": "Session not found"}, name
        # Agent keys are refused by role before any ownership check (FR-1.3).
        assert call(AGENT).status_code == 403, name

    # Nothing changed for the owner: same anchor, still active, audit intact.
    session = client.get(f"{API}/sessions/{sid}", headers=h(ALICE))
    assert session.status_code == 200
    assert session.json()["anchor_version"] == 1
    assert session.json()["status"] == "active"
    assert session.json()["allowed_destinations"] == ["reviewer@example.test"]

    # The owner can use every route (revoke last).
    for name, call in routes.items():
        response = call(ALICE)
        assert response.is_success, (name, response.text)
    assert client.get(f"{API}/sessions/{sid}", headers=h(ALICE)).json()["status"] == "revoked"


def test_not_owned_and_unknown_sessions_are_indistinguishable(client: TestClient) -> None:
    sid = create_session(client, ALICE)["session_id"]
    unknown = "00000000-0000-4000-8000-000000000000"
    for path in ("sessions/{}", "audit/{}", "risk/{}", "findings/{}"):
        not_owned = client.get(f"{API}/{path.format(sid)}", headers=h(BOB))
        missing = client.get(f"{API}/{path.format(unknown)}", headers=h(BOB))
        assert (not_owned.status_code, not_owned.json()) == (missing.status_code, missing.json())
        assert not_owned.status_code == 404


def test_approvals_are_listed_and_resolved_only_by_the_session_owner(client: TestClient) -> None:
    state = escalated(client, ALICE)
    approval_id = state["approval_id"]

    def pending(key: str) -> list[str]:
        response = client.get(f"{API}/approvals", headers=h(key))
        assert response.status_code == 200
        return [item["approval_id"] for item in response.json()]

    assert pending(ALICE) == [approval_id]
    assert pending(BOB) == []
    assert pending(ADMIN) == []

    for key in (BOB, ADMIN):
        resolved = client.post(
            f"{API}/approvals/{approval_id}/resolve",
            json={"resolution": "approved"},
            headers=h(key),
        )
        assert resolved.status_code == 404, resolved.text
        assert resolved.json() == {"detail": "Approval not found"}
        viewed = client.get(f"{API}/approvals/{approval_id}", headers=h(key))
        assert viewed.status_code == 404

    # Still pending: nobody but the owner decided anything.
    assert pending(ALICE) == [approval_id]
    # The waiting agent may poll the approval; the owner may view it.
    assert client.get(f"{API}/approvals/{approval_id}", headers=h(AGENT)).status_code == 200
    assert client.get(f"{API}/approvals/{approval_id}", headers=h(ALICE)).status_code == 200

    resolved = client.post(
        f"{API}/approvals/{approval_id}/resolve",
        json={"resolution": "approved"},
        headers=h(ALICE),
    )
    assert resolved.status_code == 200, resolved.text
    assert resolved.json()["status"] == "approved"
    assert resolved.json()["resolved_by"] == "alice"


def test_unowned_legacy_session_is_closed_to_every_human_key(client: TestClient) -> None:
    from app.domain.sessions import SessionCreate

    store = client.app.state.services.store
    legacy = store.create_session(
        SessionCreate(intent="Read the quarterly report", allowed_tools=["read_file"])
    )
    assert legacy.owner is None
    for key in (ALICE, BOB, ADMIN):
        assert client.get(f"{API}/sessions/{legacy.session_id}", headers=h(key)).status_code == 404
        assert client.get(f"{API}/audit/{legacy.session_id}", headers=h(key)).status_code == 404
        listed = client.get(f"{API}/sessions", headers=h(key)).json()
        assert legacy.session_id.hex not in {item["session_id"].replace("-", "") for item in listed}


def test_pipeline_metrics_stay_aggregate_for_every_human_key(client: TestClient) -> None:
    escalated(client, ALICE)
    for key in (ALICE, BOB, ADMIN):
        metrics = client.get(f"{API}/metrics/pipeline", headers=h(key))
        assert metrics.status_code == 200
        body = metrics.json()
        assert body["decision_count"] == 1  # counted for everyone, with no session detail
        assert set(body) == {
            "decision_count",
            "average_total_latency_ms",
            "stage_averages_ms",
            "approval_wait_ms",
        }
        # Approval waits are counts and percentiles only: no session, tool or person.
        assert set(body["approval_wait_ms"]) == {
            "resolved_count",
            "pending_count",
            "expired_count",
            "median",
            "p95",
            "max",
        }
        assert body["approval_wait_ms"]["pending_count"] == 1
