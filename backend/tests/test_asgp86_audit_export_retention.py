"""ASGP-86: signed audit export per session, offline verification, and audit retention."""

import base64
import json
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from app.core.audit_export import (
    EXPORT_DOMAIN,
    load_public_key,
    sign_export,
    sign_prune,
    verify_export,
)
from app.db.models import AuditPruneRecord, AuditRecord
from app.main import create_app
from app.ops import __main__ as ops_cli
from app.ops.audit_check import (
    apply_retention,
    check_against_checkpoints,
    load_signing_key,
    make_checkpoint,
    write_checkpoint,
)
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from fastapi.testclient import TestClient
from sqlalchemy import select, update

ADMIN = "admin-key-0123456789abcdef"
ALICE = "alice-key-0123456789abcdef"
BOB = "bob-key-0123456789abcdef"
AGENT = "agent-key-0123456789abcdef"
KEYS = f"admin:ops:{ADMIN},user:alice:{ALICE},user:bob:{BOB},agent:demo-agent:{AGENT}"
INTENT_SEED = base64.b64encode(bytes(range(32))).decode("ascii")
CHECKPOINT_SEED = base64.b64encode(bytes(range(2, 34))).decode("ascii")


def h(key: str) -> dict[str, str]:
    return {"X-ASGP-Key": key}


