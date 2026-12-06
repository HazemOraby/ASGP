"""ASGP-78: with ASGP_JUDGE=auto the judge follows Ollama coming and going."""

import json
import logging
from pathlib import Path

import httpx
import pytest
from app.api.metrics import judge_metric_lines
from app.core.config import Settings
from app.main import create_app
from app.services.judge import AutoOllamaJudge, OllamaJudge, judge_available
from fastapi.testclient import TestClient

ADMIN = "admin-key-0123456789abcdef"
USER = "user-key-0123456789abcdef"
AGENT = "agent-key-0123456789abcdef"
KEYS = f"admin:ops:{ADMIN},user:alice:{USER},agent:demo-agent:{AGENT}"


class FakeOllama:
    """A switchable Ollama: down, up without the model, or up with it."""

    def __init__(self, mode: str = "down", verdict: str = "allow") -> None:
        self.mode = mode
        self.verdict = verdict
        self.probes = 0
        self.chats = 0

    def __call__(self, request: httpx.Request) -> httpx.Response:
        if self.mode == "down":
            raise httpx.ConnectError("connection refused")
        if request.url.path == "/api/tags":
            self.probes += 1
            models = [{"name": "qwen2.5:3b"}] if self.mode == "up" else []
            return httpx.Response(200, json={"models": models})
        self.chats += 1
        if self.mode != "up":
            return httpx.Response(404, json={"error": "model not found"})
        content = json.dumps({"verdict": self.verdict, "reason": "Serves the intent."})
        return httpx.Response(200, json={"message": {"content": content}})


class Clock:
    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now


def _judge(ollama: FakeOllama, clock: Clock, recheck: float = 60.0) -> AutoOllamaJudge:
    return AutoOllamaJudge(
        "http://ollama:11434",
        "qwen2.5:3b",
        timeout_seconds=5.0,
        recheck_seconds=recheck,
        transport=httpx.MockTransport(ollama),
        clock=clock,
    )


def test_judge_comes_on_when_ollama_starts_after_the_backend(
    caplog: pytest.LogCaptureFixture,
) -> None:
    ollama, clock = FakeOllama("down"), Clock()
    judge = _judge(ollama, clock)
    assert judge.state == "off" and not judge_available(judge)

    ollama.mode = "up"
    clock.now += 30  # inside the interval: the last state is used, Ollama is not asked
    assert not judge_available(judge)
    assert ollama.probes == 0

    clock.now += 30
    with caplog.at_level(logging.INFO, logger="app.services.judge"):
        assert judge_available(judge)
    assert judge.state == "on" and judge.state_changes == 1 and ollama.probes == 1
    assert any("Ollama judge enabled" in record.message for record in caplog.records)


def test_judge_goes_off_when_ollama_stops_and_logs_the_switch(
    caplog: pytest.LogCaptureFixture,
) -> None:
    ollama, clock = FakeOllama("up"), Clock()
    judge = _judge(ollama, clock)
    assert judge.state == "on"

    ollama.mode = "down"
    clock.now += 60
    with caplog.at_level(logging.INFO, logger="app.services.judge"):
        assert not judge_available(judge)
    assert judge.state == "off" and judge.state_changes == 1
    assert any("not reachable" in r.message and "(was on)" in r.message for r in caplog.records)

    # No change, no new log line and no new count.
    caplog.clear()
    clock.now += 60
    with caplog.at_level(logging.INFO, logger="app.services.judge"):
        assert not judge_available(judge)
    assert judge.state_changes == 1 and not caplog.records


def test_model_missing_keeps_the_judge_on_so_calls_fail_closed() -> None:
    ollama, clock = FakeOllama("model_missing"), Clock()
    judge = _judge(ollama, clock)
    assert judge.state == "model_missing" and judge_available(judge)


def test_a_failing_availability_check_never_consults_the_judge() -> None:
    class Broken:
        name = "broken"

        def available(self) -> bool:
            raise RuntimeError("boom")

        def judge(self, request: object) -> object:  # pragma: no cover - must not be called
            raise AssertionError("judge consulted")

    assert not judge_available(Broken())  # type: ignore[arg-type]
    assert not judge_available(None)
    assert judge_available(OllamaJudge("http://ollama:11434", "qwen2.5:3b"))


def test_recheck_interval_setting(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("ASGP_JUDGE_RECHECK_SECONDS", raising=False)
    assert Settings.from_environment().judge_recheck_seconds == 60
    monkeypatch.setenv("ASGP_JUDGE_RECHECK_SECONDS", "15")
    assert Settings.from_environment().judge_recheck_seconds == 15


def test_metric_lines_name_the_current_state() -> None:
    assert 'asgp_judge_state{state="none"} 1' in judge_metric_lines(None)
    ollama, clock = FakeOllama("down"), Clock()
    judge = _judge(ollama, clock)
    lines = judge_metric_lines(judge)
    assert 'asgp_judge_state{state="off"} 1' in lines
    assert 'asgp_judge_state{state="on"} 0' in lines
    assert "asgp_judge_state_changes_total 0" in lines


def test_gray_zone_call_follows_the_judge_state_end_to_end(tmp_path: Path) -> None:
    ollama, clock = FakeOllama("down"), Clock()
    judge = _judge(ollama, clock)
    app = create_app(
        database_url=f"sqlite+pysqlite:///{(tmp_path / 'asgp78.db').as_posix()}",
        initialize_schema=True,
        auth_mode="required",
        api_keys=KEYS,
        judge=judge,
    )
    with TestClient(app) as client:
        client.post(
            "/api/v1/tools/register",
            headers={"X-ASGP-Key": ADMIN},
            json={
                "name": "create_archive",
                "description": "Create a local archive",
                "sensitivity": "medium",
                "category": "write",
            },
        ).raise_for_status()
        session = client.post(
            "/api/v1/sessions",
            headers={"X-ASGP-Key": USER},
            json={
                "intent": "Create a review archive",
                "allowed_tools": ["create_archive"],
                "allowed_paths": [str(tmp_path)],
            },
        )
        session.raise_for_status()
        session_id = session.json()["session_id"]

        def verify() -> dict[str, object]:
            response = client.post(
                "/api/v1/actions/verify",
                headers={"X-ASGP-Key": AGENT},
                json={
                    "session_id": session_id,
                    "tool_name": "create_archive",
                    "parameters": {"path": str(tmp_path / "review.zip")},
                },
            )
            response.raise_for_status()
            body: dict[str, object] = response.json()
            return body

        def metrics() -> str:
            response = client.get("/metrics", headers={"X-ASGP-Key": ADMIN})
            response.raise_for_status()
            return response.text

        # Ollama down: the judge is not consulted and the call waits for a human.
        first = verify()
        assert first["outcome"] == "ESCALATE"
        assert not any("JUDGE" in code for code in first["reason_codes"])  # type: ignore[attr-defined]
        assert ollama.chats == 0
        assert 'asgp_judge_state{state="off"} 1' in metrics()

        # Ollama starts: after the interval the judge is consulted again.
        ollama.mode = "up"
        clock.now += 60
        second = verify()
        assert ollama.chats == 1
        assert second["outcome"] == "ALLOW"
        probes = ollama.probes
        text = metrics()
        assert ollama.probes == probes  # reading /metrics never probes Ollama
        assert 'asgp_judge_state{state="on"} 1' in text
        assert "asgp_judge_state_changes_total 1" in text

        # Ollama stops again: back to escalating, never allowing.
        ollama.mode = "down"
        clock.now += 60
        third = verify()
        assert third["outcome"] == "ESCALATE"
        assert ollama.chats == 1
