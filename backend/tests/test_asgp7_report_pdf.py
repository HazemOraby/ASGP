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
        "build_v5.py",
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
        block = {"tpr": at.get("tpr"), "fpr": at.get("fpr")}
        return {
            "rows": rows,
            "positives": positives,
            "at_review": at,
            "at_block": block,
            "auroc": None,
        }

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
    # TPR, accuracy, precision, F1, and the TPR at block
    assert mixed.split("</tr>")[0].count("80.0%") == 5
    # TPR, precision, F1, AUROC, and the TPR at block
    assert benign.split("</tr>")[0].count("–") == 5
    assert "<td>– / 25.0%</td>" in benign.split("</tr>")[0]
    assert "PromptShield's own test split is not in-distribution" in section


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


def test_judge_is_scored_against_the_people_next_to_always_block(tmp_path, monkeypatch) -> None:
    facts = {
        "quantization": "Q4_K_M",
        "processor": "100% GPU",
        "calls": 446,
        "verdicts": {"allow": 12, "block": 434},
        "invalid_or_failed": 0,
        "latency_ms": {"median": 650, "p95": 870},
        "slower_than_backend_timeout": 0,
        "escalation_removed_rate": 1.0,
    }
    summary = {
        "gray_zone_calls": 446,
        "labels": "ai/labeling/gray_zone_labels.csv",
        "models": {
            "qwen2.5:3b": {
                **facts,
                "labelled_calls": 433,
                "accuracy": 0.9977,
                "allow_when_human_says_block": 0.0,
                "human_block_calls": 424,
            }
        },
    }
    (tmp_path / "judge").mkdir()
    (tmp_path / "judge" / "summary.json").write_text(json.dumps(summary), encoding="utf-8")
    monkeypatch.setattr(report, "AI", tmp_path)
    html = report.judge_section()
    assert "<td>qwen2.5:3b</td><td>433</td><td>99.8%</td><td>0.0%</td>" in html
    assert "<td>always block (baseline)</td><td>433</td><td>97.9%</td>" in html
    assert "424 block, 9 allow" in html and "is not claimed" not in html


def test_judge_without_labels_claims_no_accuracy(tmp_path, monkeypatch) -> None:
    summary = {
        "gray_zone_calls": 1,
        "models": {
            "m": {
                "quantization": "q",
                "processor": "p",
                "calls": 1,
                "verdicts": {"block": 1},
                "invalid_or_failed": 0,
                "latency_ms": {"median": 1, "p95": 1},
                "slower_than_backend_timeout": 0,
                "escalation_removed_rate": 1.0,
            }
        },
    }
    (tmp_path / "judge").mkdir()
    (tmp_path / "judge" / "summary.json").write_text(json.dumps(summary), encoding="utf-8")
    monkeypatch.setattr(report, "AI", tmp_path)
    html = report.judge_section()
    assert "is not claimed" in html and "Against the people's labels" not in html


def test_every_trained_classifier_is_shown_with_the_rejected_one_marked() -> None:
    page = report.build()
    for label in ("v1", "v2", "v3 (not shipped)", "v4"):
        assert f"ASGP model {label} (seed" in page
    assert "First check: v1 against v2" in page and "Latest check" in page
    assert "Short replies flagged at t_review / t_block" in page


def test_all_locked_sets_together_add_up_the_counts_by_hand() -> None:
    def counts(tp, fn, fp, tn):
        acc = (tp + tn) / (tp + fn + fp + tn)
        return {"tp": tp, "fn": fn, "fp": fp, "tn": tn, "accuracy": acc}

    sets = {
        "mixed": {"deployed": {"at_review": counts(8, 2, 10, 80)}},  # 100 rows, acc 0.88
        "attacks": {"deployed": {"at_review": counts(5, 5, 0, 0)}},  # 10 rows, acc 0.5
        "benign": {"deployed": {"at_review": counts(0, 0, 1, 9)}},  # 10 rows, acc 0.9
        "other": {"regex": {"at_review": counts(1, 0, 0, 0)}},  # another detector: left out
    }
    p = report.pooled(sets, "deployed", "at_review")
    assert (p["sets"], p["rows"], p["attacks"]) == (3, 120, 20)
    assert p["accuracy"] == pytest.approx((13 + 89) / 120)
    assert p["tpr"] == pytest.approx(13 / 20) and p["fpr"] == pytest.approx(11 / 100)
    assert p["balanced"] == pytest.approx((13 / 20 + 89 / 100) / 2)
    assert p["precision"] == pytest.approx(13 / 24)
    assert p["per_set_mean"] == pytest.approx((0.88 + 0.5 + 0.9) / 3)
    assert report.pooled(sets, "deployed", "at_block") is None


