"""ASGP-72: the load test's report and the indexes it showed missing."""

from pathlib import Path

import pytest
import sqlalchemy as sa
from alembic import command
from alembic.config import Config
from app.core.config import get_settings
from app.db.models import Base

from demo.load_test.__main__ import exit_code, read_stats, report

BACKEND = Path(__file__).resolve().parents[1]
HEADER = (
    "Type,Name,Request Count,Failure Count,Median Response Time,Average Response Time,"
    "Min Response Time,Max Response Time,Average Content Size,Requests/s,Failures/s,"
    "50%,66%,75%,80%,90%,95%,98%,99%,99.9%,99.99%,100%"
)


def _write_stats(prefix: Path) -> None:
    prefix.with_name(prefix.name + "_stats.csv").write_text(
        "\n".join(
            [
                HEADER,
                "POST,verify,300,3,80,82,60,140.4,500,10.0,0.1,80,81,82,83,84,85,90,94,140,140,140",
                "POST,content ingress,100,0,51,51,40,60,200,3.3,0,51,51,52,52,53,53,54,54,60,60,60",
                ",Aggregated,400,3,70,75,40,140.4,400,13.3,0.1,70,75,80,80,84,85,90,94,140,140,140",
            ]
        )
        + "\n"
    )
    prefix.with_name(prefix.name + "_failures.csv").write_text(
        "Method,Name,Error,Occurrences\nPOST,verify,expected ALLOW got BLOCK,3\n"
    )


def _result(levels: list[dict], broken: list | None = None) -> dict:
    return {
        "measured_at": "2026-12-05T00:00:00+00:00",
        "machine": {
            "system": "Linux 6 (x86_64)",
            "processor": "cpu",
            "logical_cpus": 4,
            "memory_gb": 8.0,
            "python": "3.13.0",
        },
        "duration_s": 60,
        "levels": levels,
        "audit": {
            "sessions": 2,
            "valid": 2 - len(broken or []),
            "events": 9,
            "broken": broken or [],
        },
        "postgres": "not available (FileNotFoundError)",
    }


def test_read_stats_takes_every_number_from_the_locust_files(tmp_path: Path) -> None:
    _write_stats(tmp_path / "users_10")
    level = read_stats(tmp_path / "users_10", 10, 60)

    assert level["requests"] == 400  # the Aggregated row is not counted twice
    assert level["failures"] == 3
    assert level["error_rate"] == 0.0075
    assert level["throughput_rps"] == 13.3
    assert level["endpoints"]["verify"] == {
        "requests": 300,
        "failures": 3,
        "rps": 10.0,
        "p50_ms": 80.0,
        "p95_ms": 85.0,
        "p99_ms": 94.0,
        "max_ms": 140.4,
    }
    assert level["failure_kinds"] == [
        {"endpoint": "verify", "error": "expected ALLOW got BLOCK", "count": 3}
    ]


def test_a_level_locust_did_not_run_has_no_numbers_and_fails_the_run(tmp_path: Path) -> None:
    level = read_stats(tmp_path / "users_50", 50, 60)
    assert level["requests"] == 0 and level["error_rate"] is None

    assert exit_code(_result([{**level, "host_cpu_busy": None}])) == 1
    assert "| 50 | 0.0 | - | - | - | - |" in report(_result([{**level, "host_cpu_busy": None}]))


def test_report_shows_errors_failures_and_broken_chains(tmp_path: Path) -> None:
    _write_stats(tmp_path / "users_10")
    level = {**read_stats(tmp_path / "users_10", 10, 60), "host_cpu_busy": 0.31}
    broken = [{"session_id": "s1", "errors": ["hash mismatch at 3"]}]

    text = report(_result([level], broken))

    assert "| 10 | 13.3 | 0.75% | 80 / 85 / 94 | 51 / 53 / 54 | 31% |" in text
    assert "- 10 sessions, verify: expected ALLOW got BLOCK (3x)" in text
    assert "1 of 2 sessions verified (9 audit events). Broken chains: 1." in text
    assert "Table statistics not available (FileNotFoundError)." in text
    assert exit_code(_result([level], broken)) == 1
    assert exit_code(_result([level])) == 0


def test_report_can_show_baseline_and_multi_worker_runs_together(tmp_path: Path) -> None:
    _write_stats(tmp_path / "users_10")
    level = {**read_stats(tmp_path / "users_10", 10, 60), "host_cpu_busy": 0.31}
    base = {**_result([level]), "workers": 1}
    multi = {**_result([{**level, "throughput_rps": 92.5}]), "workers": 4}
    text = report(multi, baseline=base)
    assert "## 1 uvicorn worker (`ASGP_WORKERS=1`)" in text
    assert "## 4 uvicorn workers (`ASGP_WORKERS=4`)" in text
    assert "| 10 | 92.5 |" in text


def _plan(engine: sa.Engine, sql: str) -> str:
    with engine.connect() as db:
        return " ".join(str(row[-1]) for row in db.execute(sa.text("EXPLAIN QUERY PLAN " + sql)))


def test_recent_activity_and_count_blocks_use_an_index() -> None:
    """Every verify runs both; before ASGP-72 PostgreSQL read all of ``decisions`` for them."""
    # A plain SQLite engine, not build_container: under ASGP_TEST_DATABASE_URL the conftest
    # sends every Database to PostgreSQL, and EXPLAIN QUERY PLAN is SQLite syntax.
    engine = sa.create_engine("sqlite+pysqlite:///:memory:")
    Base.metadata.create_all(engine)

    recent = _plan(
        engine,
        "SELECT tool_name FROM actions WHERE session_id = 's' ORDER BY created_at DESC LIMIT 20",
    )
    assert "ix_actions_session_created" in recent
    assert "TEMP B-TREE" not in recent  # read in index order, no sort of the whole session

    blocks = _plan(engine, "SELECT reason_codes FROM decisions WHERE outcome = 'BLOCK'")
    assert "ix_decisions_outcome" in blocks


@pytest.fixture
def migrated(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    url = f"sqlite+pysqlite:///{tmp_path / 'migrate.db'}"
    monkeypatch.setenv("ASGP_DATABASE_URL", url)
    get_settings.cache_clear()
    config = Config()
    config.set_main_option("script_location", str(BACKEND / "migrations"))
    engine = sa.create_engine(url)
    yield config, engine
    engine.dispose()
    get_settings.cache_clear()


def _indexes(engine: sa.Engine, table: str) -> set[str]:
    return {index["name"] for index in sa.inspect(engine).get_indexes(table)}


def test_migration_0011_adds_and_drops_the_indexes(migrated) -> None:
    config, engine = migrated
    command.upgrade(config, "head")
    assert "ix_actions_session_created" in _indexes(engine, "actions")
    assert "ix_decisions_outcome" in _indexes(engine, "decisions")

    command.downgrade(config, "0010_session_agent")
    assert "ix_actions_session_created" not in _indexes(engine, "actions")
    assert "ix_decisions_outcome" not in _indexes(engine, "decisions")
