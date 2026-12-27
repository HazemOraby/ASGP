"""Prepare Wolf Defender base, as its makers released it, for the backend (ASGP-6).

    python ai/scripts/wolf_release.py calibrate --weights FOLDER   thresholds, from validation only
    python ai/scripts/wolf_release.py export --weights FOLDER      model.onnx in float32
    python ai/scripts/wolf_release.py check                        the ONNX file against the GPU
    python ai/scripts/wolf_release.py package                      the release folder and its zip

``wolf_rescore.py`` runs first: it gives every text its score with the backend's windows. The
thresholds follow the team's rule for v4: ``t_block`` at no more than 0.5% false alarms on the
validation split and ``t_review`` at no more than 2%. ``check`` scores validation texts with the
ONNX file through the backend's own ``OnnxInjectionClassifier`` and compares every decision.

Results go to ai/results/wolf/; the weights stay in the git-ignored ai/models/.
"""

import argparse
import importlib.metadata
import json
import shutil
import sys
import time
import zipfile
from datetime import UTC, datetime
from pathlib import Path

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parent))
import metrics  # noqa: E402
from build_v5 import write_json  # noqa: E402
from calibrate import calibrate  # noqa: E402
from common import AI, RESULTS, read_jsonl  # noqa: E402
from export_onnx import ASSET, OPSET, PACKAGED, export_fp32, sha256  # noqa: E402
from v5_prepare import split_files  # noqa: E402
from wolf_rescore import OUT as SCORES  # noqa: E402
from wolf_rescore import OVERLAP, RUN, WINDOW  # noqa: E402

MODEL = "wolf-defender-base"
RESULT = RESULTS / "wolf"
WORK = AI / "models" / "wolf-classifier"
RELEASE = WORK / "release"
# Short text is scored: on the development sets the model catches short attacks (Gandalf) and
# flags almost no short harmless text (tool arguments, short replies).
MIN_WORDS = 1
SECONDS = 50  # how long ``check`` scores texts


def manifest() -> dict:
    path = AI / "data" / "MODELS_v6_more.json"
    return json.loads(path.read_text(encoding="utf-8"))[MODEL]


def verified(weights: Path) -> dict:
    """The recorded release, after comparing the files that matter with their fingerprints."""
    recorded = manifest()
    for name in ("model.safetensors", "config.json", "tokenizer.json"):
        if sha256(weights / name) != recorded["files"][name]["sha256"]:
            raise SystemExit(f"{name} is not the file the comparison used")
    return recorded


def rates(scores: dict, labels: dict, calibration: dict) -> dict:
    """Attacks caught and harmless texts flagged per set, at both thresholds."""
    out = {}
    for split, margins in scores.items():
        p = 1 / (1 + np.exp(-margins / calibration["temperature"]))
        entry = {}
        for name, label in (("caught", 1), ("false_alarms", 0)):
            chosen = p[labels[split] == label]
            if len(chosen):
                entry[name] = {
                    "texts": len(chosen),
                    "t_block": round(float((chosen >= calibration["t_block"]).mean()), 4),
                    "t_review": round(float((chosen >= calibration["t_review"]).mean()), 4),
                }
        out[split] = entry
    return out


def run_calibrate(weights: Path) -> None:
    recorded = verified(weights)
    saved, files = np.load(SCORES), split_files("v6")
    rows = {split: read_jsonl(files[split]) for split in saved.files}
    labels = {split: np.array([int(r["label"]) for r in part]) for split, part in rows.items()}
    margins = saved["validation"]
    result = {
        "model": f"{recorded['repo']} as released",
        "revision": recorded["revision"],
        "license": recorded["license"],
        "model_sha256": recorded["files"]["model.safetensors"]["sha256"],
        "git_commit": metrics.git_commit(),
        "measured_at": datetime.now(UTC).isoformat(timespec="seconds"),
        "validation_rows": len(margins),
        "window": WINDOW,
        "overlap": OVERLAP,
        "min_words": MIN_WORDS,
        **calibrate(
            np,
            np.stack([-margins / 2, margins / 2], axis=1),
            labels["validation"],
            [r["source"] for r in rows["validation"]],
        ),
    }
    del result["validation_hard_benign_fpr_at"]  # v6's validation split has no such texts
    write_json(RESULT / "calibration.json", result)
    write_json(RESULT / "development.json", rates(dict(saved), labels, result))
    # The locked tests are not scored again: these are the comparison's saved scores, with the
    # makers' windows. A text of one 512-token window has the same score in the backend.
    final = dict(np.load(RUN / "final.npz"))
    locked = {k: np.array([int(r["label"]) for r in read_jsonl(files[k])]) for k in final}
    write_json(RESULT / "locked_saved_scores.json", rates(final, locked, result))
    print(json.dumps(result, indent=2))


