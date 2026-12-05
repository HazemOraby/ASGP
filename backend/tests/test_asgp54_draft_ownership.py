"""ASGP-54: intent drafts are owner-only, like sessions, approvals, audit and risk.

The owner is the human who must confirm the draft. Read, confirm and reject answer 404 to every
other key, administrators included; the agent that created a draft may still read its status.
"""

from datetime import datetime, timedelta
from pathlib import Path

import pytest
import sqlalchemy as sa
from alembic import command
from alembic.config import Config
from app.core.config import get_settings
from app.main import create_app
from fastapi.testclient import TestClient

ADMIN = "admin-key-0123456789abcdef"
ALICE = "alice-key-0123456789abcdef"
BOB = "bob-key-0123456789abcdefgh"
AGENT = "agent-key-0123456789abcdef"
OTHER_AGENT = "other-agent-key-0123456789"
KEYS = (
    f"admin:ops:{ADMIN},user:alice:{ALICE},user:bob:{BOB},"
    f"agent:test-agent:{AGENT},agent:other-agent:{OTHER_AGENT}"
)
API = "/api/v1"
BACKEND = Path(__file__).resolve().parents[1]


def h(key: str) -> dict[str, str]:
    return {"X-ASGP-Key": key}


@pytest.fixture
def client(tmp_path: Path) -> TestClient:
    url = f"sqlite+pysqlite:///{(tmp_path / 'drafts.db').as_posix()}"
    app = create_app(database_url=url, initialize_schema=True, auth_mode="required", api_keys=KEYS)
    test_client = TestClient(app)
    tool = {"name": "read_file", "category": "read"}
    assert test_client.post(f"{API}/tools/register", json=tool, headers=h(ADMIN)).is_success
    return test_client


def draft_for(client: TestClient, owner: str | None, key: str = AGENT) -> dict:
    body: dict[str, str] = {"intent": "Read the quarterly report"}
    if owner is not None:
        body["owner"] = owner
    response = client.post(f"{API}/intents/drafts", json=body, headers=h(key))
    assert response.status_code == 201, response.text
    return response.json()


def read(client: TestClient, draft_id: str, key: str):
    return client.get(f"{API}/intents/drafts/{draft_id}", headers=h(key))


def confirm(client: TestClient, draft_id: str, key: str):
    return client.post(f"{API}/intents/drafts/{draft_id}/confirm", json={}, headers=h(key))


def reject(client: TestClient, draft_id: str, key: str):
    return client.post(f"{API}/intents/drafts/{draft_id}/reject", headers=h(key))


# --- who owns a new draft ---------------------------------------------------------------------


def test_dashboard_lists_only_the_callers_drafts(client: TestClient) -> None:
    older = draft_for(client, "alice")
    draft_for(client, "bob")
    newer = draft_for(client, "alice")
    assert reject(client, newer["draft_id"], ALICE).status_code == 200

    response = client.get(f"{API}/intents/drafts", headers=h(ALICE))
    assert response.status_code == 200
    drafts = response.json()
    assert [(item["draft_id"], item["status"]) for item in drafts] == [
        (newer["draft_id"], "rejected"),
        (older["draft_id"], "pending"),
    ]
    assert datetime.fromisoformat(drafts[0]["expires_at"]).utcoffset() == timedelta(0)
    assert client.get(f"{API}/intents/drafts", headers=h(ADMIN)).json() == []
    assert client.get(f"{API}/intents/drafts", headers=h(AGENT)).status_code == 403


def test_an_agent_must_name_the_owner(client: TestClient) -> None:
    response = client.post(
        f"{API}/intents/drafts", json={"intent": "Read the report"}, headers=h(AGENT)
    )
    assert response.status_code == 422
    assert "owner is required" in response.text
    assert draft_for(client, "alice")["owner"] == "alice"


@pytest.mark.parametrize("owner", ["nobody", "test-agent", "other-agent"])
def test_the_owner_must_be_a_configured_human(client: TestClient, owner: str) -> None:
    body = {"intent": "Read the report", "owner": owner}
    response = client.post(f"{API}/intents/drafts", json=body, headers=h(AGENT))
    assert response.status_code == 422
    assert "configured user key" in response.text


def test_an_admin_can_be_named_owner(client: TestClient) -> None:
    draft = draft_for(client, "ops")
    assert confirm(client, draft["draft_id"], ADMIN).status_code == 201


