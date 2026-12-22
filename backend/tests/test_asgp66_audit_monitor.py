"""ASGP-66: the scheduled audit-chain check and signed audit checkpoints."""

import base64
import json
import logging
from pathlib import Path

import pytest
from app.core.canonical import audit_entry_hash
from app.core.config import get_settings
from app.db.models import AuditHeadRecord, AuditRecord
from app.main import create_app
from app.ops import __main__ as ops_cli
from app.ops.audit_check import (
    checkpoint_files,
    load_signing_key,
    make_checkpoint,
    run_once,
    verify_all,
    verify_checkpoint,
)
from fastapi.testclient import TestClient
from sqlalchemy import select

SEED = base64.b64encode(bytes(range(32))).decode("ascii")
OTHER_SEED = base64.b64encode(bytes(range(1, 33))).decode("ascii")


@pytest.fixture
def audited(tmp_path: Path):
    """A database with two sessions of three audited calls each."""
    url = f"sqlite+pysqlite:///{(tmp_path / 'audit.db').as_posix()}"
    app = create_app(database_url=url, initialize_schema=True)
    sessions = []
    with TestClient(app) as client:
        client.post("/api/v1/tools/register", json={"name": "read_message"})
        for _ in range(2):
            session_id = client.post(
                "/api/v1/sessions",
                json={"intent": "Read demo messages", "allowed_tools": ["read_message"]},
            ).json()["session_id"]
            for index in range(3):
                client.post(
                    "/api/v1/actions/verify",
                    json={
                        "session_id": session_id,
                        "tool_name": "read_message",
                        "parameters": {"message_id": f"msg-{index}"},
                    },
                )
            sessions.append(session_id)
    return app.state.services.store, sessions, url


def _event(db, session_id: str, sequence: int) -> AuditRecord:
    return db.scalar(
        select(AuditRecord).where(
            AuditRecord.session_id == session_id, AuditRecord.sequence == sequence
        )
    )


def _rewrite_chain(store, session_id: str) -> None:
    """Change event 2 and recompute every hash and the head: the chain verifies on its own."""
    with store.database.session() as db:
        previous = "0" * 64
        for sequence in (1, 2, 3):
            event = _event(db, session_id, sequence)
            if sequence == 2:
                event.tool_name = "read_message_rewritten"
            event.previous_hash = previous
            event.entry_hash = audit_entry_hash(
                event_id=event.id,
                action_id=event.action_id,
                session_id=event.session_id,
                sequence=event.sequence,
                tool_name=event.tool_name,
                safe_parameters=event.safe_parameters,
                outcome=event.outcome,
                reason_codes=list(event.reason_codes),
                risk_before=event.risk_before,
                risk_after=event.risk_after,
                finding_codes=list(event.finding_codes),
                stage_timings_ms=event.stage_timings_ms,
                previous_hash=event.previous_hash,
                created_at=event.created_at,
                intent_anchor_hash=event.intent_anchor_hash,
                decided_by=event.decided_by,
                actor=event.actor,
                action_risk=event.action_risk,
            )
            previous = event.entry_hash
        db.get(AuditHeadRecord, session_id).last_hash = previous
        db.commit()


def test_every_chain_verifies(audited) -> None:
    store, sessions, _ = audited
    report = verify_all(store)
    assert report.ok and report.checked == 2


def test_a_tampered_event_is_reported(audited) -> None:
    store, sessions, _ = audited
    with store.database.session() as db:
        _event(db, sessions[1], 2).tool_name = "send_mail"
        db.commit()
    report = verify_all(store)
    assert not report.ok
    assert all(sessions[1] in problem for problem in report.problems)
    assert any("Entry hash mismatch" in problem for problem in report.problems)


def test_a_rewrite_that_verifies_on_its_own_is_caught_by_the_checkpoint(audited) -> None:
    store, sessions, _ = audited
    key = load_signing_key(SEED)
    checkpoint = make_checkpoint(store, key)
    assert verify_checkpoint(store, checkpoint, key.public_key()) == []

    _rewrite_chain(store, sessions[0])
    assert verify_all(store).ok  # the hash chain alone can't see it
    problems = verify_checkpoint(store, checkpoint, key.public_key())
    assert problems == [
        f"session {sessions[0]}: event 3 differs from the checkpoint (the chain was rewritten)"
    ]


