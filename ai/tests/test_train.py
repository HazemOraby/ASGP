"""ASGP-6 training and calibration helpers: windows, weights, per-text scores, T and thresholds."""

import sys
from pathlib import Path

import numpy as np
import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))

import calibrate  # noqa: E402
import train  # noqa: E402


class Tokenizer:
    """Fake fast tokenizer: one token per word, specials around each overlapping window."""

    def __call__(self, text, truncation, max_length, stride, return_overflowing_tokens):
        ids, room = list(range(len(text.split()))), max_length - 2
        starts = range(0, max(len(ids) - stride, 1), room - stride)
        return {"input_ids": [[-1, *ids[s : s + room], -2] for s in starts]}


def row(text, label):
    return {"text": text, "label": label, "source": "x"}


def test_long_injections_are_left_out_and_long_benign_texts_capped() -> None:
    rows = [
        row("short attack", 1),
        row("short benign", 0),
        row(" ".join(["w"] * 1200), 1),  # three windows, injection position unknown
        row(" ".join(["w"] * 5000), 0),  # many windows, capped at four
    ]
    examples, report = train.training_examples(Tokenizer(), rows)
    assert [e["labels"] for e in examples] == [1, 0, 0, 0, 0, 0]
    assert report["long_injections_left_out"] == 1
    assert report["long_benign_texts_capped_at_4_windows"] == 1


def test_each_text_keeps_the_window_most_likely_to_be_an_injection() -> None:
    logits = [[2.0, -2.0], [0.0, 3.0], [1.0, 0.0], [5.0, -5.0]]
    owner = [0, 0, 0, 1]
    kept, scores = train.per_text(logits, owner, 2)
    assert kept.tolist() == [[0.0, 3.0], [5.0, -5.0]]
    assert scores[0] == pytest.approx(1 / (1 + np.exp(-3.0)))


def test_class_weights_balance_the_loss() -> None:
    rows = [row("a", 1)] + [row("b", 0)] * 3
    weights = train.class_weights(rows)
    assert weights == [4 / 6, 2.0]  # each class contributes the same total weight
    assert weights[0] * 3 == pytest.approx(weights[1] * 1)


def test_the_real_tokenizer_overlaps_windows_by_64_tokens() -> None:
    transformers = pytest.importorskip("transformers")
    try:
        tokenizer = transformers.AutoTokenizer.from_pretrained(
            train.BASE, revision=train.BASE_REVISION, local_files_only=True
        )
    except OSError:
        pytest.skip("the deberta-v3-small tokenizer is not downloaded")
    chunks = train.windows(tokenizer, " ".join(f"word{i}" for i in range(400)))
    assert len(chunks) > 1 and all(len(c) <= 512 for c in chunks)
    first, second = chunks[0][1:-1], chunks[1][1:-1]
    assert first[-64:] == second[:64]


def test_temperature_scaling_recovers_an_overconfident_model() -> None:
    rng = np.random.default_rng(0)
    labels = rng.integers(0, 2, 5000)
    true_logit = np.where(labels == 1, 1.0, -1.0) + rng.normal(0, 1.5, 5000)
    keep = rng.random(5000) < 1 / (1 + np.exp(-true_logit))  # labels drawn from the true p
    labels = keep.astype(int)
    logits = np.stack([np.zeros(5000), true_logit * 3.0], axis=1)  # three times too sharp
    temperature = calibrate.fit_temperature(np, logits, labels)
    assert temperature == pytest.approx(3.0, rel=0.1)


def test_thresholds_respect_their_fpr_budgets() -> None:
    rng = np.random.default_rng(1)
    labels = np.array([0] * 4000 + [1] * 1000)
    margin = np.concatenate([rng.normal(-2, 1, 4000), rng.normal(2, 1, 1000)])
    logits = np.stack([np.zeros(5000), margin], axis=1)
    result = calibrate.calibrate(np, logits, labels.tolist(), ["x"] * 5000)
    assert result["validation_fpr_at"]["t_block"] <= 0.005
    assert result["validation_fpr_at"]["t_review"] <= 0.02
    assert result["t_review"] <= result["t_block"]  # the review band sits below the block band
    assert result["validation_tpr_at"]["t_review"] >= result["validation_tpr_at"]["t_block"]
