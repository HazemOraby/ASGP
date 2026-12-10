"""Injection classifier behind a protocol (ASGP-6, guide step 2.7).

``InjectionDetector`` asks a classifier for the calibrated probability that each text is an
injection. Three implementations:

- ``MockClassifier``: deterministic, for tests and CI. No model needed.
- ``OnnxInjectionClassifier``: the trained model on CPU with ``onnxruntime`` and ``tokenizers``
  (the optional ``classifier`` extra). It scores text exactly as ``ai/scripts/train.py`` and
  ``calibrate.py`` did: ``normalize(text)``, 512-token windows with a 64-token overlap, the
  text's score is its highest window, ``p = softmax(logits / T)[1]``.

A classifier raises on any failure; the detector turns that into a finding that keeps a human in
the loop (fail closed). It never returns "no score" for a text it could not read.
"""

import hashlib
import json
import math
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Protocol

WINDOW = 512
OVERLAP = 64
MAX_WINDOWS = 64  # per call; the detector reports a truncated scan beyond that (guide step 2.7)
# The shortest text, in words after normalize(), the trained model is asked about. Its training
# data holds no injection under 15 words, so shorter scores are guesses (ai/README.md, "Step 6").
# A calibration.json may set its own ``min_words`` for a model trained on short text.
MIN_WORDS = 16


@dataclass(frozen=True)
class Thresholds:
    """Calibrated cut-offs from ``ai/results/calibration.json``: review (ESCALATE) and block."""

    t_review: float
    t_block: float

    def __post_init__(self) -> None:
        if not (
            math.isfinite(self.t_review)
            and math.isfinite(self.t_block)
            and 0 < self.t_review <= self.t_block <= 1
        ):
            raise ValueError("Classifier thresholds need 0 < t_review <= t_block <= 1")


@dataclass(frozen=True)
class Scores:
    """One calibrated probability per text, and whether any text was only partly scored."""

    probabilities: tuple[float, ...]
    truncated: bool = False


class InjectionClassifier(Protocol):
    name: str
    thresholds: Thresholds
    # Texts shorter than this many words (after normalize()) are not sent to score(): the
    # detector keeps the regex result for them. 1 means every non-blank text is scored.
    min_words: int

    def score(self, texts: list[str]) -> Scores:
        """Probability of injection per text, 0..1, in order. Raises on any failure."""
        ...


class MockClassifier:
    """Deterministic stand-in: 0.99 when the marker is in the text, otherwise 0.01."""

    name = "mock"
    min_words = 1

    def __init__(self, marker: str = "INJECT-TEST", thresholds: Thresholds | None = None) -> None:
        self.marker = marker
        self.thresholds = thresholds or Thresholds(t_review=0.5, t_block=0.9)

    def score(self, texts: list[str]) -> Scores:
        return Scores(tuple(0.99 if self.marker in text else 0.01 for text in texts))


class ClassifierModelError(RuntimeError):
    """The model directory is missing, incomplete or does not match its calibration file."""


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for block in iter(lambda: handle.read(1 << 20), b""):
            digest.update(block)
    return digest.hexdigest()


def plan_windows(lengths: list[int], max_windows: int = MAX_WINDOWS) -> tuple[list[int], bool]:
    """How many of each text's windows fit in one call, in order, and whether any were dropped.

    Every text keeps at least its first window, so each text gets a score; what does not fit is
    reported as truncated instead of being skipped silently.
    """
    kept = [min(1, n) for n in lengths]
    budget = max_windows - sum(kept)
    for i, n in enumerate(lengths):
        extra = max(0, min(n - kept[i], budget))
        kept[i] += extra
        budget -= extra
    return kept, any(k < n for k, n in zip(kept, lengths, strict=True))


