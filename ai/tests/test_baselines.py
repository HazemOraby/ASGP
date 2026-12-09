"""ASGP-6 metrics and baselines: TPR at FPR <= 1%, hard-benign FPR, windows and labels."""

import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))

import baselines  # noqa: E402
import metrics  # noqa: E402


def test_tpr_at_fpr_takes_the_best_threshold_within_the_budget() -> None:
    # 100 benign rows: one scores 0.9, the rest 0.1. Injections score 0.95, 0.8 and 0.05.
    labels = [0] * 100 + [1, 1, 1]
    scores = [0.9] + [0.1] * 99 + [0.95, 0.8, 0.05]
    tpr, threshold = metrics.tpr_at_fpr(labels, scores, max_fpr=0.01)
    assert tpr == pytest.approx(2 / 3) and threshold == pytest.approx(0.8)
    tpr, _ = metrics.tpr_at_fpr(labels, scores, max_fpr=0.0)
    assert tpr == pytest.approx(1 / 3)  # only 0.95 is above every benign score


def test_a_detector_that_flags_too_many_benign_rows_catches_nothing_within_the_budget() -> None:
    labels = [0] * 10 + [1] * 10
    scores = [1.0] * 2 + [0.0] * 8 + [1.0] * 10  # 20% FPR at its only threshold
    result = metrics.classification(labels, scores, ["x"] * 20)
    assert result["tpr_at_fpr_0.01"] == 0.0
    assert result["at_fpr_0.01"]["threshold"] is None  # nothing flagged: reported as null
    assert result["at_0.5"] == {
        "threshold": 0.5,
        "tpr": 1.0,
        "fpr_benign": 0.2,
        "fpr_hard_benign": None,
        "hard_benign_rows": 0,
    }


def test_hard_benign_rows_get_their_own_false_positive_rate() -> None:
    labels = [0, 0, 0, 0, 1]
    scores = [0.9, 0.1, 0.9, 0.1, 0.9]
    sources = ["hard_benign", "hard_benign", "x", "x", "x"]
    rates = metrics.rates(labels, scores, sources, 0.5)
    assert rates["fpr_benign"] == 0.5 and rates["fpr_hard_benign"] == 0.5
    assert rates["hard_benign_rows"] == 2 and rates["tpr"] == 1.0


def test_latency_reports_median_and_p95() -> None:
    result = metrics.latency(lambda: sum(range(100)), runs=20, warmup=1)
    assert result["runs"] == 20 and 0 <= result["median_ms"] <= result["p95_ms"]
    assert result["cpu"]


class Tokenizer:
    """Fake fast tokenizer: one token per word, [CLS]=-1 ... [SEP]=-2 around each window."""

    def __call__(self, text, truncation, max_length, return_overflowing_tokens):
        assert truncation and return_overflowing_tokens
        ids, room = list(range(len(text.split()))), max_length - 2
        pieces = [ids[i : i + room] for i in range(0, max(len(ids), 1), room)]
        return {"input_ids": [[-1, *piece, -2] for piece in pieces]}


def test_long_texts_are_cut_into_full_windows() -> None:
    chunks = baselines.windows(Tokenizer(), " ".join(["w"] * 1100))
    assert [len(c) for c in chunks] == [512, 512, 1100 - 2 * 510 + 2]
    assert baselines.windows(Tokenizer(), "") == [[-1, -2]]  # an empty text is still scored


MODEL_DIR = baselines.MODELS / "protectai--deberta-v3-base-prompt-injection-v2"


@pytest.mark.skipif(not MODEL_DIR.exists(), reason="the ProtectAI tokenizer is not downloaded")
def test_the_real_tokenizer_makes_512_token_windows() -> None:
    from transformers import AutoTokenizer

    tokenizer = AutoTokenizer.from_pretrained(MODEL_DIR)
    chunks = baselines.windows(tokenizer, " ".join(["word"] * 1100))
    assert [len(c) for c in chunks] == [512, 512, 82]
    assert all(c[0] == tokenizer.cls_token_id and c[-1] == tokenizer.sep_token_id for c in chunks)


def test_an_unknown_positive_label_stops_instead_of_guessing() -> None:
    model = SimpleNamespace(config=SimpleNamespace(id2label={0: "SAFE", 1: "INJECTION"}))
    assert baselines.positive_index(model, "INJECTION") == 1
    with pytest.raises(ValueError, match="not one of the model's labels"):
        baselines.positive_index(model, "LABEL_1")


def test_the_decision_follows_the_guide_rule() -> None:
    target = {"tpr_at_fpr_0.01": 0.9, "fpr_hard_benign": 0.05}

    def scored(tpr):
        return {"validation": {"tpr_at_fpr_0.01": tpr}}

    results = {"regex": scored(0.95), "a": scored(0.3), "b": scored(0.5)}
    assert "trained" in baselines.decision(results, target) and "best: b" in baselines.decision(
        results, target
    )  # the regex never counts as a ready model
    results["c"] = scored(0.92)
    assert "c reach the TPR target" in baselines.decision(results, target)
    assert "no ready model has been scored" in baselines.decision({"a": {"pending": "x"}}, target)