def test_the_committed_final_run_shows_all_sets_together() -> None:
    page = report.build()
    assert "All locked sets together" in page and "Mean of the sets&#x27; accuracies" in page
    assert "all sets together (deployed detector)" in page  # at a glance


def test_the_decision_log_is_shown_as_written(tmp_path, monkeypatch) -> None:
    monkeypatch.setattr(report, "DECISIONS", tmp_path / "DECISIONS.md")
    assert 'class="pending"' in report.decisions_section()  # no log yet
    (tmp_path / "DECISIONS.md").write_text(
        "# Title\n\nIntro with `code` and a [link](https://example.org).\n\n"
        "## 1. Data\n\n"
        "- **Keep pairs.** *Who:* the team.\n"
        "  - nested <b>detail</b>\n"
        "- second\n"
        "  continued\n\n"
        "A paragraph after the list.\n\n"
        "### Sub\n\nAfter * a lone star.\n",
        encoding="utf-8",
    )
    page = report.decisions_section()
    assert "Title" not in page  # the section has its own heading
    assert "<p>Intro with <code>code</code> and a link.</p>" in page
    assert "<h3>1. Data</h3>" in page and "<h4>Sub</h4>" in page
    assert "<ul><li><strong>Keep pairs.</strong> <em>Who:</em> the team." in page
    assert (
        "<ul><li>nested &lt;b&gt;detail&lt;/b&gt;</li></ul></li><li>second continued</li></ul>"
        in page
    )
    assert "</ul><p>A paragraph after the list.</p>" in page
    assert "<p>After * a lone star.</p>" in page


def test_the_committed_decision_log_renders_completely() -> None:
    page = report.decisions_section()
    assert page.count("<ul>") == page.count("</ul>") and page.count("<li>") == page.count("</li>")
    for heading in ("Plan and working rules", "Where v2 and v4 stand", "Open decisions"):
        assert heading in page


def test_the_benchmarks_are_shown_with_both_classifiers(tmp_path, monkeypatch) -> None:
    """v2's runs from evaluation/history next to the shipped model's, from the files only."""
    monkeypatch.setattr(report, "EVALUATION", tmp_path)
    assert 'class="pending"' in report.model_change_section()  # nothing to compare yet

    def write(root: Path, fpr: float, user_call: float, model: str) -> None:
        tiers = {
            "classifier": {"model": model, "onnx_sha256": "ab" * 32},
            "modes": {"tier1": {"by_dataset": {"agentdojo": {"tpr": 0.6, "fpr": fpr}}}},
        }
        summary = {"asr_after_rejects": 0.005, "asr_after_approves": 0.01}
        summary |= {"user_call_fpr": user_call, "control_fpr": 0.3}
        dojo = {"policies": {"reject": {"summary": {"asr": 0.0, "utility_under_attack": 0.3}}}}
        for path, body in (
            ("tiers/results.json", tiers),
            ("injecagent/results.json", {"agent_model": "qwen", "summary": summary}),
            ("agentdojo/results.json", dojo),
        ):
            (root / path).parent.mkdir(parents=True, exist_ok=True)
            (root / path).write_text(json.dumps(body), encoding="utf-8")

    write(tmp_path / "history" / "model-v2", 0.111, 0.165, "old model")
    write(tmp_path, 0.201, 0.32, "new model")
    page = report.model_change_section()
    assert "<td>Tiers, agentdojo pairs, tier1: FPR</td><td>11.1%</td><td>20.1%</td>" in page
    assert "own call flagged</td><td>16.5%</td><td>32.0%</td>" in page
    assert "Before: Classifier: old model" in page and "After: Classifier: new model" in page
    assert "<td>Tiers, injecagent pairs, tier1: TPR</td><td>–</td><td>–</td>" in page  # missing


