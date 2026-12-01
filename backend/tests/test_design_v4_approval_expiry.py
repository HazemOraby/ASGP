"""Design v4: an approved approval that is not used in time expires (FR-9.3, Figure 31)."""

from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from app.db.models import ApprovalRecord
from app.main import create_app
from fastapi.testclient import TestClient

ADMIN = "admin-key-0123456789abcdef"
USER = "user-key-0123456789abcdef"
AGENT = "agent-key-0123456789abcdef"
KEYS = f"admin:ops:{ADMIN},user:alice:{USER},agent:test-agent:{AGENT}"
API = "/api/v1"


def h(key: str) -> dict[str, str]:
    return {"X-ASGP-Key": key}


@pytest.fixture
def client(tmp_path: Path) -> TestClient:
    url = f"sqlite+pysqlite:///{(tmp_path / 'expiry.db').as_posix()}"
    app = create_app(database_url=url, initialize_schema=True, auth_mode="required", api_keys=KEYS)
    test_client = TestClient(app)
    tool = {"name": "send_report", "sensitivity": "medium"}
    assert test_client.post(f"{API}/tools/register", json=tool, headers=h(ADMIN)).is_success
    return test_client


def escalate(client: TestClient) -> dict:
    session = client.post(
        f"{API}/sessions",
        json={
            "intent": "Prepare and send an approved report",
            "allowed_tools": ["send_report"],
            "allowed_destinations": ["reviewer@example.test"],
        },
        headers=h(USER),
    )
    assert session.status_code == 201, session.text
    decision = client.post(
        f"{API}/actions/verify",
        json={
            "session_id": session.json()["session_id"],
            "tool_name": "send_report",
            "parameters": {"recipient": "reviewer@example.test"},
        },
        headers=h(AGENT),
    ).json()
    assert decision["outcome"] == "ESCALATE", decision
    return decision


def resolve(client: TestClient, approval_id: str, resolution: str = "approved"):
    return client.post(
        f"{API}/approvals/{approval_id}/resolve",
        json={"resolution": resolution},
        headers=h(USER),
    )


def consume(client: TestClient, decision: dict):
    return client.post(
        f"{API}/approvals/{decision['approval_id']}/consume",
        json={"action_id": decision["action_id"]},
        headers=h(AGENT),
    )


def status_of(client: TestClient, approval_id: str) -> str:
    return client.get(f"{API}/approvals/{approval_id}", headers=h(AGENT)).json()["status"]


def let_it_expire(client: TestClient, approval_id: str) -> None:
    store = client.app.state.services.store
    with store.database.session() as db:
        db.get(ApprovalRecord, approval_id).expires_at = datetime.now(UTC) - timedelta(seconds=1)
        db.commit()


def stored_status(client: TestClient, approval_id: str) -> str:
    store = client.app.state.services.store
    with store.database.session() as db:
        return db.get(ApprovalRecord, approval_id).status


def test_an_approved_approval_cannot_be_consumed_after_its_expiry(client: TestClient) -> None:
    decision = escalate(client)
    approval_id = decision["approval_id"]
    assert resolve(client, approval_id).json()["status"] == "approved"
    let_it_expire(client, approval_id)

    refused = consume(client, decision)
    assert refused.status_code == 409, refused.text
    assert refused.json() == {"detail": "Approval has expired"}
    # The refusal also records the expiry, and it stays refused.
    assert stored_status(client, approval_id) == "expired"
    assert consume(client, decision).status_code == 409
    assert status_of(client, approval_id) == "expired"


def test_an_approved_approval_reads_as_expired_once_its_time_has_passed(
    client: TestClient,
) -> None:
    decision = escalate(client)
    approval_id = decision["approval_id"]
    assert resolve(client, approval_id).is_success
    assert status_of(client, approval_id) == "approved"
    let_it_expire(client, approval_id)
    assert status_of(client, approval_id) == "expired"
    assert consume(client, decision).status_code == 409
    # It cannot be resolved again either (FR-10.3).
    assert resolve(client, approval_id).status_code == 409


def test_consuming_in_time_still_works_and_final_states_do_not_change(client: TestClient) -> None:
    used = escalate(client)
    assert resolve(client, used["approval_id"]).is_success
    assert consume(client, used).json()["status"] == "consumed"

    rejected = escalate(client)
    assert resolve(client, rejected["approval_id"], "rejected").is_success

    for decision in (used, rejected):
        let_it_expire(client, decision["approval_id"])
    # Consumed and rejected are final: passing the expiry does not rewrite them.
    assert status_of(client, used["approval_id"]) == "consumed"
    assert status_of(client, rejected["approval_id"]) == "rejected"
    assert consume(client, used).status_code == 409
    assert consume(client, rejected).status_code == 409
