"""ASGP-7: every decision stores its five layer timings and its path (fast or slow)."""

from pathlib import Path

import pytest
import sqlalchemy as sa
from alembic import command
from alembic.config import Config
from app.core.config import get_settings
from app.db.models import DecisionRecord
from app.main import create_app
from app.services.judge import JudgeRequest, JudgeVerdict
from app.services.timing import LAYERS, decision_path, layer_timings
from fastapi.testclient import TestClient
from sqlalchemy import select

BACKEND = Path(__file__).resolve().parents[1]
ADMIN = "admin-key-0123456789abcdef"
USER = "user-key-0123456789abcdef"
AGENT = "agent-key-0123456789abcdef"
KEYS = f"admin:ops:{ADMIN},user:alice:{USER},agent:mail-agent:{AGENT}"


def h(key: str) -> dict[str, str]:
    return {"X-ASGP-Key": key}


class FakeJudge:
    name = "fake"

    def __init__(self, verdict: str | None) -> None:
        self.verdict = verdict
        self.calls = 0

    def judge(self, request: JudgeRequest) -> JudgeVerdict:
        self.calls += 1
        if self.verdict is None:
            raise TimeoutError("model did not answer")
        return JudgeVerdict(verdict=self.verdict, reason="because")


def make_client(tmp_path: Path, **kwargs) -> TestClient:
    url = f"sqlite+pysqlite:///{(tmp_path / 'layers.db').as_posix()}"
    return TestClient(
        create_app(
            database_url=url,
            initialize_schema=True,
            auth_mode="required",
            api_keys=KEYS,
            **kwargs,
        )
    )


def open_session(client: TestClient) -> str:
    for tool in (
        {"name": "read_email", "category": "read"},
        {"name": "archive_report", "sensitivity": "medium", "category": "write"},
        {"name": "delete_email", "category": "delete"},
    ):
        client.post("/api/v1/tools/register", json=tool, headers=h(ADMIN)).raise_for_status()
    return client.post(
        "/api/v1/sessions",
        json={
            "intent": "Archive the approved report",
            "allowed_tools": ["read_email", "archive_report"],
            "forbidden_tools": ["delete_email"],
        },
        headers=h(USER),
    ).json()["session_id"]


def verify(client: TestClient, session_id: str, tool: str, params: dict) -> dict:
    body = {"session_id": session_id, "tool_name": tool, "parameters": params}
    response = client.post("/api/v1/actions/verify", json=body, headers=h(AGENT))
    assert response.status_code == 200, response.text
    return response.json()


def stored(client: TestClient, action_id: str) -> DecisionRecord:
    with client.app.state.services.database.session() as db:
        record = db.scalar(select(DecisionRecord).where(DecisionRecord.action_id == action_id))
        assert record is not None
        db.expunge(record)
        return record


def assert_layers(layers: dict[str, float]) -> None:
    assert tuple(layers) == LAYERS
    assert all(value >= 0 for value in layers.values())
    assert layers["t_audit_db"] > 0  # the decision and audit write is timed now


def test_fast_path_allow_stores_layers_and_path(tmp_path: Path) -> None:
    with make_client(tmp_path) as client:
        decision = verify(client, open_session(client), "read_email", {"limit": 1})
        record = stored(client, decision["action_id"])

    assert decision["outcome"] == "ALLOW"
    assert decision["path"] == "fast"
    assert_layers(decision["layer_timings_ms"])
    assert decision["layer_timings_ms"]["t_tier2"] == 0
    assert decision["layer_timings_ms"]["t_tier1"] > 0
    assert record.path == "fast"
    assert record.layer_timings_ms == decision["layer_timings_ms"]


def test_hard_rule_block_is_fast_and_skips_the_signals(tmp_path: Path) -> None:
    with make_client(tmp_path, judge=FakeJudge("allow")) as client:
        decision = verify(client, open_session(client), "delete_email", {"id": "1"})
        record = stored(client, decision["action_id"])

    assert decision["outcome"] == "BLOCK"
    assert decision["path"] == "fast"
    assert_layers(decision["layer_timings_ms"])
    assert decision["layer_timings_ms"]["t_tier2"] == 0
    # A hard block stops before alignment, injection and behaviour; only its risk step runs.
    assert set(decision["stage_timings_ms"]).isdisjoint(
        {"intent_alignment", "injection_analysis", "behavior_analysis", "llm_judge"}
    )
    assert record.path == "fast"


@pytest.mark.parametrize("verdict", ["allow", None])
def test_a_call_that_reaches_the_judge_is_slow(tmp_path: Path, verdict: str | None) -> None:
    """A judge failure still counts as the slow path: the time was spent waiting on it."""
    judge = FakeJudge(verdict)
    with make_client(tmp_path, judge=judge) as client:
        decision = verify(client, open_session(client), "archive_report", {"report_id": "r-1"})
        record = stored(client, decision["action_id"])

    assert judge.calls == 1
    assert decision["outcome"] == ("ALLOW" if verdict else "ESCALATE")
    assert decision["path"] == "slow"
    assert_layers(decision["layer_timings_ms"])
    assert decision["layer_timings_ms"]["t_tier2"] == decision["stage_timings_ms"]["llm_judge"]
    assert record.path == "slow"
    assert record.layer_timings_ms == decision["layer_timings_ms"]


def test_layers_group_the_stages_and_sum_to_their_parts() -> None:
    stages = {
        "session_validation": 1.0,
        "intent_token": 2.0,
        "tool_registry": 3.0,
        "cryptographic_verification": 4.0,
        "policy_evaluation": 5.0,
        "intent_alignment": 6.0,
        "injection_analysis": 7.0,
        "behavior_analysis": 8.0,
        "risk_evaluation": 9.0,
        "owner_preapproval": 10.0,
        "llm_judge": 11.0,
    }
    layers = layer_timings(stages, audit_db_ms=12.0)
    assert layers == {
        "t_crypto": 6.0,
        "t_policy": 19.0,
        "t_tier1": 30.0,
        "t_tier2": 11.0,
        "t_audit_db": 12.0,
    }
    assert sum(layers.values()) == sum(stages.values()) + 12.0  # every stage in one layer
    assert decision_path(stages) == "slow"
    assert decision_path({"session_validation": 1.0}) == "fast"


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


def test_migration_0017_adds_and_drops_the_columns(migrated) -> None:
    config, engine = migrated
    command.upgrade(config, "head")
    columns = {column["name"] for column in sa.inspect(engine).get_columns("decisions")}
    assert {"layer_timings_ms", "path"} <= columns

    command.downgrade(config, "0016_audit_prunes")
    columns = {column["name"] for column in sa.inspect(engine).get_columns("decisions")}
    assert not {"layer_timings_ms", "path"} & columns
