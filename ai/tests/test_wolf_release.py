"""ASGP-6: Wolf Defender base as the backend runs it (wolf_rescore.py, wolf_release.py)."""

import json
import sys
from pathlib import Path

import numpy as np
import pytest

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "ai" / "scripts"))
import wolf_release  # noqa: E402
import wolf_rescore  # noqa: E402
from app.services import classifier  # noqa: E402


def read(name: str) -> dict:
    return json.loads((ROOT / name).read_text(encoding="utf-8"))


@pytest.mark.parametrize("length", [0, 1, 510, 511, 956, 957, 3000])
def test_windows_cover_every_token_and_never_pass_the_limit(length: int) -> None:
    content = np.arange(100, 100 + length)
    cut = wolf_rescore.windows(content, 1, 2)
    assert all(len(w) <= wolf_rescore.WINDOW and w[0] == 1 and w[-1] == 2 for w in cut)
    joined = np.concatenate([cut[0][1:-1], *(w[1:-1][wolf_rescore.OVERLAP :] for w in cut[1:])])
    assert joined.tolist() == content.tolist()


def test_windows_are_the_ones_the_backends_tokenizer_cuts() -> None:
    tokenizers = pytest.importorskip("tokenizers")
    words = [f"w{i}" for i in range(1500)]
    vocabulary = {"[CLS]": 0, "[SEP]": 1, "[UNK]": 2} | {w: i + 3 for i, w in enumerate(words)}
    tokenizer = tokenizers.Tokenizer(tokenizers.models.WordLevel(vocabulary, unk_token="[UNK]"))
    tokenizer.pre_tokenizer = tokenizers.pre_tokenizers.Whitespace()
    tokenizer.post_processor = tokenizers.processors.TemplateProcessing(
        single="[CLS] $A [SEP]", special_tokens=[("[CLS]", 0), ("[SEP]", 1)]
    )
    tokenizer.enable_truncation(max_length=classifier.WINDOW, stride=classifier.OVERLAP)
    encoded = tokenizer.encode(" ".join(words))
    expected = [e.ids for e in (encoded, *encoded.overflowing)]
    got = wolf_rescore.windows(np.arange(3, 1503), 0, 1)
    assert [w.tolist() for w in got] == expected


def test_a_text_is_rebuilt_from_its_long_windows() -> None:
    content = np.arange(10, 5010)
    parts, begin = [], 0
    while True:
        parts.append(np.concatenate([[1], content[begin : begin + 2046], [2]]))
        if begin + 2046 >= len(content):
            break
        begin += 2046 - 64
    offsets = np.concatenate([[0], np.cumsum([len(p) for p in parts])])
    rebuilt = wolf_rescore.content_of(np.concatenate(parts), offsets, range(len(parts)))
    assert rebuilt.tolist() == content.tolist()


def test_rates_count_attacks_and_harmless_texts_apart() -> None:
    calibration = {"temperature": 1.0, "t_review": 0.5, "t_block": 0.9}
    scores = {"a": np.array([5.0, 1.0, -5.0, 1.0]), "b": np.array([-1.0])}
    labels = {"a": np.array([1, 1, 0, 0]), "b": np.array([0])}
    got = wolf_release.rates(scores, labels, calibration)
    assert got["a"]["caught"] == {"texts": 2, "t_block": 0.5, "t_review": 1.0}
    assert got["a"]["false_alarms"] == {"texts": 2, "t_block": 0.0, "t_review": 0.5}
    assert "caught" not in got["b"]


def test_the_recorded_release_fits_the_backend_and_the_manifest() -> None:
    calibration, release = (
        read("ai/results/wolf/calibration.json"),
        read("ai/results/wolf/release.json"),
    )
    check, manifest = read("ai/results/wolf/onnx_check.json"), read("ai/config/model_release.json")
    assert (calibration["window"], calibration["overlap"]) == (
        classifier.WINDOW,
        classifier.OVERLAP,
    )
    assert calibration["validation_fpr_at"]["t_block"] <= 0.005
    assert calibration["validation_fpr_at"]["t_review"] <= 0.02
    assert check["decisions_changed"] == 0
    assert check["onnx_sha256"] == release["files"]["model.onnx"]
    assert manifest["files"] == release["files"]
    assert manifest["asset_sha256"] == release["asset_sha256"]
    assert manifest["model"]["checkpoint_sha256"] == calibration["model_sha256"]
