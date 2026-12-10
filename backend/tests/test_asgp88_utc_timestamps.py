"""ASGP-88: timestamps always read back and serialise as UTC-aware, even on SQLite.

SQLite does not persist ``tzinfo``, so before this fix a UTC value stored in a
``DateTime(timezone=True)`` column came back naive, the API serialised it without an offset,
and ``new Date(...)`` in the dashboard read it as local time -- shifting every timestamp by the
host's UTC offset. ``UTCDateTime`` re-attaches UTC on load so the served value always carries an
offset.
"""

from datetime import UTC, datetime
from pathlib import Path

from app.db.models import AuditRecord, UTCDateTime
from app.db.session import Database
from app.main import create_app
from fastapi.testclient import TestClient
from sqlalchemy import DateTime, select


def test_the_type_is_utc_aware_and_backed_by_a_tz_datetime() -> None:
    assert isinstance(UTCDateTime().impl, DateTime)
    assert UTCDateTime().impl.timezone is True


def test_sqlite_reads_back_a_timezone_aware_utc_datetime(tmp_path: Path) -> None:
    """A direct ORM round-trip on file-backed SQLite: the loaded value is UTC-aware, not naive."""
    database = Database(f"sqlite+pysqlite:///{(tmp_path / 'tz.db').as_posix()}")
    database.create_schema()
    stamp = datetime(2026, 12, 10, 14, 4, 0, tzinfo=UTC)
    with database.session() as db:
        db.add(
            AuditRecord(
                id="e1",
                action_id="a1",
                session_id="s1",
                sequence=1,
                tool_name="read_text_file",
                safe_parameters={},
                outcome="ALLOW",
                reason_codes=["TOOL_ALLOWED"],
                risk_before=0,
                risk_after=0,
                finding_codes=[],
                stage_timings_ms={},
                previous_hash="0" * 64,
                entry_hash="1" * 64,
                created_at=stamp,
            )
        )
        db.commit()
    with database.session() as db:
        loaded = db.scalar(select(AuditRecord).where(AuditRecord.id == "e1"))
        assert loaded is not None
        assert loaded.created_at.tzinfo is not None  # would be naive without UTCDateTime
        assert loaded.created_at == stamp


def test_the_api_serialises_audit_timestamps_with_an_offset(tmp_path: Path) -> None:
    """End to end: the JSON the dashboard reads must carry a timezone, so the browser cannot
    misread a wall-clock string as local time."""
    url = f"sqlite+pysqlite:///{(tmp_path / 'api.db').as_posix()}"
    with TestClient(create_app(database_url=url, initialize_schema=True)) as client:
        client.post("/api/v1/tools/register", json={"name": "read_message"}).raise_for_status()
        session = client.post(
            "/api/v1/sessions",
            json={"intent": "Read a message", "allowed_tools": ["read_message"]},
        )
        session.raise_for_status()
        session_id = session.json()["session_id"]
        client.post(
            "/api/v1/actions/verify",
            json={
                "session_id": session_id,
                "tool_name": "read_message",
                "parameters": {"message_id": "m1"},
            },
        ).raise_for_status()

        events = client.get(f"/api/v1/audit/{session_id}").json()

    assert events, "expected at least one audit event"
    for event in events:
        value = event["created_at"]
        assert _has_offset(value), value
        parsed = datetime.fromisoformat(value)
        assert parsed.tzinfo is not None
        # A correct UTC value is close to now; a host-offset shift would be hours away.
        assert abs((datetime.now(UTC) - parsed).total_seconds()) < 300


def _has_offset(value: str) -> bool:
    return value.endswith("Z") or "+" in value[11:] or "-" in value[11:]
