"""Design v4: verify and consume accept agent keys only (FR-1.4, NFR-04)."""

from app.main import create_app
from fastapi.testclient import TestClient

ADMIN = "admin-key-0123456789abcdef"
USER = "user-key-0123456789abcdef"
AGENT = "agent-key-0123456789abcdef"
# A human key whose *name* is the one the auth-disabled mode uses internally.
LOOKALIKE = "lookalike-key-0123456789abc"
KEYS = (
    f"admin:ops:{ADMIN},user:alice:{USER},agent:test-agent:{AGENT},"
    f"admin:auth-disabled:{LOOKALIKE}"
)
API = "/api/v1"


def h(key: str) -> dict[str, str]:
    return {"X-ASGP-Key": key}


def make_client(auth_mode: str = "required") -> TestClient:
    app = create_app(
        database_url="sqlite+pysqlite:///:memory:",
        initialize_schema=True,
        auth_mode=auth_mode,
        api_keys=KEYS if auth_mode == "required" else "",
    )
    return TestClient(app)


def prepare(client: TestClient) -> dict:
    client.post(
        f"{API}/tools/register",
        json={"name": "send_email", "sensitivity": "high", "category": "external"},
        headers=h(ADMIN),
    ).raise_for_status()
    session = client.post(
        f"{API}/sessions",
        json={
            "intent": "Send the approved report to the reviewer",
            "allowed_tools": ["send_email"],
            "allowed_destinations": ["reviewer@example.test"],
        },
        headers=h(USER),
    )
    session.raise_for_status()
    return {
        "session_id": session.json()["session_id"],
        "tool_name": "send_email",
        "parameters": {"recipient": "reviewer@example.test"},
    }


def test_verify_refuses_every_human_key_and_records_nothing() -> None:
    with make_client() as client:
        action = prepare(client)
        for key in (USER, ADMIN, LOOKALIKE):
            refused = client.post(f"{API}/actions/verify", json=action, headers=h(key))
            assert refused.status_code == 403, (key, refused.text)
            assert "agent keys only" in refused.json()["detail"]
        # A refused call never reaches the pipeline: no decision, no audit event.
        metrics = client.get(f"{API}/metrics/pipeline", headers=h(USER)).json()
        assert metrics["decision_count"] == 0
        audit = client.get(f"{API}/audit/{action['session_id']}", headers=h(USER)).json()
        assert audit == []

        allowed = client.post(f"{API}/actions/verify", json=action, headers=h(AGENT))
        assert allowed.status_code == 200, allowed.text
        assert allowed.json()["outcome"] == "ESCALATE"


def test_consume_refuses_every_human_key_even_the_approving_owner() -> None:
    with make_client() as client:
        action = prepare(client)
        decision = client.post(f"{API}/actions/verify", json=action, headers=h(AGENT)).json()
        approval_id, action_id = decision["approval_id"], decision["action_id"]
        client.post(
            f"{API}/approvals/{approval_id}/resolve",
            json={"resolution": "approved"},
            headers=h(USER),
        ).raise_for_status()

        for key in (USER, ADMIN, LOOKALIKE):
            refused = client.post(
                f"{API}/approvals/{approval_id}/consume",
                json={"action_id": action_id},
                headers=h(key),
            )
            assert refused.status_code == 403, (key, refused.text)
        # Still approved and unused: a person cannot spend the approval.
        state = client.get(f"{API}/approvals/{approval_id}", headers=h(AGENT)).json()
        assert state["status"] == "approved"

        consumed = client.post(
            f"{API}/approvals/{approval_id}/consume",
            json={"action_id": action_id},
            headers=h(AGENT),
        )
        assert consumed.status_code == 200, consumed.text
        assert consumed.json()["status"] == "consumed"


def test_missing_key_is_still_401_on_agent_only_endpoints() -> None:
    with make_client() as client:
        action = prepare(client)
        assert client.post(f"{API}/actions/verify", json=action).status_code == 401


def test_auth_disabled_development_mode_keeps_working() -> None:
    """auth_mode=disabled has no keys; its built-in principal may call verify (dev and tests
    only: Settings refuses this mode in production)."""
    with make_client(auth_mode="disabled") as client:
        action = prepare(client)
        verified = client.post(f"{API}/actions/verify", json=action)
        assert verified.status_code == 200, verified.text
