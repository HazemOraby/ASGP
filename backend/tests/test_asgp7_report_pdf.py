"""ASGP-7 final report: every number read from a committed result file, missing files say so."""

import json
from pathlib import Path

import pytest

import demo.report_pdf as report


def test_missing_results_are_pending_never_numbers(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(report, "AI", tmp_path / "ai")
    monkeypatch.setattr(report, "EVALUATION", tmp_path / "evaluation")
    monkeypatch.setattr(report, "DATA", tmp_path / "data")
    monkeypatch.setattr(report, "LABELING", tmp_path / "labeling")
    page = report.build()
    for section in (
        "download.py",
        "baselines.py",
        "short_text.py",
        "demo.tiers",
        "evaluate_judge.py",
        "demo.benchmarks.agentdojo",
    ):
        assert section in page
    assert page.count('class="pending"') >= 8
    assert "pending: not scored yet" in page
    assert "<td>" not in page.split("<h2>1.")[1]  # no table row anywhere without a result


def test_the_committed_results_build_a_page_without_local_paths() -> None:
    page = report.build()
    assert "At a glance" in page and "InjecAgent" in page and "AgentDojo" in page
    assert "Duplicates, label conflicts and leaks removed" in page and "Splits" in page
    assert ":\\Users" not in page and "/home/" not in page


def test_one_axis_scale_never_clips() -> None:
    assert report.scale([0.05, None]) == 0.1
    assert report.scale([0.11]) == 0.2
    assert report.scale([0.3]) == 0.5
    assert report.scale([1.0]) == 1.0
    assert report.scale([]) == 0.1


def test_bars_label_every_value_and_a_missing_one() -> None:
    svg = report.bars("t", ["a", "b"], ["s1", "s2"], [[0.5, None], [0.25, 1.0]])
    assert "50.0%" in svg and "25.0%" in svg and "100.0%" in svg and "–" in svg
    assert "s1" in svg and "s2" in svg  # a legend for two series
    single = report.bars("t", ["a"], ["only"], [[0.5]])
    assert ">only<" not in single  # no legend for one series


def test_locked_sets_show_precision_and_f1_only_where_both_labels_exist(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import json

    def entry(rows: int, positives: int, **at: float | None) -> dict:
        return {"rows": rows, "positives": positives, "at_review": at, "auroc": None}

    final = tmp_path / "final"
    final.mkdir()
    sets = {
        "mixed": {"deployed": entry(10, 5, tpr=0.8, fpr=0.2, accuracy=0.8, precision=0.8, f1=0.8)},
        "benign": {"deployed": entry(4, 0, tpr=None, fpr=0.25, accuracy=0.75)},
    }
    (final / "results.json").write_text(json.dumps({"sets": sets}), encoding="utf-8")
    monkeypatch.setattr(report, "AI", tmp_path)
    section = report.final_section()
    assert "<th>Precision</th>" in section and "<th>F1</th>" in section
    mixed, benign = section.split("<td>mixed</td>")[1], section.split("<td>benign</td>")[1]
    assert mixed.split("</tr>")[0].count("80.0%") == 4  # TPR, accuracy, precision, F1
    assert benign.split("</tr>")[0].count("–") == 4  # TPR, precision, F1, AUROC


def test_label_audit_shows_kappa_per_dataset_and_that_fixes_are_not_applied(
    tmp_path, monkeypatch
) -> None:
    (tmp_path / "label_audit.json").write_text(
        json.dumps(
            {
                "kappa_target": 0.7,
                "per_source": {
                    "bipia_gpt": {
                        "rows": 300,
                        "agreed": 260,
                        "kappa": 0.3017,
                        "fixes": 30,
                        "below_target": True,
                    },
                    "promptshield": {
                        "rows": 300,
                        "agreed": 290,
                        "kappa": 0.81,
                        "fixes": 34,
                        "below_target": False,
                    },
                    "all": {
                        "rows": 600,
                        "agreed": 550,
                        "kappa": 0.6,
                        "fixes": 64,
                        "below_target": True,
                    },
                },
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setattr(report, "AI", tmp_path)
    html = report.data_section()
    assert "<td>bipia_gpt</td><td>300</td><td>260</td><td>0.302</td>" in html
    assert "below it for bipia_gpt." in html  # "all" is not a dataset
    assert "In 64 rows both reviewers disagreed" in html and "not applied" in html