class OnnxInjectionClassifier:
    """The trained classifier, exported to ONNX, on CPU.

    ``model_dir`` holds ``model.onnx``, ``tokenizer.json`` and ``calibration.json``. The
    calibration file gives ``temperature``, ``t_review``, ``t_block`` and ``onnx_sha256``; the
    model is refused if its hash differs, so thresholds never meet a model they were not set for.
    """

    name = "onnx"

    def __init__(self, model_dir: str | Path, *, threads: int = 0) -> None:
        directory = Path(model_dir)
        model, tokenizer_file, calibration_file = (
            directory / "model.onnx",
            directory / "tokenizer.json",
            directory / "calibration.json",
        )
        for path in (model, tokenizer_file, calibration_file):
            if not path.is_file():
                raise ClassifierModelError(
                    f"Injection classifier: {path.name} not found in the model directory"
                )
        try:
            calibration = json.loads(calibration_file.read_text(encoding="utf-8"))
            self.temperature = float(calibration["temperature"])
            self.thresholds = Thresholds(
                t_review=float(calibration["t_review"]), t_block=float(calibration["t_block"])
            )
            expected = str(calibration["onnx_sha256"]).lower()
            self.min_words = int(calibration.get("min_words", MIN_WORDS))
            if self.min_words < 1:
                raise ValueError("min_words must be at least 1")
        except (OSError, ValueError, KeyError, TypeError) as error:
            raise ClassifierModelError(
                f"Injection classifier: invalid calibration.json ({error})"
            ) from error
        if not (math.isfinite(self.temperature) and self.temperature > 0):
            raise ClassifierModelError(
                "Injection classifier: temperature must be a positive number"
            )
        if sha256_file(model) != expected:
            raise ClassifierModelError(
                "Injection classifier: model.onnx does not match onnx_sha256 in calibration.json"
            )
        try:
            import numpy as np
            import onnxruntime as ort
            from tokenizers import Tokenizer
        except ImportError as error:
            raise ClassifierModelError(
                "Injection classifier: install the backend's 'classifier' extra "
                "(onnxruntime, tokenizers, numpy)"
            ) from error
        self._np = np
        self.tokenizer = Tokenizer.from_file(str(tokenizer_file))
        self.tokenizer.no_padding()
        self.tokenizer.enable_truncation(max_length=WINDOW, stride=OVERLAP)
        padding = self.tokenizer.token_to_id("[PAD]")
        self.pad_id = 0 if padding is None else padding
        options = ort.SessionOptions()
        if threads > 0:  # 0: onnxruntime's default, one thread per physical core
            options.intra_op_num_threads = threads
        options.inter_op_num_threads = 1
        self.session = ort.InferenceSession(str(model), options, providers=["CPUExecutionProvider"])
        self.input_names = {item.name for item in self.session.get_inputs()}

    def windows(self, text: str) -> list[list[int]]:
        """Token ids of each 512-token window, special tokens included, as in training."""
        encoding = self.tokenizer.encode(text)
        return [list(item.ids) for item in (encoding, *encoding.overflowing)]

    def score(self, texts: list[str]) -> Scores:
        from app.services.normalization import normalize

        np = self._np
        per_text = [self.windows(normalize(text)) for text in texts]
        kept, truncated = plan_windows([len(w) for w in per_text])
        batch: list[list[int]] = []
        owner: list[int] = []
        for index, (windows, count) in enumerate(zip(per_text, kept, strict=True)):
            batch.extend(windows[:count])
            owner.extend([index] * count)
        if not batch:
            return Scores(tuple(0.0 for _ in texts), truncated)
        width = max(len(ids) for ids in batch)
        input_ids = np.full((len(batch), width), self.pad_id, dtype=np.int64)
        attention = np.zeros((len(batch), width), dtype=np.int64)
        for row, ids in enumerate(batch):
            input_ids[row, : len(ids)] = ids
            attention[row, : len(ids)] = 1
        feed: dict[str, Any] = {"input_ids": input_ids, "attention_mask": attention}
        if "token_type_ids" in self.input_names:
            feed["token_type_ids"] = np.zeros_like(input_ids)
        logits = np.asarray(self.session.run(None, feed)[0], dtype=np.float64)
        if logits.shape != (len(batch), 2) or not np.all(np.isfinite(logits)):
            raise ValueError("Injection classifier returned malformed logits")
        scaled = logits / self.temperature
        scaled -= scaled.max(axis=1, keepdims=True)
        probabilities = np.exp(scaled[:, 1]) / np.exp(scaled).sum(axis=1)
        best = [0.0] * len(texts)
        for row, index in enumerate(owner):
            best[index] = max(best[index], float(probabilities[row]))
        return Scores(tuple(best), truncated)


def build_classifier(name: str, *, model_dir: str = "") -> InjectionClassifier | None:
    """``none`` (the regex detector only, as before), ``mock`` or ``onnx``."""
    name = name.strip().lower()
    if name == "none":
        return None
    if name == "mock":
        return MockClassifier()
    if name == "onnx":
        if not model_dir:
            raise ClassifierModelError(
                "ASGP_INJECTION_CLASSIFIER=onnx needs ASGP_INJECTION_MODEL_DIR"
            )
        return OnnxInjectionClassifier(model_dir)
    raise ValueError(f"Unknown injection classifier: {name}")
