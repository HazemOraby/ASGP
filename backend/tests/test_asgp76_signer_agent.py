"""ASGP-76: an Ed25519 signing identity belongs to one agent API key."""

from pathlib import Path

from app.domain.agents import AgentCreate
from app.main import create_app
from asgp_sdk import ActionRequest, Ed25519KeyPair
from fastapi.testclient import TestClient

ADMIN = "admin-key-0123456789abcdef"
USER = "user-key-0123456789abcdef"
AGENT_A = "agent-a-key-0123456789abcdef"
AGENT_B = "agent-b-key-0123456789abcdef"
KEYS = f"admin:ops:{ADMIN},user:alice:{USER},agent:agent-a:{AGENT_A},agent:agent-b:{AGENT_B}"


def h(key: str) -> dict[str, str]:
    return {"X-ASGP-Key": key}


def make_client(tmp_path: Path) -> TestClient:
    url = f"sqlite+pysqlite:///{(tmp_path / 'asgp76.db').as_posix()}"
    app = create_app(
        database_url=url,
        initialize_schema=True,
        auth_mode="required",
        api_keys=KEYS,
        rate_limit_enabled=False,
    )
    client = TestClient(app)
    client.post(
        "/api/v1/tools/register",
        headers=h(ADMIN),
        json={"name": "read_message", "requires_signature": True},
    ).raise_for_status()
    return client


def register(client: TestClient, keys: Ed25519KeyPair, key_name: str | None) -> dict:
    body: dict[str, str] = {"name": "signer", "public_key": keys.public_key_base64}
    if key_name is not None:
        body["key_name"] = key_name
    return client.post("/api/v1/agents", headers=h(ADMIN), json=body).json()


def new_session(client: TestClient, agent: str | None = None) -> dict:
    body: dict[str, object] = {"intent": "Read demo messages", "allowed_tools": ["read_message"]}
    if agent is not None:
        body["agent"] = agent
    response = client.post("/api/v1/sessions", headers=h(USER), json=body)
    response.raise_for_status()
    return response.json()


def verify(client: TestClient, key: str, session: dict, signer) -> dict:
    action = signer.sign(
        ActionRequest(
            session_id=session["session_id"],
            tool_name="read_message",
            parameters={"message_id": "msg-1"},
        ),
        session["intent_anchor_hash"],
    )
    response = client.post(
        "/api/v1/actions/verify", headers=h(key), json=action.model_dump(mode="json")
    )
    response.raise_for_status()
    return response.json()


def test_registration_names_a_configured_agent_key(tmp_path: Path) -> None:
    keys = Ed25519KeyPair.generate()
    with make_client(tmp_path) as client:
        for key_name in (None, "alice", "ops", "nobody"):
            body: dict[str, str] = {"name": "signer", "public_key": keys.public_key_base64}
            if key_name is not None:
                body["key_name"] = key_name
            response = client.post("/api/v1/agents", headers=h(ADMIN), json=body)
            assert response.status_code == 422, key_name
        created = register(client, keys, "agent-a")
    assert created["key_name"] == "agent-a"


def test_the_owning_agent_key_signs_successfully(tmp_path: Path) -> None:
    keys = Ed25519KeyPair.generate()
    with make_client(tmp_path) as client:
        identity = register(client, keys, "agent-a")
        signer = keys.signer(agent_id=identity["agent_id"])
        unbound = verify(client, AGENT_A, new_session(client), signer)
        bound = verify(client, AGENT_A, new_session(client, agent="agent-a"), signer)
    assert unbound["outcome"] == "ALLOW"
    assert bound["outcome"] == "ALLOW"


def test_another_agent_key_cannot_sign_with_the_identity(tmp_path: Path) -> None:
    keys = Ed25519KeyPair.generate()
    with make_client(tmp_path) as client:
        identity = register(client, keys, "agent-a")
        signer = keys.signer(agent_id=identity["agent_id"])
        # Agent B holds A's private key and uses a session no agent is bound to.
        decision = verify(client, AGENT_B, new_session(client), signer)
        # The refused request did not use up A's sequence: A still signs.
        after = verify(client, AGENT_A, new_session(client), signer)
    assert decision["outcome"] == "BLOCK"
    assert decision["reason_codes"] == ["SIGNER_AGENT_MISMATCH"]
    assert after["outcome"] == "ALLOW"


def test_a_session_bound_to_another_agent_refuses_the_identity(tmp_path: Path) -> None:
    keys = Ed25519KeyPair.generate()
    with make_client(tmp_path) as client:
        identity = register(client, keys, "agent-b")
        signer = keys.signer(agent_id=identity["agent_id"])
        # Agent A sends, in A's own session, a request signed with B's identity.
        decision = verify(client, AGENT_A, new_session(client, agent="agent-a"), signer)
    assert decision["outcome"] == "BLOCK"
    assert decision["reason_codes"] == ["SIGNER_AGENT_MISMATCH"]


def test_an_identity_registered_before_the_binding_is_refused(tmp_path: Path) -> None:
    keys = Ed25519KeyPair.generate()
    with make_client(tmp_path) as client:
        store = client.app.state.services.store  # type: ignore[attr-defined]
        legacy = store.create_agent(AgentCreate(name="old", public_key=keys.public_key_base64))
        assert legacy.key_name is None
        decision = verify(
            client, AGENT_A, new_session(client), keys.signer(agent_id=str(legacy.agent_id))
        )
    assert decision["outcome"] == "BLOCK"
    assert decision["reason_codes"] == ["SIGNER_NOT_BOUND"]


def test_auth_disabled_mode_keeps_key_name_optional(tmp_path: Path) -> None:
    url = f"sqlite+pysqlite:///{(tmp_path / 'dev.db').as_posix()}"
    keys = Ed25519KeyPair.generate()
    with TestClient(create_app(database_url=url, initialize_schema=True)) as client:
        client.post(
            "/api/v1/tools/register", json={"name": "read_message", "requires_signature": True}
        ).raise_for_status()
        identity = client.post(
            "/api/v1/agents", json={"name": "dev", "public_key": keys.public_key_base64}
        ).json()
        session = client.post(
            "/api/v1/sessions",
            json={"intent": "Read demo messages", "allowed_tools": ["read_message"]},
        ).json()
        decision = verify(client, "", session, keys.signer(agent_id=identity["agent_id"]))
    assert decision["outcome"] == "ALLOW"
