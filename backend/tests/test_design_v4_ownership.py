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
        f"{API}/intents/drafts", json={"intent": "Read the quarterly report"}, headers=h(AGENT)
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
