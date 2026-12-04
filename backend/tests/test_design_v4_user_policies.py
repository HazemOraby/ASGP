"""Design v4: per-user deny rules (FR-6.3) next to global policies (FR-6.2)."""

from pathlib import Path

import pytest
from app.domain.sessions import SessionCreate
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
    url = f"sqlite+pysqlite:///{(tmp_path / 'policies.db').as_posix()}"
    app = create_app(database_url=url, initialize_schema=True, auth_mode="required", api_keys=KEYS)
    test_client = TestClient(app)
    tool = {"name": "search_docs", "category": "read"}
    assert test_client.post(f"{API}/tools/register", json=tool, headers=h(ADMIN)).is_success
    return test_client


def deny(name: str, word: str) -> dict:
    return {
        "name": name,
        "effect": "deny",
        "tool_name": "search_docs",
        "rules": [{"field": "query", "operator": "contains", "value": word}],
    }


def create_policy(client: TestClient, key: str, body: dict, scope: str | None = None):
    params = {} if scope is None else {"scope": scope}
    return client.post(f"{API}/policies", json=body, headers=h(key), params=params)


def new_session(client: TestClient, key: str) -> str:
    response = client.post(
        f"{API}/sessions",
        json={
            "intent": "Search the docs for the quarterly report",
            "allowed_tools": ["search_docs"],
        },
        headers=h(key),
    )
    assert response.status_code == 201, response.text
    return response.json()["session_id"]


def verify(client: TestClient, session_id: str, query: str) -> dict:
    response = client.post(
        f"{API}/actions/verify",
        json={"session_id": session_id, "tool_name": "search_docs", "parameters": {"query": query}},
        headers=h(AGENT),
    )
    assert response.status_code == 200, response.text
    return response.json()


def test_owner_comes_from_the_callers_key(client: TestClient) -> None:
    own = create_policy(client, ALICE, deny("ALICE_NO_SALARY", "salary"))
    assert own.status_code == 201, own.text
    assert own.json()["owner"] == "alice"

    global_policy = create_policy(client, ADMIN, deny("NO_PAYROLL", "payroll"))
    assert global_policy.status_code == 201
    assert global_policy.json()["owner"] is None  # an administrator's policy is global

    admin_own = create_policy(client, ADMIN, deny("OPS_NO_DRAFTS", "draft"), scope="own")
    assert admin_own.json()["owner"] == "ops"

    # The owner can never be chosen in the request body.
    forged = create_policy(client, ALICE, deny("FORGED", "x") | {"owner": "bob"})
    assert forged.status_code == 422


def test_only_an_administrator_can_create_a_global_policy(client: TestClient) -> None:
    refused = create_policy(client, ALICE, deny("ALICE_GLOBAL", "salary"), scope="global")
    assert refused.status_code == 403
    assert create_policy(client, AGENT, deny("AGENT_RULE", "salary")).status_code == 403
    assert (
        create_policy(client, ALICE, deny("BAD_SCOPE", "salary"), scope="team").status_code == 422
    )
    assert client.get(f"{API}/policies", headers=h(ADMIN)).json() == []  # nothing was stored


def test_a_users_rule_applies_only_to_that_users_sessions(client: TestClient) -> None:
    assert create_policy(client, ALICE, deny("ALICE_NO_SALARY", "salary")).is_success
    alice_session, bob_session = new_session(client, ALICE), new_session(client, BOB)

    blocked = verify(client, alice_session, "quarterly report salary table")
    assert blocked["outcome"] == "BLOCK"
    assert blocked["reason_codes"] == ["POLICY_ALICE_NO_SALARY"]

    # The same call in another user's session is not touched by Alice's rule.
    untouched = verify(client, bob_session, "quarterly report salary table")
    assert untouched["outcome"] == "ALLOW"
    assert "POLICY_ALICE_NO_SALARY" not in untouched["reason_codes"]
    # And Alice's other calls still pass.
    assert verify(client, alice_session, "quarterly report")["outcome"] == "ALLOW"


def test_a_user_rule_can_only_tighten_a_global_policy(client: TestClient) -> None:
    assert create_policy(client, ADMIN, deny("NO_PAYROLL", "payroll")).is_success
    # Alice adds rules of her own, including one on the very same words.
    assert create_policy(client, ALICE, deny("ALICE_NO_SALARY", "salary")).is_success
    assert create_policy(client, ALICE, deny("ALICE_PAYROLL", "payroll")).is_success
    alice_session, bob_session = new_session(client, ALICE), new_session(client, BOB)

    # The global deny still blocks in every session, and it is the one reported.
    for session_id in (alice_session, bob_session):
        blocked = verify(client, session_id, "quarterly report payroll")
        assert blocked["outcome"] == "BLOCK"
        assert blocked["reason_codes"] == ["POLICY_NO_PAYROLL"]
    # Her own rule adds a block for her only.
    assert verify(client, alice_session, "quarterly report salary")["outcome"] == "BLOCK"
    assert verify(client, bob_session, "quarterly report salary")["outcome"] == "ALLOW"