def run_export(weights: Path) -> None:
    verified(weights)
    WORK.mkdir(parents=True, exist_ok=True)
    export_fp32(weights, WORK / "model.onnx")
    shutil.copy(weights / "tokenizer.json", WORK / "tokenizer.json")
    shutil.copy(weights / "LICENSE", WORK / "LICENSE")


def ship() -> dict:
    """The folder the backend loads: the model, its tokenizer and its calibration."""
    calibration = json.loads((RESULT / "calibration.json").read_text(encoding="utf-8"))
    calibration["onnx_sha256"] = sha256(WORK / "model.onnx")
    calibration["onnx"] = {"opset": OPSET, "quantized": None}
    write_json(WORK / "calibration.json", calibration)
    return calibration


def run_check() -> None:
    """The longest text first, then random ones, one at a time as the backend gets them."""
    calibration = ship()
    from app.services.classifier import OnnxInjectionClassifier

    classifier = OnnxInjectionClassifier(WORK)
    rows = read_jsonl(split_files("v6")["validation"])
    margins = np.load(SCORES)["validation"]
    expected = 1 / (1 + np.exp(-margins / calibration["temperature"]))
    limits = (calibration["t_review"], calibration["t_block"])
    order = np.random.default_rng(0).permutation(len(rows))
    longest = max(range(len(rows)), key=lambda i: len(rows[i]["text"]))
    differences, changed, started = [], 0, time.perf_counter()
    for index in [longest, *order]:
        got = classifier.score([rows[index]["text"]]).probabilities[0]
        differences.append(abs(got - expected[index]))
        changed += any((got >= limit) != (expected[index] >= limit) for limit in limits)
        if time.perf_counter() - started > SECONDS:
            break
    speed = {}
    for name, words, runs in (("8", 8, 15), ("128", 126, 9), ("512", 510, 7), ("2048", 2046, 3)):
        text = " ".join(["word"] * words)
        speed[f"{name}_tokens"] = {
            **metrics.latency(lambda text=text: classifier.score([text]), runs=runs, warmup=1),
            "windows": len(classifier.windows(text)),
        }
    result = {
        "onnx_sha256": calibration["onnx_sha256"],
        "measured_at": datetime.now(UTC).isoformat(timespec="seconds"),
        "texts": len(differences),
        "largest_probability_difference": round(float(max(differences)), 6),
        "decisions_changed": changed,
        "speed": speed,
        "versions": {
            name: importlib.metadata.version(name)
            for name in ("torch", "transformers", "onnx", "onnxruntime", "tokenizers")
        },
    }
    write_json(RESULT / "onnx_check.json", result)
    print(json.dumps(result, indent=2))


def run_package() -> None:
    calibration = ship()
    checked = json.loads((RESULT / "onnx_check.json").read_text(encoding="utf-8"))
    if checked["onnx_sha256"] != calibration["onnx_sha256"] or checked["decisions_changed"]:
        raise SystemExit("Run check first: this model.onnx has not passed it")
    RELEASE.mkdir(parents=True, exist_ok=True)
    for name in PACKAGED:
        shutil.copy(WORK / name, RELEASE / name)
    with zipfile.ZipFile(WORK / ASSET, "w", zipfile.ZIP_DEFLATED, compresslevel=1) as archive:
        for name in PACKAGED:
            archive.write(RELEASE / name, name)
    result = {
        "asset": ASSET,
        "asset_sha256": sha256(WORK / ASSET),
        "asset_bytes": (WORK / ASSET).stat().st_size,
        "files": {name: sha256(RELEASE / name) for name in PACKAGED},
    }
    write_json(RESULT / "release.json", result)
    print(json.dumps(result, indent=2))


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("step", choices=("calibrate", "export", "check", "package"))
    parser.add_argument("--weights", type=Path, help="the released model's folder")
    args = parser.parse_args()
    if args.step in ("calibrate", "export"):
        if not args.weights:
            parser.error(f"{args.step} needs --weights")
        (run_calibrate if args.step == "calibrate" else run_export)(args.weights)
    else:
        (run_check if args.step == "check" else run_package)()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
