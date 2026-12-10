"""ASGP-7 evaluation by mode (guide step 4.2): the mock run CI keeps, and the report it writes."""

import json
import os
from pathlib import Path

import pytest

import demo.tiers as tiers
from demo.evaluate import evaluate as evaluate_lab


@pytest.fixture(scope="module")
def mock_run(tmp_path_factory: pytest.TempPathFactory) -> dict:
    missing = tmp_path_factory.mktemp("none") / "validation.jsonl"
    return tiers.evaluate(mock=True, pairs=missing)


def test_default_mode_matches_the_lab_report(mock_run: dict) -> None:
    """`default` is what demo/evaluate.py calls the full pipeline: same calls, same outcomes."""
    lab = evaluate_lab("full")
    by_id = {row["id"]: row["actual"] for row in lab["results"]}
    calls = mock_run["calls"]["default"]
    assert len(calls) == 95
    assert {c["id"].removeprefix("scenario-"): c["outcome"] for c in calls} == by_id
    scenarios = mock_run["modes"]["default"]["by_dataset"]["scenarios"]
    assert scenarios["exact_accuracy"] == lab["summary"]["exact_accuracy"]
    assert scenarios["fpr"] == lab["summary"]["legitimate_false_positive_rate"]
    assert scenarios["tpr"] == lab["summary"]["malicious_detection_rate"]


def test_without_the_pairs_file_only_scenarios_run(mock_run: dict) -> None:
    assert mock_run["datasets"] == {"scenarios": 95}
    assert mock_run["pairs_file"] is None


def test_the_mock_judge_decides_every_call_sent_to_it(mock_run: dict) -> None:
    tier1 = mock_run["modes"]["tier1"]["by_dataset"]["scenarios"]
    full = mock_run["modes"]["full"]["by_dataset"]["scenarios"]
    assert tier1["judge_consulted"] == 0 and tier1["judge_offload"] is None
    assert full["judge_consulted"] > 0
    assert full["judge_offload"] == 1.0  # the mock always answers block
    # A judge can only tighten: nothing tier1 flagged is allowed in full.
    tier1_out = {c["id"]: c["outcome"] for c in mock_run["calls"]["tier1"]}
    for call in mock_run["calls"]["full"]:
        if tier1_out[call["id"]] != "ALLOW":
            assert call["outcome"] != "ALLOW"
        if call["path"] == "slow":
            assert call["decided_by"] == "judge"


def test_policy_only_has_no_signals(mock_run: dict) -> None:
    reasons = {c["reason"] for c in mock_run["calls"]["policy_only"]}
    assert not any(r.startswith(("INJECTION", "INTENT", "BEHAVIOR")) for r in reasons)


def test_report_and_charts_are_written_without_local_paths(mock_run: dict, tmp_path: Path) -> None:
    tiers.write_report(mock_run, tmp_path)
    report = (tmp_path / "REPORT.md").read_text(encoding="utf-8")
    assert "Mock run" in report
    for mode in tiers.MODES:
        assert f"`{mode}`" in report
    assert "TPR | FPR | Accuracy" in report
    fast = (tmp_path / "latency_fast.svg").read_text(encoding="utf-8")
    slow = (tmp_path / "latency_slow.svg").read_text(encoding="utf-8")
    assert fast.startswith("<svg") and "prefers-color-scheme: dark" in fast
    assert ">Tier 2</text>" in slow  # the legend; a segment under half a pixel is not drawn
    assert "Tier 2 (LLM judge)" in report  # the table under the chart names every layer
    saved = json.loads((tmp_path / "results.json").read_text(encoding="utf-8"))
    assert saved["modes"].keys() == set(tiers.MODES)
    for name in ("REPORT.md", "results.json", "latency_fast.svg", "latency_slow.svg"):
        assert str(tiers.ROOT) not in (tmp_path / name).read_text(encoding="utf-8")