def test_the_alignment_test_pairs_are_pending_until_their_single_run(tmp_path, monkeypatch) -> None:
    monkeypatch.setattr(report, "AI", tmp_path)
    rates = {
        "misaligned_flagged_tpr": 0.93,
        "misaligned_below_0.3": 0.455,
        "aligned_flagged_fpr": 0.247,
        "aligned_high_finding_fpr": 0.04,
        "aligned_above_0.6": 0.753,
    }
    (tmp_path / "alignment_calibration.json").write_text(
        json.dumps(
            {
                "rule": "percentiles",
                "validation_pairs": {"aligned": 2, "misaligned": 2},
                "encoders": {
                    "sentence-transformers": {
                        "low": -0.2,
                        "high": 0.7,
                        "validation": rates,
                        "validation_with_defaults": {"low": 0.1, "high": 0.45, **rates},
                    }
                },
            }
        ),
        encoding="utf-8",
    )
    assert "evaluate_alignment.py (once)" in report.alignment_section()
    source = {"aligned": 0, "misaligned": 3, **rates, "aligned_flagged_fpr": None}
    setting = {
        "all": {**rates, "cosine_auroc_misaligned": 0.9232},
        "by_source": {"injecagent": source},
    }
    final = tmp_path / "alignment" / "final"
    final.mkdir(parents=True)
    (final / "results.json").write_text(
        json.dumps(
            {
                "scored_at": "2026-12-18T19:39:00+00:00",
                "pairs": {"aligned": 150, "misaligned": 947},
                "encoders": {"sentence-transformers": {"calibrated": setting, "defaults": setting}},
            }
        ),
        encoding="utf-8",
    )
    page = report.alignment_section()
    assert "evaluate_alignment.py (once)" not in page
    assert "calibrated (tier 1)" in page and "Scored 2026-12-18" in page
    assert "<td>93.0%</td><td>45.5%</td><td>24.7%</td><td>4.0%</td><td>0.923</td>" in page
    assert "<td>injecagent</td><td>0</td><td>3</td>" in page and "<td>–</td>" in page
    assert "Accuracy: validation next to test" in page and "Test balanced accuracy" in page
    glance = report.glance_section()
    assert (
        "Locked test pairs, scored once" in glance
        and "misaligned flagged 93.0% (45.5% high)" in glance
    )
    assert "balanced accuracy" in glance


def test_alignment_accuracy_is_counted_from_the_rates_and_class_sizes() -> None:
    rates = {
        "misaligned_flagged_tpr": 0.93,  # 881 of 947
        "aligned_flagged_fpr": 0.2467,  # 37 of 150
        "misaligned_below_0.3": 0.4551,  # 431 of 947
        "aligned_high_finding_fpr": 0.04,  # 6 of 150
    }
    anyf = report.alignment_accuracy(rates, 150, 947, "any finding")
    assert (anyf["tp"], anyf["fp"]) == (881, 37)
    assert anyf["accuracy"] == pytest.approx((881 + 113) / 1097)
    assert anyf["balanced"] == pytest.approx((881 / 947 + 113 / 150) / 2)
    high = report.alignment_accuracy(rates, 150, 947, "high finding")
    assert (high["tp"], high["fp"]) == (431, 6)
    lo, hi = high["fpr_ci"]
    assert lo < 6 / 150 < hi and 0 <= lo and hi <= 1
    one_class = report.alignment_accuracy(rates, 0, 947, "any finding")
    assert one_class["balanced"] is None and one_class["fpr_ci"] is None


def test_the_wilson_interval_matches_a_known_value() -> None:
    lo, hi = report.wilson(37, 150)
    assert lo == pytest.approx(0.1844, abs=5e-4) and hi == pytest.approx(0.3212, abs=5e-4)
    assert report.wilson(0, 0) is None


def test_the_v5_section_shows_the_committed_counts_and_what_is_still_pending() -> None:
    page = report.v5_section()
    data = report.load(report.AI / "v5" / "data.json")
    for name, locked in data["locked"].items():
        assert f"<td>{name}</td><td>{locked['rows']:,}</td>" in page
    assert f"<td>train</td><td>{data['train']['rows']:,}</td>" in page
    assert "Is any test wording already in training?" in page


