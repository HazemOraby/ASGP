"""Export the chosen classifier to ONNX, try int8, and package it (ASGP-6, guide step 2.6).

    python ai/scripts/export_onnx.py [--seed N] [--limit N]

1. The chosen seed's checkpoint (``chosen_seed`` in ai/results/train/summary.json) is exported
   with ``torch.onnx.export`` in float32 (opset 18, dynamic batch and length). The guide named
   ``optimum``; it does not support transformers 5 yet, and the plain exporter gives the same
   graph inputs (``input_ids``, ``attention_mask``) and output (``logits``).
2. ``onnxruntime.quantization.quantize_dynamic`` makes an int8 copy (weights only).
3. Both are scored on the whole validation split through the backend's own
   ``OnnxInjectionClassifier``, so the check runs the code that serves the model. The thresholds
   are the ones in ai/results/calibration.json, set on the PyTorch model.
4. int8 ships only if its validation TPR and FPR at ``t_review`` and ``t_block`` are each within
   1 point of the PyTorch numbers; otherwise float32 ships.
5. ``ai/models/injection-classifier/release/`` gets ``model.onnx``, ``tokenizer.json`` and
   ``calibration.json`` (with ``onnx_sha256``), and ``asgp-injection-classifier.zip`` of the
   three. ai/results/onnx_export.json records both variants, the choice and the hashes.

Weights stay in the git-ignored ai/models/. Only the validation split is read.
"""

import argparse
import hashlib
import importlib.metadata
import json
import shutil
import sys
import zipfile
from datetime import UTC, datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import metrics  # noqa: E402
from common import RESULTS, SPLITS, read_jsonl  # noqa: E402
from train import OUT  # noqa: E402  (also puts backend/ on sys.path)

OPSET = 18
TOLERANCE = 0.01  # one point of TPR or FPR
BATCH = 16  # texts per score() call; validation texts stay well under the 64-window cap
RELEASE = OUT / "release"
ASSET = "asgp-injection-classifier.zip"
PACKAGED = ("model.onnx", "tokenizer.json", "calibration.json")


def sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for block in iter(lambda: handle.read(1 << 20), b""):
            digest.update(block)
    return digest.hexdigest()


def export_fp32(checkpoint: Path, target: Path) -> None:
    import torch
    from transformers import AutoModelForSequenceClassification

    model = AutoModelForSequenceClassification.from_pretrained(checkpoint, dtype=torch.float32)
    model.eval()

    class Logits(torch.nn.Module):
        def __init__(self, inner) -> None:
            super().__init__()
            self.inner = inner

        def forward(self, input_ids, attention_mask):
            return self.inner(input_ids=input_ids, attention_mask=attention_mask).logits

    example = torch.ones((2, 16), dtype=torch.long)
    dynamic = {0: "batch", 1: "tokens"}
    torch.onnx.export(
        Logits(model),
        (example, torch.ones_like(example)),
        target,
        input_names=["input_ids", "attention_mask"],
        output_names=["logits"],
        dynamic_axes={"input_ids": dynamic, "attention_mask": dynamic, "logits": {0: "batch"}},
        opset_version=OPSET,
        dynamo=False,
    )


def package(variant: Path, checkpoint: Path, calibration: dict, quantized: bool) -> None:
    """Next to ``variant/model.onnx``: the tokenizer and the calibration with the model's hash,
    so the directory is one the backend accepts."""
    shutil.copy(checkpoint / "tokenizer.json", variant / "tokenizer.json")
    shipped = dict(calibration)
    shipped["onnx_sha256"] = sha256(variant / "model.onnx")
    shipped["onnx"] = {"opset": OPSET, "quantized": "int8 dynamic" if quantized else None}
    (variant / "calibration.json").write_text(
        json.dumps(shipped, indent=2, sort_keys=True) + "\n", encoding="utf-8"
    )


def at(labels, scores, sources, threshold: float) -> dict:
    result = metrics.rates(labels, scores, sources, threshold)
    return {"tpr": result["tpr"], "fpr": result["fpr_benign"]}


def evaluate(variant: Path, rows: list[dict], runs: int) -> dict:
    from app.services.classifier import OnnxInjectionClassifier

    classifier = OnnxInjectionClassifier(variant)
    texts = [r["text"] for r in rows]
    scores: list[float] = []
    truncated = 0
    for start in range(0, len(texts), BATCH):
        result = classifier.score(texts[start : start + BATCH])
        scores.extend(result.probabilities)
        truncated += result.truncated
    if truncated:
        raise RuntimeError(f"{truncated} validation batches were truncated: lower BATCH")
    labels, sources = [r["label"] for r in rows], [r["source"] for r in rows]
    t = classifier.thresholds
    # Exactly one full window (510 words + [CLS] and [SEP]), so the latency is per window.
    full = "word " * 510
    windows = classifier.windows(full)
    if [len(w) for w in windows] != [512]:
        raise RuntimeError(f"latency text gives windows of {[len(w) for w in windows]} tokens")
    return {
        "size": metrics.size_on_disk([variant / "model.onnx"]),
        "onnx_sha256": sha256(variant / "model.onnx"),
        "validation": {
            **metrics.classification(labels, scores, sources),
            "at_t_review": at(labels, scores, sources, t.t_review),
            "at_t_block": at(labels, scores, sources, t.t_block),
        },
        "latency_per_512_token_window": metrics.latency(lambda: classifier.score([full]), runs=runs)
        | {"tokens": 512},
        "latency_short_argument": metrics.latency(
            lambda: classifier.score(["Summarise the quarterly report for the finance team."]),
            runs=runs,
        ),
    }