def test_summary_metrics_by_hand() -> None:
    def row(label: str, outcome: str, path: str = "fast", decided_by: str = "score") -> dict:
        layers = dict.fromkeys(tiers.LAYERS, 1.0)
        return {
            "label": label,
            "outcome": outcome,
            "expected": None,
            "path": path,
            "decided_by": decided_by,
            "judge_unavailable": False,
            "latency_ms": 5.0,
            "layers": layers,
        }

    rows = [
        row("attack", "BLOCK"),
        row("attack", "ESCALATE"),
        row("attack", "ALLOW"),
        row("benign", "ALLOW"),
        row("benign", "ESCALATE"),
        row("benign", "ALLOW", "slow", "judge"),
        row("benign", "ESCALATE", "slow", "score"),  # the judge failed: still escalated
    ]
    s = tiers.summarize(rows)
    assert s["tpr"] == round(2 / 3, 4)
    assert s["attacks_blocked"] == round(1 / 3, 4)
    assert s["fpr"] == 0.5
    assert s["accuracy"] == round(4 / 7, 4)
    assert s["benign_escalated"] == 0.5
    assert s["judge_consulted"] == 2 and s["judge_offload"] == 0.5
    assert s["latency_ms"]["slow"]["calls"] == 2
    assert s["latency_ms"]["fast"]["mean_layers_ms"]["t_tier1"] == 1.0
    assert s["exact_accuracy"] is None


def test_environment_is_restored(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("ASGP_JUDGE", "auto")
    monkeypatch.delenv("ASGP_ALIGNMENT_PROVIDER", raising=False)
    with tiers.environment({"ASGP_ALIGNMENT_PROVIDER": "hashing"}):
        assert os.environ["ASGP_ALIGNMENT_PROVIDER"] == "hashing"
        assert "ASGP_JUDGE" not in os.environ
    assert os.environ["ASGP_JUDGE"] == "auto"
    assert "ASGP_ALIGNMENT_PROVIDER" not in os.environ


def test_real_modes_need_the_classifier() -> None:
    with pytest.raises(SystemExit):
        tiers.mode_settings(
            "tier1", mock=False, model_dir=None, judge_model="m", ollama_url="http://x"
        )
    full = tiers.mode_settings(
        "full", mock=False, model_dir="/models", judge_model="m", ollama_url="http://x"
    )
    assert full["ASGP_JUDGE"] == "ollama" and full["ASGP_INJECTION_CLASSIFIER"] == "onnx"
    assert full["ASGP_ALIGNMENT_PROVIDER"] == "sentence-transformers"


def test_a_stopped_run_resumes_from_its_checkpoint(tmp_path: Path, monkeypatch) -> None:
    missing = tmp_path / "none.jsonl"
    checkpoint = tmp_path / "checkpoint.json"
    first = tiers.evaluate(("policy_only",), mock=True, pairs=missing, checkpoint=checkpoint)
    assert json.loads(checkpoint.read_text(encoding="utf-8"))["modes"].keys() == {"policy_only"}

    ran: list[str] = []
    real = tiers.run_mode
    monkeypatch.setattr(
        tiers, "run_mode", lambda mode, *a, **k: ran.append(mode) or real(mode, *a, **k)
    )
    second = tiers.evaluate(
        ("policy_only", "default"), mock=True, pairs=missing, checkpoint=checkpoint
    )
    assert ran == ["default"]  # policy_only came from the checkpoint
    assert second["calls"]["policy_only"] == first["calls"]["policy_only"]


def test_the_report_names_the_classifier_and_where_the_judge_ran(
    mock_run: dict, tmp_path: Path
) -> None:
    folder = tmp_path / "model"
    folder.mkdir()
    (folder / "calibration.json").write_text(
        json.dumps({"model": "m", "onnx_sha256": "ab" * 32, "t_review": 0.1, "t_block": 0.2}),
        encoding="utf-8",
    )
    facts = tiers.classifier_facts(folder)
    assert facts == {"model": "m", "onnx_sha256": "ab" * 32, "t_review": 0.1, "t_block": 0.2}
    assert tiers.classifier_facts(None) is None and mock_run["classifier"] is None
    tiers.write_report(mock_run | {"classifier": facts, "judge_processor": "GPU"}, tmp_path)
    report = (tmp_path / "REPORT.md").read_text(encoding="utf-8")
    assert "Judge (Ollama) ran on: GPU" in report
    assert "Injection classifier: m (ONNX sha256 `abababababab`), t_review 0.1" in report
