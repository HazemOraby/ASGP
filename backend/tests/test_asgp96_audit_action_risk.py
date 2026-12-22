"""ASGP-96: each audit event keeps the call's own risk score.

A ``RISK_THRESHOLD_*`` decision is about the call's score (tool sensitivity plus signals), while
``risk_before``/``risk_after`` are the session's. Without the call's score the audit showed
"risk 0 → 0" next to "risk threshold reached". The score is hashed when present, so chains
written before migration 0018 (no score) still verify.
"""

from datetime import datetime
from pathlib import Path

from app.core.audit_export import load_public_key, verify_export
from app.core.canonical import audit_entry_hash
from app.db.models import AuditHeadRecord, AuditRecord
from sqlalchemy import select

from tests_support.harness import AGENT, USER, gateway, h, setup_mail_session


def verify(client, session_id: str, tool: str, parameters: dict) -> dict:
    response = client.post(
        "/api/v1/actions/verify",
        json={"session_id": session_id, "tool_name": tool, "parameters": parameters},
        headers=h(AGENT),
    )
    response.raise_for_status()
    return response.json()


def test_the_audit_keeps_the_calls_own_score_beside_the_session_risk(tmp_path: Path) -> None:
    with gateway(tmp_path) as client:
        sid = setup_mail_session(client)
        read = verify(client, sid, "read_email", {"limit": 1})
        archive = verify(client, sid, "archive_email", {"message_id": "m-1"})
        events = client.get(f"/api/v1/audit/{sid}", headers=h(USER)).json()
        chain = client.post(f"/api/v1/audit/{sid}/verify", headers=h(USER)).json()

    assert [event["action_risk"] for event in events] == [
        read["action_risk"],
        archive["action_risk"],
    ]
    # The medium tool escalates on its own score while the session risk does not move.
    assert archive["outcome"] == "ESCALATE"
    assert archive["reason_codes"] == ["RISK_THRESHOLD_ESCALATE"]
    assert events[1]["action_risk"] >= 40
    assert (events[1]["risk_before"], events[1]["risk_after"]) == (0, 0)
    assert chain["valid"] is True


def test_the_score_is_part_of_the_hash_and_an_edit_is_caught(tmp_path: Path) -> None:
    with gateway(tmp_path) as client:
        sid = setup_mail_session(client)
        verify(client, sid, "archive_email", {"message_id": "m-1"})
        store = client.app.state.services.store
        with store.database.session() as db:
            record = db.scalar(select(AuditRecord).where(AuditRecord.session_id == sid))
            record.action_risk = 5  # make the escalation look unjustified
            db.commit()
        chain = client.post(f"/api/v1/audit/{sid}/verify", headers=h(USER)).json()

    assert chain["valid"] is False
    assert any("Entry hash mismatch" in error for error in chain["errors"])


def test_events_written_before_the_score_existed_still_verify(tmp_path: Path) -> None:
    """An event with no score is hashed exactly as before migration 0018."""
    fields = dict(
        event_id="e",
        action_id="a",
        session_id="s",
        sequence=1,
        tool_name="read_email",
        safe_parameters={},
        outcome="ALLOW",
        reason_codes=["TOOL_ALLOWED"],
        risk_before=0,
        risk_after=0,
        finding_codes=[],
        stage_timings_ms={},
        previous_hash="0" * 64,
        created_at=datetime(2026, 12, 1),
    )
    assert audit_entry_hash(**fields) == audit_entry_hash(**fields, action_risk=None)
    assert audit_entry_hash(**fields) != audit_entry_hash(**fields, action_risk=0)

    with gateway(tmp_path) as client:
        sid = setup_mail_session(client)
        verify(client, sid, "read_email", {"limit": 1})
        store = client.app.state.services.store
        with store.database.session() as db:  # rewrite the event as an old one, without a score
            record = db.scalar(select(AuditRecord).where(AuditRecord.session_id == sid))
            record.action_risk = None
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
                previous_hash=record.previous_hash,
                created_at=record.created_at,
                intent_anchor_hash=record.intent_anchor_hash,
                decided_by=record.decided_by,
                actor=record.actor,
            )
            db.get(AuditHeadRecord, sid).last_hash = record.entry_hash
            db.commit()
        events = client.get(f"/api/v1/audit/{sid}", headers=h(USER)).json()
        chain = client.post(f"/api/v1/audit/{sid}/verify", headers=h(USER)).json()

    assert events[0]["action_risk"] is None
    assert chain["valid"] is True


def test_the_signed_export_carries_the_score_and_verifies_offline(tmp_path: Path) -> None:
    with gateway(tmp_path) as client:
        sid = setup_mail_session(client)
        verify(client, sid, "archive_email", {"message_id": "m-1"})
        export = client.get(f"/api/v1/audit/{sid}/export", headers=h(USER)).json()
        public = load_public_key(client.get("/api/v1/intents/public-key").json()["public_key"])

    assert export["events"][0]["action_risk"] >= 40
    assert verify_export(export, public) == []