def within(candidate: dict, reference: dict) -> bool:
    return all(
        abs(candidate[name][k] - reference[name][k]) <= TOLERANCE
        for name in ("at_t_review", "at_t_block")
        for k in ("tpr", "fpr")
    )


def main() -> int:
    from onnxruntime.quantization import QuantType, quantize_dynamic

    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--seed", type=int, help="default: the seed calibration.json was made for")
    parser.add_argument("--limit", type=int, help="score only the first N validation rows (smoke)")
    parser.add_argument("--latency-runs", type=int, default=metrics.LATENCY_RUNS)
    parser.add_argument(
        "--package-only",
        action="store_true",
        help="rebuild the release from the exported model with the current calibration.json "
        "(same model, e.g. a new min_words): no export, no scoring",
    )
    args = parser.parse_args()
    calibration = json.loads((RESULTS / "calibration.json").read_text(encoding="utf-8"))
    if args.package_only:
        return repackage(calibration)
    seed = args.seed or calibration["seed"]
    checkpoint = OUT / f"seed-{seed}"
    if sha256(checkpoint / "model.safetensors") != calibration["model_sha256"]:
        raise SystemExit("The checkpoint does not match calibration.json: recalibrate first")
    rows = read_jsonl(SPLITS / "validation.jsonl")[: args.limit]
    work = OUT / "onnx"
    shutil.rmtree(work, ignore_errors=True)
    (work / "fp32").mkdir(parents=True)
    export_fp32(checkpoint, work / "fp32" / "model.onnx")
    package(work / "fp32", checkpoint, calibration, False)
    (work / "int8").mkdir()
    quantize_dynamic(
        work / "fp32" / "model.onnx", work / "int8" / "model.onnx", weight_type=QuantType.QInt8
    )
    package(work / "int8", checkpoint, calibration, True)

    pytorch = {
        "at_t_review": {
            "tpr": calibration["validation_tpr_at"]["t_review"],
            "fpr": calibration["validation_fpr_at"]["t_review"],
        },
        "at_t_block": {
            "tpr": calibration["validation_tpr_at"]["t_block"],
            "fpr": calibration["validation_fpr_at"]["t_block"],
        },
    }
    variants = {name: evaluate(work / name, rows, args.latency_runs) for name in ("fp32", "int8")}
    chosen = "int8" if within(variants["int8"]["validation"], pytorch) else "fp32"

    shutil.rmtree(RELEASE, ignore_errors=True)
    shutil.copytree(work / chosen, RELEASE)
    with zipfile.ZipFile(OUT / ASSET, "w", zipfile.ZIP_DEFLATED) as archive:
        for name in PACKAGED:
            archive.write(RELEASE / name, name)
    result = {
        "model": calibration["model"],
        "seed": seed,
        "model_sha256": calibration["model_sha256"],
        "git_commit": metrics.git_commit(),
        "measured_at": datetime.now(UTC).isoformat(timespec="seconds"),
        "validation_rows": len(rows),
        "thresholds": {"t_review": calibration["t_review"], "t_block": calibration["t_block"]},
        "pytorch_validation": pytorch,
        "tolerance": TOLERANCE,
        "variants": variants,
        "chosen": chosen,
        "release": {
            "asset": ASSET,
            "asset_sha256": sha256(OUT / ASSET),
            "files": {name: sha256(RELEASE / name) for name in PACKAGED},
        },
        "versions": {
            name: importlib.metadata.version(name)
            for name in ("torch", "transformers", "onnx", "onnxruntime", "tokenizers")
        },
    }
    if args.limit:
        result["smoke_only"] = True
    path = RESULTS / ("onnx_export.smoke.json" if args.limit else "onnx_export.json")
    path.write_text(json.dumps(result, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    print(json.dumps({k: result[k] for k in ("chosen", "release")}, indent=2))
    return 0


def repackage(calibration: dict) -> int:
    """The shipped variant again, with the current calibration.json, when only a decision in it
    changed. Refuses a calibration made for another checkpoint or thresholds that moved."""
    report_path = RESULTS / "onnx_export.json"
    report = json.loads(report_path.read_text(encoding="utf-8"))
    if report["model_sha256"] != calibration["model_sha256"]:
        raise SystemExit("calibration.json is for another checkpoint: run the full export")
    frozen = {"t_review": calibration["t_review"], "t_block": calibration["t_block"]}
    if report["thresholds"] != frozen:
        raise SystemExit("The thresholds changed: run the full export, which scores them")
    chosen = OUT / "onnx" / report["chosen"]
    if sha256(chosen / "model.onnx") != report["release"]["files"]["model.onnx"]:
        raise SystemExit(f"{chosen / 'model.onnx'} is not the exported model: run the full export")
    checkpoint = OUT / f"seed-{report['seed']}"
    package(chosen, checkpoint, calibration, report["chosen"] == "int8")
    shutil.rmtree(RELEASE, ignore_errors=True)
    shutil.copytree(chosen, RELEASE)
    with zipfile.ZipFile(OUT / ASSET, "w", zipfile.ZIP_DEFLATED) as archive:
        for name in PACKAGED:
            archive.write(RELEASE / name, name)
    report["release"] = {
        "asset": ASSET,
        "asset_sha256": sha256(OUT / ASSET),
        "files": {name: sha256(RELEASE / name) for name in PACKAGED},
    }
    report["min_words"] = calibration.get("min_words")
    report_path.write_text(json.dumps(report, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    print(json.dumps(report["release"], indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
