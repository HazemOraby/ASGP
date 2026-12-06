"""ASGP-85: a user may name one backup approver for the approvals of their sessions."""

from pathlib import Path

from app.main import create_app
from fastapi.testclient import TestClient

ADMIN = "admin-key-0123456789abcdef"
ALICE = "alice-key-0123456789abcdef"
BOB = "bob-key-0123456789abcdef"
CAROL = "carol-key-0123456789abcdef"
AGENT = "agent-key-0123456789abcdef"
KEYS = (
    f"admin:ops:{ADMIN},user:alice:{ALICE},user:bob:{BOB},user:carol:{CAROL},"
    f"agent:demo-agent:{AGENT}"
)


def h(key: str) -> dict[str, str]:
    return {"X-ASGP-Key": key}


def make_client(tmp_path: Path) -> TestClient:
    app = create_app(
        database_url=f"sqlite+pysqlite:///{(tmp_path / 'asgp85.db').as_posix()}",
        initialize_schema=True,
        auth_mode="required",
        api_keys=KEYS,
        rate_limit_enabled=False,
    )
    client = TestClient(app)
    client.post(
        "/api/v1/tools/register",
        headers=h(ADMIN),
        json={"name": "create_archive", "sensitivity": "medium", "category": "write"},
    ).raise_for_status()
    return client


def escalate(client: TestClient, tmp_path: Path, owner_key: str = ALICE) -> tuple[str, str]:
    """An ESCALATE in a session of ``owner_key``: (session_id, approval_id)."""
    session = client.post(
        "/api/v1/sessions",
        headers=h(owner_key),
        json={
            "intent": "Create a review archive",
            "allowed_tools": ["create_archive"],
            "allowed_paths": [str(tmp_path)],
        },
    )
    session.raise_for_status()
    session_id = session.json()["session_id"]
    decision = client.post(
        "/api/v1/actions/verify",
        headers=h(AGENT),
        json={
            "session_id": session_id,
            "tool_name": "create_archive",
            "parameters": {"path": str(tmp_path / "review.zip")},
        },
    ).json()
    assert decision["outcome"] == "ESCALATE", decision
    return session_id, decision["approval_id"]


def test_only_another_user_key_can_be_named(tmp_path: Path) -> None:
    with make_client(tmp_path) as client:
        for backup in ("alice", "ops", "demo-agent", "nobody"):
            response = client.put(
                "/api/v1/approvals/backup", headers=h(ALICE), json={"backup": backup}
            )
            assert response.status_code == 422, backup
        assert client.get("/api/v1/approvals/backup", headers=h(ALICE)).status_code == 404
        agent = client.put("/api/v1/approvals/backup", headers=h(AGENT), json={"backup": "bob"})
        assert agent.status_code == 403


def test_the_backup_sees_and_resolves_only_the_approvals(tmp_path: Path) -> None:
    with make_client(tmp_path) as client:
        session_id, approval_id = escalate(client, tmp_path)
        before = client.get("/api/v1/approvals", headers=h(BOB)).json()
        named = client.put("/api/v1/approvals/backup", headers=h(ALICE), json={"backup": "bob"})
        listed = client.get("/api/v1/approvals", headers=h(BOB)).json()
        single = client.get(f"/api/v1/approvals/{approval_id}", headers=h(BOB))
        # The session itself, its audit and risk stay the owner's.
        session_view = client.get(f"/api/v1/sessions/{session_id}", headers=h(BOB))
        audit_view = client.get(f"/api/v1/audit/{session_id}", headers=h(BOB))
        audit_owner = client.get(f"/api/v1/audit/{session_id}", headers=h(ALICE))
        # Carol is not the backup, and the admin never is.
        carol = client.post(
            f"/api/v1/approvals/{approval_id}/resolve",
            headers=h(CAROL),
            json={"resolution": "approved"},
        )
        admin = client.get(f"/api/v1/approvals/{approval_id}", headers=h(ADMIN))
        resolved = client.post(
            f"/api/v1/approvals/{approval_id}/resolve",
            headers=h(BOB),
            json={"resolution": "approved"},
        )
        owner_view = client.get(f"/api/v1/approvals/{approval_id}", headers=h(ALICE)).json()

    assert before == []
    assert named.status_code == 200 and named.json()["backup"] == "bob"
    assert [item["approval_id"] for item in listed] == [approval_id]
    assert single.status_code == 200
    assert session_view.status_code == 404
    assert audit_view.status_code == 404
    assert audit_owner.status_code == 200
    assert carol.status_code == 404
    assert admin.status_code == 404
    assert resolved.status_code == 200
    assert owner_view["status"] == "approved"
    assert owner_view["resolved_by"] == "bob"  # the owner sees who decided