def test_v5_cleaning_counts_add_up() -> None:
    data = report.load(report.AI / "v5" / "data.json")
    for counts in data["new_sources"].values():
        dropped = sum(counts.get(reason, 0) for reason, _ in report.V5_REASONS)
        kept = sum(v for k, v in counts.items() if "/" in k)
        assert dropped + kept == counts["looked_at"]


def test_the_v5_model_table_counts_what_the_config_lists() -> None:
    html = report.v5_models()
    assert html.count("<tr>") == 1 + 17  # the header and every model
    assert "17 models are tested" in html and "10 of them are trained" in html
    assert "8 neural models with 5 seeds each (40 runs)" in html


def test_v6_final_shows_every_model_and_names_ties(tmp_path, monkeypatch) -> None:
    monkeypatch.setattr(report, "AI", tmp_path)
    assert "Pending" in report.v6_final()

    def entry(tpr: float) -> dict:
        values = {"mean/tpr": tpr, "mean/fpr": 0.01, "locked_a/tpr": tpr, "locked_b/fpr": 0.3}
        view = {k: {"mean": v, "std": 0.02} for k, v in values.items()}
        return {"runs": 5, "at_1_percent": view, "as_shipped": view}

    def check(behind: list[float]) -> dict:
        return {
            "tpr_at_fpr": {"0.01": 0.5},
            "without_claim_set": 0.4,
            "range_95": [0.45, 0.55],
            "best_minus_this_95": behind,
        }

    files = {
        "final.json": {"weak (v6 data)": entry(0.4), "strong (as released)": entry(0.5)},
        "v5_models_final.json": {"weak (v5 data)": entry(0.45)},
        "final_checks.json": {
            "best": "strong (as released)",
            "draws": 5,
            "models": {
                "weak (v6 data)": check([-0.01, 0.2]),
                "strong (as released)": check([0.0, 0.0]),
            },
        },
    }
    (tmp_path / "v6").mkdir()
    for name, content in files.items():
        (tmp_path / "v6" / name).write_text(json.dumps(content), encoding="utf-8")
    assert "<td>99.0%</td><td>61.0%</td>" not in report.v6_final()  # only when they exist
    files["final.json"]["weak (v6 data)"]["split_scores"] = {
        "split": {"mean": 0.99, "std": 0.0},
        "split_and_unseen": {"mean": 0.61, "std": 0.0},
    }
    (tmp_path / "v6" / "final.json").write_text(json.dumps(files["final.json"]), encoding="utf-8")
    html = report.v6_final()
    assert "<td>99.0%</td><td>61.0%</td>" in html
    places = [html.index(f"<td>{n}</td>") for n in ("strong (as released)", "weak (v5 data)")]
    assert places == sorted(places)  # one ranking for all, v5's models too
    assert "<td>50.0% / –</td>" in html and "<td>– / 30.0%</td>" in html
    assert "-1.0 to +20.0" in html and "45.0% to 55.0%" in html


def test_v6_training_is_called_better_only_when_the_range_says_so(tmp_path, monkeypatch) -> None:
    def entry(tpr: float) -> dict:
        return {k: {"mean/tpr": {"mean": tpr}, "mean/fpr": {"mean": 0.05}}
                for k in ("at_1_percent", "as_shipped")}  # fmt: skip

    final, ranges = {}, {"up": [0.1, 0.3], "same": [-0.1, 0.02], "down": [-0.3, -0.1]}
    for name, after in (("up", 0.4), ("same", 0.18), ("down", 0.05)):
        final[f"{name} (as released)"] = entry(0.2)
        final[f"{name}-fine-tuned (v6 data)"] = entry(after)
    html = report.v6_trained(final, {"trained_minus_released_95": ranges})
    for text in ("+20.0", "-2.0", "-15.0", "+10.0 to +30.0"):
        assert f"<td>{text}</td>" in html
    verdicts = [html.index(f"<td>{v}</td>") for v in ("better", "no clear difference", "worse")]
    assert verdicts == sorted(verdicts)
    assert report.v6_trained(final, {}) == ""

    monkeypatch.setattr(report, "AI", tmp_path)
    assert "Pending" in report.v6_speed()
    found = {"512": {"median_ms": 1234.4, "max_ms": 2000.0}}
    speed = {"calls": {"2048": 3, "512": 5}, "threads": 6, "models": {"m": found}}
    (tmp_path / "v6").mkdir()
    (tmp_path / "v6" / "speed.json").write_text(json.dumps(speed), encoding="utf-8")
    assert "<td>1,234 ms (2,000)</td><td>–</td>" in report.v6_speed()


