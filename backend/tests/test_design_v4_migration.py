"""Migration 0008 (design v4): new columns and the fail-closed rule for legacy rows."""

from pathlib import Path

import pytest
import sqlalchemy as sa
from alembic import command
from alembic.config import Config
from app.core.config import get_settings
from app.domain.sessions import SessionCreate
from app.domain.tools import ToolDefinition
from app.services.container import build_container

BACKEND = Path(__file__).resolve().parents[1]
NOW = "2026-01-01 00:00:00"


@pytest.fixture
def migrated(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """An Alembic config and an engine on an empty SQLite file."""
    url = f"sqlite+pysqlite:///{tmp_path / 'migrate.db'}"
    monkeypatch.setenv("ASGP_DATABASE_URL", url)
    get_settings.cache_clear()
    config = Config()  # no ini file: env.py then leaves logging alone
    config.set_main_option("script_location", str(BACKEND / "migrations"))
    engine = sa.create_engine(url)
    yield config, engine
    engine.dispose()
    get_settings.cache_clear()


def _columns(engine: sa.Engine, table: str) -> set[str]:
    return {column["name"] for column in sa.inspect(engine).get_columns(table)}


def _seed_legacy_rows(engine: sa.Engine) -> None:
    with engine.begin() as db:
        for session_id, status, reason in (
            ("legacy-active", "active", None),
            ("legacy-revoked", "revoked", "SESSION_TERMINATED_REPEATED_BLOCKS"),
        ):
            db.execute(
                sa.text(
                    "INSERT INTO sessions (id, status, created_at, risk_score, status_reason,"
                    " requires_intent_token) VALUES (:id, :status, :now, 0, :reason, 0)"
                ),
                {"id": session_id, "status": status, "now": NOW, "reason": reason},
            )
        db.execute(
            sa.text(
                "INSERT INTO policies (id, name, enabled, document)"
                " VALUES ('p1', 'LEGACY_DENY', 1, '{}')"
            )
        )
        db.execute(
            sa.text(
                "INSERT INTO tools (name, description, sensitivity, requires_signature, category)"
                " VALUES ('send_email', '', 'low', 0, 'external')"
            )
        )


def test_migration_0008_adds_columns_and_fails_closed_for_legacy_rows(migrated) -> None:
    config, engine = migrated
    command.upgrade(config, "0007_intents")
    assert "owner" not in _columns(engine, "sessions")
    _seed_legacy_rows(engine)

    command.upgrade(config, "head")

    assert "owner" in _columns(engine, "sessions")
    assert {"owner", "expires_at"} <= _columns(engine, "policies")
    assert "preapprovable" in _columns(engine, "tools")
    indexes = {index["name"] for index in sa.inspect(engine).get_indexes("sessions")}
    assert "ix_sessions_owner" in indexes
    with engine.connect() as db:
        sessions = {
            row.id: (row.status, row.status_reason, row.owner)
            for row in db.execute(sa.text("SELECT id, status, status_reason, owner FROM sessions"))
        }
        policy_owner = db.execute(sa.text("SELECT owner FROM policies")).scalar_one()
        preapprovable = db.execute(sa.text("SELECT preapprovable FROM tools")).scalar_one()
    # No backfill: legacy sessions stay unowned, and the active one is revoked.
    assert sessions["legacy-active"] == ("revoked", "LEGACY_UNOWNED_SESSION", None)
    assert sessions["legacy-revoked"] == ("revoked", "SESSION_TERMINATED_REPEATED_BLOCKS", None)
    assert policy_owner is None  # existing policies stay global
    assert not preapprovable  # no existing tool becomes pre-approvable


def test_migration_0008_downgrade_drops_the_columns(migrated) -> None:
    config, engine = migrated
    command.upgrade(config, "head")
    command.downgrade(config, "0007_intents")
    assert "owner" not in _columns(engine, "sessions")
    assert not {"owner", "expires_at"} & _columns(engine, "policies")
    assert "preapprovable" not in _columns(engine, "tools")


def test_models_match_the_migrated_schema() -> None:
    services = build_container("sqlite+pysqlite:///:memory:", initialize_schema=True)
    tool = services.store.register_tool(ToolDefinition(name="read_file", category="read"))
    assert tool.preapprovable is False
    assert services.store.get_tool("read_file").preapprovable is False
    session = services.store.create_session(
        SessionCreate(intent="Read the report", allowed_tools=["read_file"])
    )
    assert session.owner is None  # nothing sets an owner unless the caller is known
    assert services.store.list_policies() == []