def test_a_human_drafts_only_for_themselves(client: TestClient) -> None:
    assert draft_for(client, None, key=ALICE)["owner"] == "alice"
    assert draft_for(client, "alice", key=ALICE)["owner"] == "alice"
    body = {"intent": "Read the report", "owner": "bob"}
    response = client.post(f"{API}/intents/drafts", json=body, headers=h(ALICE))
    assert response.status_code == 422


# --- owner-only access ------------------------------------------------------------------------


def test_only_the_owner_and_the_creating_agent_can_read(client: TestClient) -> None:
    draft_id = draft_for(client, "alice")["draft_id"]
    assert read(client, draft_id, ALICE).status_code == 200
    assert read(client, draft_id, AGENT).json()["status"] == "pending"
    for key in (BOB, ADMIN, OTHER_AGENT):
        response = read(client, draft_id, key)
        assert response.status_code == 404, key
        assert response.json() == {"detail": "Draft not found"}


def test_another_user_and_an_admin_cannot_confirm_or_reject(client: TestClient) -> None:
    draft_id = draft_for(client, "alice")["draft_id"]
    for key in (BOB, ADMIN):
        assert confirm(client, draft_id, key).status_code == 404
        assert reject(client, draft_id, key).status_code == 404
    # Nothing changed: the owner can still confirm, and owns the session.
    confirmed = confirm(client, draft_id, ALICE)
    assert confirmed.status_code == 201, confirmed.text
    assert confirmed.json()["session"]["owner"] == "alice"
    stored = read(client, draft_id, AGENT).json()
    assert stored["status"] == "confirmed"
    assert stored["resolved_by"] == "alice"


def test_the_owner_can_reject(client: TestClient) -> None:
    draft_id = draft_for(client, "alice")["draft_id"]
    assert reject(client, draft_id, BOB).status_code == 404
    response = reject(client, draft_id, ALICE)
    assert response.status_code == 200
    assert response.json()["status"] == "rejected"


def test_agents_still_cannot_confirm_or_reject(client: TestClient) -> None:
    draft_id = draft_for(client, "alice")["draft_id"]
    assert confirm(client, draft_id, AGENT).status_code == 403
    assert reject(client, draft_id, AGENT).status_code == 403


def test_unknown_and_foreign_drafts_answer_alike(client: TestClient) -> None:
    foreign = draft_for(client, "alice")["draft_id"]
    missing = "00000000-0000-4000-8000-000000000000"
    for draft_id in (foreign, missing):
        response = read(client, draft_id, BOB)
        assert (response.status_code, response.json()) == (404, {"detail": "Draft not found"})


# --- migration 0009 ---------------------------------------------------------------------------


@pytest.fixture
def migrated(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    url = f"sqlite+pysqlite:///{tmp_path / 'migrate.db'}"
    monkeypatch.setenv("ASGP_DATABASE_URL", url)
    get_settings.cache_clear()
    config = Config()
    config.set_main_option("script_location", str(BACKEND / "migrations"))
    engine = sa.create_engine(url)
    yield config, engine
    engine.dispose()
    get_settings.cache_clear()


def test_migration_0009_expires_pending_legacy_drafts(migrated) -> None:
    config, engine = migrated
    command.upgrade(config, "0008_owner_policies")
    now = "2026-01-01 00:00:00"
    with engine.begin() as db:
        for draft_id, status in (("pending-draft", "pending"), ("confirmed-draft", "confirmed")):
            db.execute(
                sa.text(
                    "INSERT INTO intent_drafts (id, intent, status, proposal, drafted_by,"
                    " created_by, created_at, expires_at)"
                    " VALUES (:id, 'Read', :status, '{}', 'rules', 'agent', :now, :now)"
                ),
                {"id": draft_id, "status": status, "now": now},
            )

    command.upgrade(config, "head")

    columns = {column["name"] for column in sa.inspect(engine).get_columns("intent_drafts")}
    assert "owner" in columns
    with engine.connect() as db:
        rows = {
            row.id: (row.status, row.owner)
            for row in db.execute(sa.text("SELECT id, status, owner FROM intent_drafts"))
        }
    # No backfill: legacy drafts stay unowned (no key matches), and pending ones expire.
    assert rows == {"pending-draft": ("expired", None), "confirmed-draft": ("confirmed", None)}

    command.downgrade(config, "0008_owner_policies")
    columns = {column["name"] for column in sa.inspect(engine).get_columns("intent_drafts")}
    assert "owner" not in columns