def test_revoking_or_replacing_ends_access_and_keeps_the_history(tmp_path: Path) -> None:
    with make_client(tmp_path) as client:
        _, approval_id = escalate(client, tmp_path)
        client.put("/api/v1/approvals/backup", headers=h(ALICE), json={"backup": "bob"})
        client.put("/api/v1/approvals/backup", headers=h(ALICE), json={"backup": "carol"})
        bob_after_replace = client.get(f"/api/v1/approvals/{approval_id}", headers=h(BOB))
        carol_view = client.get(f"/api/v1/approvals/{approval_id}", headers=h(CAROL))
        revoked = client.delete("/api/v1/approvals/backup", headers=h(ALICE))
        carol_after = client.post(
            f"/api/v1/approvals/{approval_id}/resolve",
            headers=h(CAROL),
            json={"resolution": "approved"},
        )
        again = client.delete("/api/v1/approvals/backup", headers=h(ALICE))
        history = client.get("/api/v1/approvals/backup/history", headers=h(ALICE)).json()
        bob_history = client.get("/api/v1/approvals/backup/history", headers=h(BOB)).json()
        still_pending = client.get(f"/api/v1/approvals/{approval_id}", headers=h(ALICE)).json()

    assert bob_after_replace.status_code == 404
    assert carol_view.status_code == 200
    assert revoked.status_code == 204
    assert carol_after.status_code == 404
    assert again.status_code == 404
    assert [(item["backup"], item["revoked_at"] is not None) for item in history] == [
        ("bob", True),
        ("carol", True),
    ]
    assert bob_history == []  # each user sees only the backups they named
    assert still_pending["status"] == "pending"


def test_a_backup_cannot_approve_a_block(tmp_path: Path) -> None:
    with make_client(tmp_path) as client:
        client.put("/api/v1/approvals/backup", headers=h(ALICE), json={"backup": "bob"})
        session = client.post(
            "/api/v1/sessions",
            headers=h(ALICE),
            json={"intent": "Create a review archive", "allowed_tools": ["create_archive"]},
        ).json()
        blocked = client.post(
            "/api/v1/actions/verify",
            headers=h(AGENT),
            json={
                "session_id": session["session_id"],
                "tool_name": "delete_everything",
                "parameters": {},
            },
        ).json()
        listed = client.get("/api/v1/approvals", headers=h(BOB)).json()

    assert blocked["outcome"] == "BLOCK"
    assert blocked["approval_id"] is None
    assert listed == []


def test_the_owner_can_still_resolve_and_a_resolved_approval_is_final(tmp_path: Path) -> None:
    with make_client(tmp_path) as client:
        _, approval_id = escalate(client, tmp_path)
        client.put("/api/v1/approvals/backup", headers=h(ALICE), json={"backup": "bob"})
        owner = client.post(
            f"/api/v1/approvals/{approval_id}/resolve",
            headers=h(ALICE),
            json={"resolution": "rejected"},
        )
        backup = client.post(
            f"/api/v1/approvals/{approval_id}/resolve",
            headers=h(BOB),
            json={"resolution": "approved"},
        )
    assert owner.status_code == 200
    assert backup.status_code == 409


def test_the_backup_reads_the_escalated_call_it_decides_on(tmp_path: Path) -> None:
    with make_client(tmp_path) as client:
        _, approval_id = escalate(client, tmp_path)
        not_yet = client.get(f"/api/v1/approvals/{approval_id}/action", headers=h(BOB))
        client.put("/api/v1/approvals/backup", headers=h(ALICE), json={"backup": "bob"})
        backup = client.get(f"/api/v1/approvals/{approval_id}/action", headers=h(BOB))
        owner = client.get(f"/api/v1/approvals/{approval_id}/action", headers=h(ALICE))
        other = client.get(f"/api/v1/approvals/{approval_id}/action", headers=h(CAROL))
        agent = client.get(f"/api/v1/approvals/{approval_id}/action", headers=h(AGENT))

    assert not_yet.status_code == 404
    assert backup.status_code == 200 and backup.json() == owner.json()
    body = backup.json()
    assert body["owner"] == "alice" and body["tool_name"] == "create_archive"
    assert body["safe_parameters"] == {"path": str(tmp_path / "review.zip")}
    assert body["reason_codes"]
    assert other.status_code == 404
    assert agent.status_code == 403