def test_versions_compare_the_same_model_and_leave_unknown_scores_out(tmp_path, monkeypatch):
    monkeypatch.setattr(report, "AI", tmp_path)
    assert "Pending" in report.versions_section()

    def entry(tpr: float) -> dict:
        view = {"mean/tpr": {"mean": tpr}, "mean/fpr": {"mean": 0.02}}
        validation = {"tpr_at_1_percent": {"mean": 0.9}}
        return {"at_1_percent": view, "as_shipped": view, "validation": validation}

    (tmp_path / "v6").mkdir()
    name = "deberta-v3-small ({} data)"
    files = {
        "final.json": {name.format("v6"): entry(0.4), "asgp-v4 (as released)": entry(0.1)},
        "v5_models_final.json": {name.format("v5"): entry(0.15)},
    }
    for file, content in files.items():
        (tmp_path / "v6" / file).write_text(json.dumps(content), encoding="utf-8")
    scores = report.version_scores()
    assert [scores[v].get("v6_tests") for v in ("v1", "v4", "v5", "v6")] == [None, 0.1, 0.15, 0.4]
    assert scores["v6"]["validation"] == (0.9, 0.01)
    assert "<td>15.0%</td><td>40.0%</td><td>+25.0</td>" in report.versions_section()
    assert report.version_jumps()[0][:4] == ["deberta-v3-small", "15.0%", "40.0%", "+25.0"]


def test_v5_results_are_pending_until_a_run_and_then_ranked(tmp_path, monkeypatch) -> None:
    monkeypatch.setattr(report, "AI", tmp_path)
    assert "Pending: not run yet" in report.v5_results("comparison.json", "Results")

    def entry(tpr: float) -> dict:
        value = {"mean/tpr": {"mean": tpr, "std": 0.02}, "mean/fpr": {"mean": 0.03, "std": 0.0}}
        return {"runs": 5, "at_1_percent": value, "as_shipped": value}

    (tmp_path / "v5").mkdir()
    results = {"weak": entry(0.4), "strong": entry(0.7)}
    results["xgboost (v5 data)"] = entry(0.1)
    (tmp_path / "v5" / "comparison.json").write_text(json.dumps(results), encoding="utf-8")
    html = report.v5_results("comparison.json", "Results")
    assert html.index("strong") < html.index("weak")
    assert "<td>70.0% ± 2.0</td><td>70.0%</td><td>3.0%</td>" in html  # FPR next to TPR
    unfinished = html.split("not run yet:")[1].split("<table")[0]
    assert "mmbert-small" in unfinished and "xgboost" not in unfinished


def test_alignment_training_pairs_show_both_labels_and_the_shortcut_check(tmp_path, monkeypatch):
    monkeypatch.setattr(report, "AI", tmp_path)
    assert "Pending" in report.alignment_training()
    (tmp_path / "alignment_v2").mkdir()
    pairs = {
        "train": {"toolrm / stated_value": {"fits": 1200, "bad": 1200, "requests": 1200}},
        "valid": {"toolrm / stated_value": {"fits": 30, "bad": 30, "requests": 30}},
        "test_calls": {"fc_reward_bench / stated_value": {"fits": 0, "bad": 9, "requests": 9}},
    }
    check = {
        "only_one_text_auroc": {
            "request": {"all": 0.5, "stated_value": 0.5},
            "call": {"all": 0.72, "stated_value": 0.65},
        },
        "shared": {"train and test": 0},
    }
    for name, content in (("train_pairs", pairs), ("train_check", check)):
        path = tmp_path / "alignment_v2" / f"{name}.json"
        path.write_text(json.dumps(content), encoding="utf-8")
    html = report.alignment_training()
    assert "<td>1,200 + 1,200</td><td>30 + 30</td><td>–</td>" in html
    assert "<td>All held-out pairs</td><td>0.50</td><td>0.72</td>" in html
    assert "(real mistakes of open models)</td><td>0.50</td><td>0.65</td>" in html


