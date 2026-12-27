"""The trained checkpoint on a GPU, scoring text exactly as the backend's ONNX classifier does.

The final evaluation (``evaluate_classifier.py --checkpoint DIR``) can run on a Colab GPU with the
PyTorch checkpoint instead of the shipped ONNX file on a CPU. Only the forward pass changes:
``TorchInjectionClassifier`` reuses ``OnnxInjectionClassifier.score`` (``normalize()``, 512-token
windows with a 64-token overlap, highest window wins, ``softmax(logits / T)``, the window budget
per call) and swaps the ONNX session for the PyTorch model. Temperature, thresholds and
``min_words`` come from the committed ``ai/results/calibration.json``.

The shipped ONNX file was checked against this checkpoint on all validation rows
(``ai/results/onnx_export.json``); the run records which artefact scored the locked sets.
"""

import json
import math
import sys
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parent))
from common import AI, RESULTS, ROOT  # noqa: E402

sys.path.insert(0, str(ROOT / "backend"))
from app.services.classifier import (  # noqa: E402
    MIN_WORDS,
    OVERLAP,
    WINDOW,
    ClassifierModelError,
    OnnxInjectionClassifier,
    Thresholds,
    sha256_file,
)

CALIBRATION = RESULTS / "calibration.json"
RELEASE = AI / "results" / "history" / "model-v4" / "model_release.json"  # the model it scored
# Windows per forward pass: the backend sends up to 64 per call; a small GPU may need fewer.
CHUNK = 64


class TorchSession:
    """Stands in for ``onnxruntime.InferenceSession``: ``run(None, feed)`` returns ``[logits]``."""

    def __init__(self, model: Any, device: str, chunk: int = CHUNK) -> None:
        self.model, self.device, self.chunk = model, device, chunk

    def run(self, _outputs: None, feed: dict) -> list:
        import numpy as np
        import torch

        ids, mask = feed["input_ids"], feed["attention_mask"]
        parts = []
        with torch.no_grad():
            for start in range(0, len(ids), self.chunk):
                out = self.model(
                    input_ids=torch.from_numpy(ids[start : start + self.chunk]).to(self.device),
                    attention_mask=torch.from_numpy(mask[start : start + self.chunk]).to(
                        self.device
                    ),
                )
                parts.append(out.logits.float().cpu().numpy())
        return [np.concatenate(parts)]


class TorchInjectionClassifier(OnnxInjectionClassifier):
    """``OnnxInjectionClassifier`` with the PyTorch checkpoint in place of the ONNX session."""

    name = "pytorch"

    def __init__(
        self,
        checkpoint: str | Path,
        *,
        calibration_file: Path = CALIBRATION,
        device: str | None = None,
        chunk: int = CHUNK,
    ) -> None:
        directory = Path(checkpoint)
        weights, tokenizer_file = directory / "model.safetensors", directory / "tokenizer.json"
        for path in (weights, tokenizer_file, calibration_file):
            if not path.is_file():
                raise ClassifierModelError(f"Checkpoint: {path.name} not found")
        calibration = json.loads(calibration_file.read_text(encoding="utf-8"))
        self.calibration = calibration
        self.temperature = float(calibration["temperature"])
        if not (math.isfinite(self.temperature) and self.temperature > 0):
            raise ClassifierModelError("Checkpoint: temperature must be a positive number")
        self.thresholds = Thresholds(
            t_review=float(calibration["t_review"]), t_block=float(calibration["t_block"])
        )
        self.min_words = int(calibration.get("min_words", MIN_WORDS))
        self.checkpoint_sha256 = sha256_file(weights)
        if self.checkpoint_sha256 != str(calibration["model_sha256"]).lower():
            raise ClassifierModelError(
                "Checkpoint: model.safetensors does not match model_sha256 in calibration.json"
            )

        import numpy as np
        import torch
        from tokenizers import Tokenizer
        from transformers import AutoModelForSequenceClassification

        self._np = np
        self.tokenizer = Tokenizer.from_file(str(tokenizer_file))
        self.tokenizer.no_padding()
        self.tokenizer.enable_truncation(max_length=WINDOW, stride=OVERLAP)
        padding = self.tokenizer.token_to_id("[PAD]")
        self.pad_id = 0 if padding is None else padding
        self.device = device or ("cuda" if torch.cuda.is_available() else "cpu")
        # float32: the checkpoint may be stored in half precision (NaN logits otherwise).
        model = AutoModelForSequenceClassification.from_pretrained(directory, dtype=torch.float32)
        self.session = TorchSession(model.eval().to(self.device), self.device, chunk)
        self.input_names = {"input_ids", "attention_mask"}
        self.device_name = (
            torch.cuda.get_device_name(0) if self.device.startswith("cuda") else "CPU"
        )


def shipped_onnx_sha256(checkpoint_sha256: str, release_file: Path = RELEASE) -> str:
    """The ONNX file released for this checkpoint, from model_release.json; stops on a mismatch."""
    release = json.loads(release_file.read_text(encoding="utf-8"))
    if release["model"]["checkpoint_sha256"] != checkpoint_sha256:
        raise ClassifierModelError(
            "Checkpoint: it is not the checkpoint model_release.json ships (checkpoint_sha256)"
        )
    return release["files"]["model.onnx"]
