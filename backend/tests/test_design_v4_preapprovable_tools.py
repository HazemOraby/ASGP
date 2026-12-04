"""Design v4: the ``preapprovable`` flag on tools (FR-4.3)."""

from pathlib import Path

import pytest
from app.db.models import ToolRecord
from app.domain.tools import ToolCategory, ToolDefinition, ToolSensitivity
from app.main import create_app
from fastapi.testclient import TestClient
from pydantic import ValidationError

ADMIN = "admin-key-0123456789abcdef"
USER = "user-key-0123456789abcdef"
AGENT = "agent-key-0123456789abcdef"
KEYS = f"admin:ops:{ADMIN},user:alice:{USER},agent:test-agent:{AGENT}"
API = "/api/v1"


def h(key: str) -> dict[str, str]:
    return {"X-ASGP-Key": key}


@pytest.fixture
def client(tmp_path: Path) -> TestClient:
    url = f"sqlite+pysqlite:///{(tmp_path / 'tools.db').as_posix()}"
    return TestClient(
        create_app(database_url=url, initialize_schema=True, auth_mode="required", api_keys=KEYS)
    )


def register(client: TestClient, key: str = ADMIN, **tool):
    return client.post(f"{API}/tools/register", json=tool, headers=h(key))


def test_flag_defaults_to_false_and_an_admin_can_set_and_clear_it(client: TestClient) -> None:
    plain = register(client, name="post_update", category="external")
    assert plain.json()["preapprovable"] is False
    marked = register(client, name="post_update", category="external", preapprovable=True)
    assert marked.status_code == 201, marked.text
    assert marked.json()["preapprovable"] is True
    listed = client.get(f"{API}/tools", headers=h(AGENT)).json()
    assert [tool["preapprovable"] for tool in listed] == [True]
    # Metadata refreshes preserve the admin's pre-approval setting when omitted.
    preserved = register(client, name="post_update", category="external")
    assert preserved.json()["preapprovable"] is True
    # An explicit false still clears it.
    cleared = register(client, name="post_update", category="external", preapprovable=False)
    assert cleared.json()["preapprovable"] is False


@pytest.mark.parametrize(
    "tool",
    [
        {"name": "pay_invoice", "category": "payment"},
        {"name": "delete_records", "category": "delete"},
        {"name": "rotate_keys", "category": "admin"},
        {"name": "wire_funds", "category": "external", "sensitivity": "critical"},
        {"name": "wipe_disk", "category": "other", "sensitivity": "critical"},
    ],
)
def test_payment_delete_admin_and_critical_tools_are_refused(client: TestClient, tool) -> None:
    refused = register(client, **tool, preapprovable=True)
    assert refused.status_code == 422, refused.text
    assert "never be pre-approvable" in refused.text
    assert client.get(f"{API}/tools", headers=h(AGENT)).json() == []  # nothing was stored
    # The same tool without the flag registers normally.
    assert register(client, **tool).status_code == 201


def test_a_refused_change_leaves_the_registered_tool_untouched(client: TestClient) -> None:
    assert register(client, name="post_update", category="external", preapprovable=True).is_success
    refused = register(client, name="post_update", category="payment", preapprovable=True)
    assert refused.status_code == 422
    [tool] = client.get(f"{API}/tools", headers=h(AGENT)).json()
    assert (tool["category"], tool["preapprovable"]) == ("external", True)


def test_re_registration_cannot_carry_preapprovable_into_a_forbidden_category(
    client: TestClient,
) -> None:
    assert register(client, name="post_update", category="external", preapprovable=True).is_success
    refused = register(client, name="post_update", category="payment")
    assert refused.status_code == 422
    [tool] = client.get(f"{API}/tools", headers=h(AGENT)).json()
    assert (tool["category"], tool["preapprovable"]) == ("external", True)


def test_only_administrators_can_set_the_flag(client: TestClient) -> None:
    for key in (USER, AGENT):
        refused = register(client, key, name="post_update", category="external", preapprovable=True)
        assert refused.status_code == 403


def test_model_rule_and_high_sensitivity_boundary() -> None:
    # High sensitivity is allowed to carry the flag; critical is not.
    assert ToolDefinition(
        name="send_email",
        category=ToolCategory.EXTERNAL,
        sensitivity=ToolSensitivity.HIGH,
        preapprovable=True,
    ).preapprovable
    with pytest.raises(ValidationError):
        ToolDefinition(name="pay", category=ToolCategory.PAYMENT, preapprovable=True)


def test_a_tampered_row_never_reads_back_as_preapprovable(client: TestClient) -> None:
    """Defence in depth: a payment tool whose stored flag is true is read as not pre-approvable."""
    assert register(client, name="pay_invoice", category="payment").is_success
    store = client.app.state.services.store
    with store.database.session() as db:
        db.get(ToolRecord, "pay_invoice").preapprovable = True
        db.commit()
    assert store.get_tool("pay_invoice").preapprovable is False
    [tool] = client.get(f"{API}/tools", headers=h(AGENT)).json()
    assert tool["preapprovable"] is False