def test_other_users_rules_are_not_listed(client: TestClient) -> None:
    assert create_policy(client, ADMIN, deny("NO_PAYROLL", "payroll")).is_success
    assert create_policy(client, ALICE, deny("ALICE_NO_SALARY", "salary")).is_success

    def names(key: str) -> list[str]:
        return [policy["name"] for policy in client.get(f"{API}/policies", headers=h(key)).json()]

    assert names(ALICE) == ["NO_PAYROLL", "ALICE_NO_SALARY"]  # global first, then her own
    assert names(BOB) == ["NO_PAYROLL"]
    assert names(ADMIN) == ["NO_PAYROLL"]  # not even an administrator sees a user's rules
    assert client.get(f"{API}/policies", headers=h(AGENT)).status_code == 403


def test_policy_names_are_unique_across_owners(client: TestClient) -> None:
    assert create_policy(client, ALICE, deny("NO_SALARY", "salary")).is_success
    assert create_policy(client, BOB, deny("NO_SALARY", "salary")).status_code == 409


def test_disable_and_delete_policy_are_owner_scoped(client: TestClient) -> None:
    alice_policy = create_policy(client, ALICE, deny("ALICE_NO_SALARY", "salary")).json()
    policy_id = alice_policy["policy_id"]
    path = f"{API}/policies/{policy_id}"
    session_id = new_session(client, ALICE)

    # Neither another user nor an admin can inspect or change Alice's policy.
    for key in (BOB, ADMIN):
        assert client.put(f"{path}/disable", headers=h(key)).status_code == 404
        assert client.delete(path, headers=h(key)).status_code == 404
    assert client.get(f"{API}/policies", headers=h(ALICE)).json()[0]["enabled"] is True
    assert verify(client, session_id, "quarterly report salary")["outcome"] == "BLOCK"

    disabled = client.put(f"{path}/disable", headers=h(ALICE))
    assert disabled.status_code == 200, disabled.text
    assert disabled.json()["enabled"] is False
    assert client.get(f"{API}/policies", headers=h(ALICE)).json()[0]["enabled"] is False
    assert verify(client, session_id, "quarterly report salary")["outcome"] == "ALLOW"
    assert client.delete(path, headers=h(ALICE)).status_code == 204
    assert client.get(f"{API}/policies", headers=h(ALICE)).json() == []


def test_admin_can_disable_and_delete_global_policy_but_agent_cannot(client: TestClient) -> None:
    policy = create_policy(client, ADMIN, deny("GLOBAL_BLOCK", "payroll")).json()
    path = f"{API}/policies/{policy['policy_id']}"
    session_id = new_session(client, BOB)
    assert verify(client, session_id, "quarterly report payroll")["outcome"] == "BLOCK"
    assert client.put(f"{path}/disable", headers=h(AGENT)).status_code == 403
    disabled = client.put(f"{path}/disable", headers=h(ADMIN))
    assert disabled.status_code == 200 and disabled.json()["enabled"] is False
    assert verify(client, session_id, "quarterly report payroll")["outcome"] == "ALLOW"
    assert client.delete(path, headers=h(ADMIN)).status_code == 204
    assert client.delete(path, headers=h(ADMIN)).status_code == 404


def test_policy_management_requires_authentication(client: TestClient) -> None:
    policy = create_policy(client, ALICE, deny("ALICE_NO_SALARY", "salary")).json()
    path = f"{API}/policies/{policy['policy_id']}"
    assert client.put(f"{path}/disable").status_code == 401
    assert client.delete(path).status_code == 401


def test_cors_preflight_allows_policy_delete(client: TestClient) -> None:
    response = client.options(
        f"{API}/policies/00000000-0000-0000-0000-000000000000",
        headers={
            "Origin": "http://localhost:5173",
            "Access-Control-Request-Method": "DELETE",
            "Access-Control-Request-Headers": "x-asgp-key",
        },
    )
    assert response.status_code == 200
    assert "DELETE" in response.headers["access-control-allow-methods"]


def test_an_unowned_session_is_governed_by_global_policies_only(client: TestClient) -> None:
    assert create_policy(client, ADMIN, deny("NO_PAYROLL", "payroll")).is_success
    assert create_policy(client, ALICE, deny("ALICE_NO_SALARY", "salary")).is_success
    store = client.app.state.services.store
    legacy = store.create_session(
        SessionCreate(intent="Search the docs", allowed_tools=["search_docs"])
    )
    assert [policy.name for policy in store.policies_for_session(legacy)] == ["NO_PAYROLL"]
    assert [policy.name for policy in store.list_policies()] == ["NO_PAYROLL"]