@pytest.fixture
def stack(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """Alice's two sessions with four audited calls each; the first one ended."""
    monkeypatch.setenv("ASGP_INTENT_SIGNING_KEY", INTENT_SEED)
    from app.core.config import get_settings

    get_settings.cache_clear()
    app = create_app(
        database_url=f"sqlite+pysqlite:///{(tmp_path / 'asgp86.db').as_posix()}",
        initialize_schema=True,
        auth_mode="required",
        api_keys=KEYS,
        rate_limit_enabled=False,
    )
    get_settings.cache_clear()
    client = TestClient(app)
    client.post(
        "/api/v1/tools/register", headers=h(ADMIN), json={"name": "read_message"}
    ).raise_for_status()
    sessions = []
    for _ in range(2):
        session_id = client.post(
            "/api/v1/sessions",
            headers=h(ALICE),
            json={"intent": "Read demo messages", "allowed_tools": ["read_message"]},
        ).json()["session_id"]
        for index in range(4):
            client.post(
                "/api/v1/actions/verify",
                headers=h(AGENT),
                json={
                    "session_id": session_id,
                    "tool_name": "read_message",
                    "parameters": {"message_id": f"msg-{index}"},
                },
            ).raise_for_status()
        sessions.append(session_id)
    client.post(f"/api/v1/sessions/{sessions[0]}/revoke", headers=h(ALICE)).raise_for_status()
    public = client.get("/api/v1/intents/public-key").json()["public_key"]
    with client:
        yield client, app.state.services.store, sessions, load_public_key(public)


def _export(client: TestClient, session_id: str, key: str = ALICE):
    return client.get(f"/api/v1/audit/{session_id}/export", headers=h(key))


def _age_events(store, session_id: str, sequences: range, days: int = 40) -> None:
    """Make some events old. created_at is part of each entry hash, so the chain is rebuilt
    the way it would have been written then (test-only shortcut)."""
    from app.core.canonical import audit_entry_hash
    from app.db.models import AuditHeadRecord

    old = datetime.now(UTC) - timedelta(days=days)
    with store.database.session() as db:
        records = db.scalars(
            select(AuditRecord)
            .where(AuditRecord.session_id == session_id)
            .order_by(AuditRecord.sequence)
        ).all()
        previous = "0" * 64
        for record in records:
            if record.sequence in sequences:
                record.created_at = old + timedelta(seconds=record.sequence)
            record.previous_hash = previous
            record.entry_hash = audit_entry_hash(
                event_id=record.id,
                action_id=record.action_id,
                session_id=record.session_id,
                sequence=record.sequence,
                tool_name=record.tool_name,
                safe_parameters=record.safe_parameters,
                outcome=record.outcome,
                reason_codes=list(record.reason_codes),
                risk_before=record.risk_before,
                risk_after=record.risk_after,
                finding_codes=list(record.finding_codes),
                stage_timings_ms=record.stage_timings_ms,
                previous_hash=previous,
                created_at=record.created_at,
                intent_anchor_hash=record.intent_anchor_hash,
                decided_by=record.decided_by,
                actor=record.actor,
                action_risk=record.action_risk,
            )
            previous = record.entry_hash
        db.execute(
            update(AuditHeadRecord)
            .where(AuditHeadRecord.session_id == session_id)
            .values(last_hash=previous)
        )
        db.commit()


# Export


def test_owner_exports_a_signed_trail_that_verifies_offline(stack) -> None:
    client, _, sessions, public = stack
    response = _export(client, sessions[1])
    assert response.status_code == 200
    assert "attachment" in response.headers["content-disposition"]
    export = response.json()
    assert export["session_id"] == sessions[1]
    assert [event["sequence"] for event in export["events"]] == [1, 2, 3, 4]
    assert export["head"] == {
        "last_sequence": 4,
        "last_hash": export["events"][-1]["entry_hash"],
        "event_count": 4,
    }
    assert export["pruned"] is None
    assert export["signature"]["kid"]
    assert verify_export(export, public) == []


def test_export_is_owner_only(stack) -> None:
    client, _, sessions, _ = stack
    assert _export(client, sessions[1], BOB).status_code == 404
    assert _export(client, sessions[1], ADMIN).status_code == 404
    assert _export(client, sessions[1], AGENT).status_code in {403, 404}
    assert client.get(f"/api/v1/audit/{sessions[1]}/export").status_code == 401


def test_offline_check_catches_changes_and_the_wrong_key(stack) -> None:
    client, store, sessions, public = stack
    export = _export(client, sessions[1]).json()

    edited = json.loads(json.dumps(export))
    edited["events"][1]["tool_name"] = "delete_everything"
    assert "signature is invalid" in verify_export(edited, public)[0]

    other = Ed25519PrivateKey.generate()
    assert "not signed with the given public key" in verify_export(export, other.public_key())[0]

    # Re-signed after the change with someone else's key: still refused.
    unsigned = {k: v for k, v in edited.items() if k != "signature"}
    assert (
        "not signed with the given public key"
        in verify_export(sign_export(unsigned, other, "x"), public)[0]
    )

    # A trail changed before export (a rewritten database) is signed, but the chain breaks.
    rewritten = {k: v for k, v in edited.items() if k != "signature"}
    intent_key = load_signing_key(INTENT_SEED)
    problems = verify_export(sign_export(rewritten, intent_key, "k"), public)
    assert any("Entry hash mismatch" in problem for problem in problems)


def test_export_signatures_never_verify_as_intent_tokens(stack) -> None:
    client, _, sessions, _ = stack
    export = _export(client, sessions[1]).json()
    from app.core.audit_export import export_message

    assert export_message(export).startswith(EXPORT_DOMAIN)
    assert not export_message(export).startswith(b"v1.")


def test_verify_export_command(stack, tmp_path: Path, capsys) -> None:
    client, _, sessions, public = stack
    path = tmp_path / "export.json"
    path.write_text(_export(client, sessions[1]).text, encoding="utf-8")
    key = client.get("/api/v1/intents/public-key").json()["public_key"]
    assert ops_cli.main(["verify-export", str(path), "--public-key", key]) == 0
    assert "4 event(s), 0 problem(s)" in capsys.readouterr().out

    data = json.loads(path.read_text())
    data["events"][0]["tool_name"] = "send_email"
    path.write_text(json.dumps(data), encoding="utf-8")
    assert ops_cli.main(["verify-export", str(path), "--public-key", key]) == 1
    other = base64.b64encode(Ed25519PrivateKey.generate().public_key().public_bytes_raw())
    assert ops_cli.main(["verify-export", str(path), "--public-key", other.decode()]) == 1
    assert ops_cli.main(["verify-export", str(path), "--public-key", "not-a-key"]) == 2


# Retention


def test_retention_removes_old_events_of_ended_sessions_and_the_chain_still_verifies(
    stack, tmp_path: Path
) -> None:
    client, store, sessions, public = stack
    ended, active = sessions
    _age_events(store, ended, range(1, 3))  # events 1-2 are 40 days old
    _age_events(store, active, range(1, 5))  # all old, but the session is still active
    key = load_signing_key(CHECKPOINT_SEED)
    checkpoints = tmp_path / "checkpoints"
    before = write_checkpoint(checkpoints, make_checkpoint(store, key), keep=10)

    report = apply_retention(store, days=30, signing_key=key, checkpoint_dir=checkpoints)
    assert report.ok, report.verification.problems
    assert report.pruned == {ended: 2}
    assert len(list(checkpoints.iterdir())) == 2  # one more, written before deleting

    with store.database.session() as db:
        left = db.scalars(select(AuditRecord.sequence).where(AuditRecord.session_id == ended)).all()
        assert sorted(left) == [3, 4]
        assert db.get(AuditPruneRecord, ended).through_sequence == 2
        assert db.get(AuditPruneRecord, active) is None

    # With the checkpoint public key the shortened chain verifies; without it, it says why.
    store.audit_prune_public_key = key.public_key()
    result = store.verify_audit_chain(ended)
    assert result.valid and result.event_count == 2
    store.audit_prune_public_key = None
    unchecked = store.verify_audit_chain(ended)
    assert not unchecked.valid
    assert "ASGP_CHECKPOINT_PUBLIC_KEY" in unchecked.errors[0]

    # Checkpoints written before retention still match the database.
    store.audit_prune_public_key = key.public_key()
    assert before.exists()
    assert check_against_checkpoints(store, checkpoints, key.public_key()) == []

    # The export carries the signed retention record and verifies offline with both keys.
    export = _export(client, ended).json()
    assert export["pruned"]["through_sequence"] == 2
    assert [event["sequence"] for event in export["events"]] == [3, 4]
    assert verify_export(export, public, key.public_key()) == []
    assert "ASGP_CHECKPOINT_PUBLIC_KEY" in verify_export(export, public)[0]

    # Running again removes nothing more (events 3-4 are recent).
    assert apply_retention(store, days=30, signing_key=key, checkpoint_dir=checkpoints).pruned == {}


def test_a_forged_retention_record_is_refused(stack) -> None:
    _, store, sessions, _ = stack
    ended = sessions[0]
    trusted = load_signing_key(CHECKPOINT_SEED)
    forger = Ed25519PrivateKey.generate()
    with store.database.session() as db:
        last = db.scalar(
            select(AuditRecord).where(AuditRecord.session_id == ended, AuditRecord.sequence == 2)
        )
        record = sign_prune(
            forger,
            session_id=ended,
            through_sequence=2,
            last_hash=last.entry_hash,
            event_count=2,
            pruned_at=datetime.now(UTC),
        )
        db.add(AuditPruneRecord(**{k: v for k, v in record.items() if k != "version"}))
        db.query(AuditRecord).filter(
            AuditRecord.session_id == ended, AuditRecord.sequence <= 2
        ).delete()
        db.commit()
    store.audit_prune_public_key = trusted.public_key()
    result = store.verify_audit_chain(ended)
    assert not result.valid
    assert "not signed with the audit checkpoint key" in result.errors[0]


def test_retention_does_nothing_when_a_chain_is_broken(stack, tmp_path: Path) -> None:
    _, store, sessions, _ = stack
    ended = sessions[0]
    _age_events(store, ended, range(1, 5))
    with store.database.session() as db:
        db.execute(
            update(AuditRecord)
            .where(AuditRecord.session_id == sessions[1], AuditRecord.sequence == 2)
            .values(tool_name="tampered")
        )
        db.commit()
    key = load_signing_key(CHECKPOINT_SEED)
    report = apply_retention(store, days=30, signing_key=key, checkpoint_dir=tmp_path / "c")
    assert not report.ok and report.pruned == {}
    with store.database.session() as db:
        assert (
            len(db.scalars(select(AuditRecord).where(AuditRecord.session_id == ended)).all()) == 4
        )


def test_prune_command_needs_days_and_the_checkpoint_key(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys
) -> None:
    monkeypatch.delenv("ASGP_AUDIT_RETENTION_DAYS", raising=False)
    monkeypatch.setenv("ASGP_CHECKPOINT_SIGNING_KEY", CHECKPOINT_SEED)
    assert ops_cli.main(["prune", "--checkpoint-dir", str(tmp_path)]) == 2
    assert "ASGP_AUDIT_RETENTION_DAYS" in capsys.readouterr().err
    monkeypatch.setenv("ASGP_AUDIT_RETENTION_DAYS", "0")
    assert ops_cli.main(["prune", "--checkpoint-dir", str(tmp_path)]) == 2
    monkeypatch.delenv("ASGP_CHECKPOINT_SIGNING_KEY")
    monkeypatch.setenv("ASGP_AUDIT_RETENTION_DAYS", "30")
    assert ops_cli.main(["prune", "--checkpoint-dir", str(tmp_path)]) == 2