def test_removed_events_are_caught_by_the_checkpoint(audited) -> None:
    store, sessions, _ = audited
    key = load_signing_key(SEED)
    checkpoint = make_checkpoint(store, key)
    with store.database.session() as db:
        db.delete(_event(db, sessions[0], 3))
        head = db.get(AuditHeadRecord, sessions[0])
        head.event_count, head.last_sequence = 2, 2
        head.last_hash = _event(db, sessions[0], 2).entry_hash
        db.commit()
    problems = verify_checkpoint(store, checkpoint, key.public_key())
    assert any("event 3 from the checkpoint is missing" in p for p in problems)
    assert any("events were removed" in p for p in problems)


def test_new_events_after_a_checkpoint_are_fine(audited) -> None:
    store, sessions, url = audited
    key = load_signing_key(SEED)
    checkpoint = make_checkpoint(store, key)
    app = create_app(database_url=url)
    with TestClient(app) as client:
        client.post(
            "/api/v1/actions/verify",
            json={
                "session_id": sessions[0],
                "tool_name": "read_message",
                "parameters": {"message_id": "later"},
            },
        )
    assert verify_checkpoint(store, checkpoint, key.public_key()) == []


def test_a_forged_or_edited_checkpoint_is_refused(audited) -> None:
    store, sessions, _ = audited
    key = load_signing_key(SEED)
    forged = make_checkpoint(store, load_signing_key(OTHER_SEED))
    assert "signature" in verify_checkpoint(store, forged, key.public_key())[0]
    edited = make_checkpoint(store, key)
    edited["heads"][sessions[0]]["sequence"] = 1
    assert "signature" in verify_checkpoint(store, edited, key.public_key())[0]


def test_the_scheduled_run_writes_checkpoints_and_keeps_only_the_latest(
    audited, tmp_path: Path
) -> None:
    store, _, _ = audited
    key = load_signing_key(SEED)
    directory = tmp_path / "checkpoints"
    for _ in range(4):
        assert run_once(store, checkpoint_dir=directory, signing_key=key, keep=3).ok
    files = checkpoint_files(directory)
    assert len(files) == 3
    assert set(json.loads(files[-1].read_text())["heads"]) == set(audited[1])


def test_the_scheduled_run_alerts_and_writes_no_checkpoint_when_broken(
    audited, tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    store, sessions, _ = audited
    key = load_signing_key(SEED)
    directory = tmp_path / "checkpoints"
    run_once(store, checkpoint_dir=directory, signing_key=key)
    _rewrite_chain(store, sessions[0])
    with caplog.at_level(logging.ERROR, logger="asgp.audit_monitor"):
        report = run_once(store, checkpoint_dir=directory, signing_key=key)
    assert not report.ok
    assert len(checkpoint_files(directory)) == 1  # the rewritten chain was not signed
    alerts = [r.getMessage() for r in caplog.records if r.levelno == logging.ERROR]
    assert any("AUDIT ALERT" in alert and "rewritten" in alert for alert in alerts)


def test_cli_exit_codes(audited, tmp_path: Path, monkeypatch, capsys) -> None:
    store, sessions, url = audited
    monkeypatch.setenv("ASGP_DATABASE_URL", url)
    monkeypatch.delenv("ASGP_CHECKPOINT_PUBLIC_KEY", raising=False)
    monkeypatch.delenv("ASGP_CHECKPOINT_SIGNING_KEY", raising=False)
    get_settings.cache_clear()
    directory = str(tmp_path / "cp")
    try:
        assert ops_cli.main(["checkpoint", "--checkpoint-dir", directory]) == 2  # no key
        monkeypatch.setenv("ASGP_CHECKPOINT_SIGNING_KEY", SEED)
        assert ops_cli.main(["checkpoint", "--checkpoint-dir", directory]) == 0
        assert ops_cli.main(["verify-audit"]) == 0
        assert "2 audited session(s), 0 problem(s)" in capsys.readouterr().out
        # The checker can hold only the public key.
        assert ops_cli.main(["public-key"]) == 0
        public = capsys.readouterr().out.strip()
        monkeypatch.delenv("ASGP_CHECKPOINT_SIGNING_KEY")
        monkeypatch.setenv("ASGP_CHECKPOINT_PUBLIC_KEY", public)
        assert ops_cli.main(["verify-audit", "--checkpoint-dir", directory]) == 0
        _rewrite_chain(store, sessions[1])
        assert ops_cli.main(["verify-audit"]) == 0  # chain alone looks fine
        assert ops_cli.main(["verify-audit", "--checkpoint-dir", directory]) == 1
        monkeypatch.setenv("ASGP_CHECKPOINT_SIGNING_KEY", OTHER_SEED)
        assert ops_cli.main(["verify-audit"]) == 2  # public key does not match the signing key
    finally:
        get_settings.cache_clear()
