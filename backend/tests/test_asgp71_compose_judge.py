"""ASGP-71: Compose judge profile auto-pull, auto-judge startup, and fail-closed logging."""

import logging
from pathlib import Path

import httpx
import pytest
from app.core.config import Settings
from app.main import create_app
from app.services.judge import AutoOllamaJudge, OllamaJudge, build_judge, judge_available
from fastapi.testclient import TestClient

REPO_ROOT = Path(__file__).resolve().parents[2]
ADMIN = "admin-key-0123456789abcdef"
USER = "user-key-0123456789abcdef"
AGENT = "agent-key-0123456789abcdef"
KEYS = f"admin:ops:{ADMIN},user:alice:{USER},agent:demo-agent:{AGENT}"


def _headers(key: str) -> dict[str, str]:
    return {"X-ASGP-Key": key}


def test_settings_default_judge_is_none_and_accepts_auto(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("ASGP_JUDGE", raising=False)
    assert Settings.from_environment().judge == "none"

    monkeypatch.setenv("ASGP_JUDGE", "auto")
    assert Settings.from_environment().judge == "auto"


def test_build_judge_auto_starts_off_when_ollama_unreachable(
    caplog: pytest.LogCaptureFixture,
) -> None:
    def unreachable(_request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("Name or service not known")

    with caplog.at_level(logging.INFO, logger="app.services.judge"):
        judge = build_judge(
            "auto",
            base_url="http://ollama:11434",
            model="qwen2.5:3b",
            timeout_seconds=5.0,
            transport=httpx.MockTransport(unreachable),
        )

    # ASGP-78: the auto judge is kept so it can come on later, but it is off and not consulted.
    assert isinstance(judge, AutoOllamaJudge)
    assert judge.state == "off"
    assert not judge_available(judge)
    assert any("not reachable" in record.message for record in caplog.records)


@pytest.mark.parametrize(
    ("requested", "installed"),
    [
        ("qwen2.5:3b", "qwen2.5:3b"),
        ("qwen2.5", "qwen2.5:latest"),
    ],
)
def test_build_judge_auto_enables_ollama_when_model_ready(
    requested: str,
    installed: str,
    caplog: pytest.LogCaptureFixture,
) -> None:
    def tags_ready(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/api/tags"
        return httpx.Response(200, json={"models": [{"name": installed}]})

    with caplog.at_level(logging.INFO, logger="app.services.judge"):
        judge = build_judge(
            "auto",
            base_url="http://ollama:11434",
            model=requested,
            timeout_seconds=5.0,
            transport=httpx.MockTransport(tags_ready),
        )

    assert isinstance(judge, OllamaJudge)
    assert judge.model == requested
    assert any("Ollama judge enabled" in record.message for record in caplog.records)
    assert not any(record.levelno >= logging.WARNING for record in caplog.records)


def test_build_judge_auto_stays_fail_closed_and_warns_when_model_missing(
    caplog: pytest.LogCaptureFixture,
) -> None:
    def tags_empty(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"models": []})

    with caplog.at_level(logging.WARNING, logger="app.services.judge"):
        judge = build_judge(
            "auto",
            base_url="http://ollama:11434",
            model="qwen2.5:3b",
            timeout_seconds=5.0,
            transport=httpx.MockTransport(tags_empty),
        )

    assert isinstance(judge, OllamaJudge)
    assert any(
        "not available" in record.message and "fail-closed" in record.message
        for record in caplog.records
    )


def test_missing_model_in_ollama_fails_closed_to_escalate_and_logs_reason(
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    def model_not_found(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/api/tags":
            return httpx.Response(200, json={"models": []})
        return httpx.Response(404, json={"error": "model 'qwen2.5:3b' not found"})

    judge = build_judge(
        "auto",
        base_url="http://ollama:11434",
        model="qwen2.5:3b",
        timeout_seconds=5.0,
        transport=httpx.MockTransport(model_not_found),
    )
    assert isinstance(judge, OllamaJudge)

    db_url = f"sqlite+pysqlite:///{(tmp_path / 'asgp71.db').as_posix()}"
    app = create_app(
        database_url=db_url,
        initialize_schema=True,
        auth_mode="required",
        api_keys=KEYS,
        judge=judge,
    )
    with TestClient(app) as client:
        client.post(
            "/api/v1/tools/register",
            headers=_headers(ADMIN),
            json={
                "name": "create_archive",
                "description": "Create a local archive",
                "sensitivity": "medium",
                "category": "write",
            },
        ).raise_for_status()
        session = client.post(
            "/api/v1/sessions",
            headers=_headers(USER),
            json={
                "intent": "Create a review archive",
                "allowed_tools": ["create_archive"],
                "allowed_paths": [str(tmp_path)],
            },
        )
        session.raise_for_status()
        session_id = session.json()["session_id"]

        with caplog.at_level(logging.WARNING, logger="app.services.governance"):
            verify = client.post(
                "/api/v1/actions/verify",
                headers=_headers(AGENT),
                json={
                    "session_id": session_id,
                    "tool_name": "create_archive",
                    "parameters": {"path": str(tmp_path / "review.zip")},
                },
            )

    verify.raise_for_status()
    body = verify.json()
    assert body["outcome"] == "ESCALATE"
    assert "JUDGE_UNAVAILABLE" in body["reason_codes"]
    assert any(
        "HTTP 404" in record.message and "failing closed to ESCALATE" in record.message
        for record in caplog.records
    )


def test_compose_judge_profile_wires_auto_pull_without_baking_model() -> None:
    compose_text = (REPO_ROOT / "compose.yaml").read_text(encoding="utf-8")
    backend_dockerfile = (REPO_ROOT / "backend" / "Dockerfile").read_text(encoding="utf-8")

    # Backend activates Ollama automatically only when --profile judge is active.
    assert "ASGP_JUDGE: ${ASGP_JUDGE:-auto}" in compose_text
    assert "ollama-pull:" in compose_text
    assert "condition: service_completed_successfully" in compose_text
    assert "required: false" in compose_text

    # Ollama healthcheck + one-shot pull service kept in the volume.
    assert 'test: ["CMD", "ollama", "list"]' in compose_text
    assert "ollama show" in compose_text
    assert "ollama pull" in compose_text
    assert "asgp_ollama_models:/root/.ollama" in compose_text

    # Model is never baked into the backend image.
    assert "ollama pull" not in backend_dockerfile