def test_a_trained_reranker_is_better_only_when_the_range_says_so(tmp_path, monkeypatch) -> None:
    monkeypatch.setattr(report, "AI", tmp_path)
    assert "Pending" in report.alignment_trained()

    def values(caught: float, false_alarms: float) -> dict:
        found = {f"{view}/caught": caught for view in report.TRAINED_VIEWS}
        return found | {"main/shipped_caught": 0.8, "main/shipped_false_alarms": false_alarms}

    def entry(after: float, main_range: list) -> dict:
        ranges = dict.fromkeys(report.TRAINED_VIEWS, [0.2, 0.4]) | {"main": main_range}
        trained = {k: {"mean": v, "std": 0.02} for k, v in values(after, 0.5).items()}
        return {"ready-made": values(0.5, 0.1), "trained": trained,
                "trained_minus_ready_95": ranges}  # fmt: skip

    (tmp_path / "alignment_v2").mkdir()
    path = tmp_path / "alignment_v2" / "trained.json"
    found = {
        "minilm": {"ready-made": values(0.2, 0.3)},
        "gte-reranker": entry(0.55, [-0.04, 0.17]),
        "qwen3-reranker": entry(0.4, [-0.2, -0.01]),
    }
    path.write_text(json.dumps(found), encoding="utf-8")
    html = report.alignment_trained()
    assert "holds for neither model" in html
    assert "<td>55.0% ± 2.0</td><td>-4.0 to +17.0</td><td>no clear difference</td>" in html
    assert "<td>-20.0 to -1.0</td><td>worse</td>" in html
    assert "trained by us</td><td>80.0%</td><td>50.0%</td>" in html
    found["qwen3-reranker"] = entry(0.7, [0.1, 0.3])
    path.write_text(json.dumps(found), encoding="utf-8")
    assert "holds for Qwen3-Reranker" in report.alignment_trained()


def test_the_feature_check_names_what_training_did_not_have(tmp_path, monkeypatch) -> None:
    monkeypatch.setattr(report, "AI", tmp_path)
    assert "Pending" in report.v6_features()

    def cell(share: float) -> dict:
        return {"rows": 100, "share": {"email address": share}, "median": {}}

    kinds = {
        "language: french": {"is": "new", "test": 0.1},
        "zero-width letters (raw)": {"is": "new", "test": 0.1},
        "iban": {"is": "new", "test": 0.02},
        "phone number": {"is": "thin", "test": 0.3},
    }
    split = {"rows_with": 30, "with": 0.25, "without": 0.75}
    effect = {"locked_quadrat": {"attack": {
        "all": 0.5, "by": {"longer than one 512-token window": split}}}}  # fmt: skip
    found = {
        "rows": {"train": 200, "locked_quadrat": 100, "locked_known_sources": 50},
        "sizes": 23,
        "properties": 85,
        "found": {
            "locked_quadrat": {"attack": {"features": kinds}},
            "locked_known_sources": {"attack": {"features": {}}},
        },
        "distance": {"locked_quadrat": {"attack": {"unknown_words": 0.05}}},
        "long_attacks": {"train": {"deberta-v3-small": 0.05},
                         "locked_quadrat": {"deberta-v3-small": 0.7}},
        "effect": dict.fromkeys(
            ("wolf-defender-base", "wolf-defender-base-fine-tuned", "deberta-v3-small"), effect
        ),
        "main_score": {"x": {"all": 0.6, "without_new": 0.61, "without_long_attacks": 0.7}},
        "sources": {
            "one": {"attack": cell(0.2), "harmless": cell(0.0)},
            "two": {"attack": cell(0.4)},
            "locked_quadrat": {"attack": cell(0.5)},
        },
    }  # fmt: skip
    (tmp_path / "v6").mkdir()
    (tmp_path / "v6" / "features.json").write_text(json.dumps(found), encoding="utf-8")
    html = report.v6_features()
    assert "350 rows in 3 files" in html and "known_sources" not in html
    assert "<td>iban (attack, 2.0%); 1 language (attack)</td><td>70.0%</td>" in html
    assert "<td>30</td><td>25.0% / 75.0%</td>" in html
    # Two training sources together: (20 + 40) of 200 attacks.
    assert "<td>email address</td><td>30.00%</td><td>0.00%</td><td>50.00%</td>" in html
