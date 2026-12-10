"""Calibrate the trained classifier and choose its thresholds (ASGP-6, guide step 2.4).

    python ai/scripts/calibrate.py [--seed N]

1. Temperature scaling on the chosen seed's validation logits: ``T`` minimises the negative
   log-likelihood (``scipy.optimize.minimize_scalar``). The calibrated score is
   ``p = softmax(logits / T)[1]``.
2. Two thresholds on ``p``, both chosen on validation:
   - ``t_block``: the lowest score where the validation FPR is at most 0.5%;
   - ``t_review``: the lowest score where the validation FPR is at most 2%.
3. ``ai/results/calibration.json``: the model's sha256, ``T``, both thresholds and the
   validation TPR and FPR at each. This file ships with the model.
4. ``--min-words N`` records the shortest text the backend sends the model (16 when absent). It
   is a decision, not a fit: the retrained model, which learned short text, uses 1
   (ai/README.md). On text under 16 words the classifier only adds findings
   (``DEMOTE_MIN_WORDS`` in backend/app/services/injection.py).

The seed defaults to ``chosen_seed`` in ai/results/train/summary.json (best validation AUPRC).
Only the validation split is read.
"""

import argparse
import hashlib
import json
import sys
from datetime import UTC, datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import metrics  # noqa: E402
from common import RESULTS, SPLITS, read_jsonl  # noqa: E402
from train import BASE, BASE_REVISION, OUT  # noqa: E402

BLOCK_FPR, REVIEW_FPR = 0.005, 0.02


def probabilities(np, logits, temperature: float):
    scaled = np.asarray(logits, dtype=np.float64) / temperature
    scaled -= scaled.max(axis=1, keepdims=True)
    exp = np.exp(scaled)
    return exp / exp.sum(axis=1, keepdims=True)


def fit_temperature(np, logits, labels) -> float:
    from scipy.optimize import minimize_scalar

    labels = np.asarray(labels)

    def nll(t: float) -> float:
        p = probabilities(np, logits, t)[np.arange(len(labels)), labels]
        return float(-np.log(np.clip(p, 1e-12, 1.0)).mean())

    return float(minimize_scalar(nll, bounds=(0.05, 20.0), method="bounded").x)


def expected_calibration_error(np, scores, labels, bins: int = 15) -> float:
    scores, labels = np.asarray(scores), np.asarray(labels)
    edges = np.linspace(0, 1, bins + 1)
    error = 0.0
    for low, high in zip(edges[:-1], edges[1:], strict=True):
        inside = (scores > low) & (scores <= high)
        if inside.any():
            error += inside.mean() * abs(scores[inside].mean() - labels[inside].mean())
    return float(error)


def threshold_at(labels, scores, max_fpr: float, sources) -> dict:
    _, threshold = metrics.tpr_at_fpr(labels, scores, max_fpr)
    return metrics.rates(labels, scores, sources, threshold)


def calibrate(np, logits, labels, sources) -> dict:
    temperature = fit_temperature(np, logits, labels)
    raw = probabilities(np, logits, 1.0)[:, 1]
    p = probabilities(np, logits, temperature)[:, 1]
    block = threshold_at(labels, p.tolist(), BLOCK_FPR, sources)
    review = threshold_at(labels, p.tolist(), REVIEW_FPR, sources)
    return {
        "temperature": round(temperature, 6),
        "t_block": block["threshold"],
        "t_review": review["threshold"],
        "validation_fpr_at": {"t_block": block["fpr_benign"], "t_review": review["fpr_benign"]},
        "validation_tpr_at": {"t_block": block["tpr"], "t_review": review["tpr"]},
        "validation_hard_benign_fpr_at": {
            "t_block": block["fpr_hard_benign"],
            "t_review": review["fpr_hard_benign"],
        },
        "targets": {"t_block": f"FPR <= {BLOCK_FPR}", "t_review": f"FPR <= {REVIEW_FPR}"},
        "ece": {
            "before": round(expected_calibration_error(np, raw, labels), 4),
            "after": round(expected_calibration_error(np, p, labels), 4),
        },
    }


def sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for block in iter(lambda: handle.read(1 << 20), b""):
            digest.update(block)
    return digest.hexdigest()


def main() -> int:
    import numpy as np

    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--seed", type=int, help="default: chosen_seed in the training summary")
    parser.add_argument(
        "--min-words",
        type=int,
        help="the shortest text the backend sends this model (default: the backend's 16)",
    )
    args = parser.parse_args()
    seed = args.seed
    if seed is None:
        summary = json.loads((RESULTS / "train" / "summary.json").read_text(encoding="utf-8"))
        seed = summary["chosen_seed"]
    model = OUT / f"seed-{seed}"
    logits = np.load(model / "validation_logits.npy")
    rows = read_jsonl(SPLITS / "validation.jsonl")
    if len(rows) != len(logits):
        raise ValueError(f"{len(logits)} logits for {len(rows)} validation rows: retrain")
    labels = [r["label"] for r in rows]
    result = {
        "model": f"{BASE} fine-tuned, seed {seed}",
        "base_revision": BASE_REVISION,
        "model_sha256": sha256(model / "model.safetensors"),
        "seed": seed,
        "git_commit": metrics.git_commit(),
        "measured_at": datetime.now(UTC).isoformat(timespec="seconds"),
        "validation_rows": len(rows),
        **calibrate(np, logits, labels, [r["source"] for r in rows]),
    }
    if args.min_words is not None:
        if args.min_words < 1:
            parser.error("--min-words must be at least 1")
        result["min_words"] = args.min_words
    path = RESULTS / "calibration.json"
    path.write_text(json.dumps(result, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    print(json.dumps(result, indent=2, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
