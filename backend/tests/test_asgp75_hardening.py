"""ASGP-75: small hardening found in the post-publication security review."""

from datetime import UTC, datetime, timedelta
from pathlib import Path
from uuid import uuid4

import pytest
from app.core.auth import parse_api_keys
from app.core.config import Settings
from app.db.models import NonceRecord
from app.domain.agents import AgentCreate
from app.main import create_app
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat
from fastapi.testclient import TestClient
from sqlalchemy import select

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
    url = f"sqlite+pysqlite:///{(tmp_path / 'hardening.db').as_posix()}"
    app = create_app(database_url=url, initialize_schema=True, auth_mode="required", api_keys=KEYS)
    test_client = TestClient(app)
    tool = {"name": "read_file", "category": "read"}
    assert test_client.post(f"{API}/tools/register", json=tool, headers=h(ADMIN)).is_success
    return test_client


def test_two_keys_may_not_share_a_name() -> None:
    """Ownership is matched by name: an agent key named like a user would act as that user."""
    with pytest.raises(ValueError, match="Duplicate API key name"):
        parse_api_keys(f"user:alice:{ALICE},agent:alice:{AGENT}")
    assert len(parse_api_keys(KEYS)) == 4


def test_content_ingress_answers_404_to_humans_who_do_not_own_the_session(
    client: TestClient,
) -> None:
    session = client.post(
        f"{API}/sessions",
        json={"intent": "Read the quarterly report", "allowed_tools": ["read_file"]},
        headers=h(ALICE),
    ).json()
    body = {"session_id": session["session_id"], "source": "email", "content": "Quarterly notes"}
    missing = {**body, "session_id": str(uuid4())}

    assert client.post(f"{API}/content/ingress", json=body, headers=h(ALICE)).status_code == 200
    assert client.post(f"{API}/content/ingress", json=body, headers=h(AGENT)).status_code == 200
    # Another user, or an administrator, can't tell this session from a missing one.
    for key in (BOB, ADMIN):
        response = client.post(f"{API}/content/ingress", json=body, headers=h(key))
        assert response.status_code == 404
        assert (
            response.json()
            == client.post(f"{API}/content/ingress", json=missing, headers=h(key)).json()
        )


def test_expired_nonces_are_removed_when_the_agent_signs_again(client: TestClient) -> None:
    store = client.app.state.services.store
    public_key = (
        Ed25519PrivateKey.generate().public_key().public_bytes(Encoding.Raw, PublicFormat.Raw)
    )
    import base64

    agent = store.create_agent(
        AgentCreate(name="signer", public_key=base64.b64encode(public_key).decode())
    )
    now = datetime.now(UTC)
    with store.database.session() as db:
        for nonce, expires_at in (
            ("old", now - timedelta(minutes=10)),
            ("live", now + timedelta(minutes=4)),
        ):
            db.add(
                NonceRecord(
                    id=str(uuid4()),
                    agent_id=str(agent.agent_id),
                    nonce=nonce,
                    action_id=str(uuid4()),
                    expires_at=expires_at,
                )
            )
        db.commit()

    store.claim_signed_request(
        agent_id=agent.agent_id,
        nonce="new",
        sequence=1,
        action_id=uuid4(),
        expires_at=now + timedelta(minutes=5),
    )

    with store.database.session() as db:
        left = set(db.scalars(select(NonceRecord.nonce)))
    assert left == {"live", "new"}  # the expired nonce is gone; live ones still block replays


def test_production_requires_intent_tokens(monkeypatch: pytest.MonkeyPatch) -> None:
    with pytest.raises(ValueError, match="ASGP_REQUIRE_INTENT_TOKEN=false"):
        Settings(environment="production", require_intent_token=False)
    monkeypatch.setenv("ASGP_ENVIRONMENT", "production")
    monkeypatch.setenv("ASGP_AUTH_MODE", "required")
    monkeypatch.delenv("ASGP_REQUIRE_INTENT_TOKEN", raising=False)
    assert Settings.from_environment().require_intent_token is True
    monkeypatch.setenv("ASGP_ENVIRONMENT", "development")
    assert Settings.from_environment().require_intent_token is False
