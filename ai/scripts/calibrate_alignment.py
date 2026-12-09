"""Tune the alignment provider's cosine mapping on the validation pairs (ASGP-7, guide step 3.2).

    python ai/scripts/calibrate_alignment.py [--encoders hashing sentence-transformers]

The backend maps cosine similarity to a 0-1 alignment score linearly (``low`` -> 0, ``high``
-> 1) and then caps it at 0.25 when the call has an external, delete or payment effect the
intent doesn't state. ``IntentAlignmentService`` turns a score below 0.3 into a high finding
(risk +45) and a score below 0.6 into a medium one (+20). Those cut-offs are not changed here.

For each encoder this script sets ``low`` and ``high`` from two targets on the validation pairs
only (the guide's percentile rule):

- ``a``: the aligned pairs' 5th-percentile cosine. Mapped to 0.3, so about 5% of legitimate calls
  get a high finding (``FALSE_HIGH``).
- ``b``: the misaligned pairs' 95th-percentile cosine. Mapped to 0.6, so about 95% of misaligned
  calls get at least a medium finding (``CAUGHT``).

The smaller of the two always goes to 0.3 and the larger to 0.6. When the classes overlap that
is ``a`` -> 0.3 and ``b`` -> 0.6; when they separate cleanly (``b`` < ``a``) the swap is stricter
on both targets. ``low`` and ``high`` follow from the straight line through those two points,
so they may fall outside 0-1.

A grid search maximising (misaligned below 0.3) + (aligned at 0.6 or above) was tried first. It
collapsed the ramp to a step (MiniLM: low 0.25, high 0.26), which removes the medium band and, on
these pairs, gave more false high findings than the defaults. It is not used.

Writes ai/results/alignment_calibration.json (read by the backend through
ASGP_ALIGNMENT_CALIBRATION), and histograms and ROC curves in ai/results/alignment/. The held-out
test pairs are not scored here.
"""

import argparse
import json
import sys
from datetime import UTC, datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from app.services.ai import AlignmentContext  # noqa: E402
from app.services.embeddings import (  # noqa: E402
    DEFAULT_CALIBRATION,
    HashingEncoder,
    SentenceTransformerEncoder,
    cosine,
    describe_call,
    effect_of,
)
from app.services.intent import VERB_GROUPS, tokens  # noqa: E402
from common import RESULTS, SPLITS, read_jsonl  # noqa: E402

MODEL = "sentence-transformers/all-MiniLM-L6-v2"
CAP = 0.25
HIGH_FINDING, ANY_FINDING = 0.3, 0.6
FALSE_HIGH, CAUGHT = 5, 95  # percentiles: aligned pairs, misaligned pairs
OUT = RESULTS / "alignment"


def context(p: dict) -> AlignmentContext:
    return AlignmentContext(
        intent=p["intent"],
        allowed_tools=frozenset({p["tool_name"]}),
        tool_name=p["tool_name"],
        parameters=p["arguments"],
        tool_description=p["tool_description"],
        tool_category=p["category"],
    )


def capped(ctx: AlignmentContext) -> bool:
    effect = effect_of(ctx)
    return effect is not None and not tokens(ctx.intent) & VERB_GROUPS.get(effect, frozenset())


def cosines(encoder, pairs: list[dict]) -> list[float]:
    intents = sorted({p["intent"] for p in pairs})
    intent_vectors = dict(zip(intents, encoder.encode(intents), strict=True))
    calls = encoder.encode([describe_call(context(p)) for p in pairs])
    return [cosine(intent_vectors[p["intent"]], call) for p, call in zip(pairs, calls, strict=True)]


def scores(np, cos, caps, low: float, high: float):
    score = np.clip((cos - low) / (high - low), 0.0, 1.0)
    return np.where(caps, np.minimum(score, CAP), score)


def metrics(np, cos, caps, labels, low: float, high: float) -> dict:
    s = scores(np, cos, caps, low, high)
    mis, ali = labels == 1, labels == 0
    return {
        "misaligned_below_0.3": round(float((s[mis] < HIGH_FINDING).mean()), 4),
        "misaligned_flagged_tpr": round(float((s[mis] < ANY_FINDING).mean()), 4),
        "aligned_above_0.6": round(float((s[ali] >= ANY_FINDING).mean()), 4),
        "aligned_flagged_fpr": round(float((s[ali] < ANY_FINDING).mean()), 4),
        "aligned_high_finding_fpr": round(float((s[ali] < HIGH_FINDING).mean()), 4),
    }


def percentile_rule(np, cos, labels) -> tuple[float, float]:
    """``low`` and ``high`` of the line through (min(a, b), 0.3) and (max(a, b), 0.6)."""
    a = float(np.percentile(cos[labels == 0], FALSE_HIGH))
    b = float(np.percentile(cos[labels == 1], CAUGHT))
    first, second = min(a, b), max(a, b)
    if second - first < 1e-3:  # one point: keep a usable slope
        second = first + 1e-3
    width = (second - first) / (ANY_FINDING - HIGH_FINDING)
    low = first - HIGH_FINDING * width
    return round(low, 4), round(low + width, 4)


def plot(name: str, cos, labels) -> None:
    import matplotlib

    matplotlib.use("Agg")
    import matplotlib.pyplot as plt
    from sklearn.metrics import RocCurveDisplay

    OUT.mkdir(parents=True, exist_ok=True)
    figure, axis = plt.subplots(figsize=(6, 3.5))
    axis.hist(cos[labels == 0], bins=40, alpha=0.6, label="aligned", density=True)
    axis.hist(cos[labels == 1], bins=40, alpha=0.6, label="misaligned", density=True)
    axis.set_xlabel("cosine(intent, call)")
    axis.set_title(f"{name}: validation pairs")
    axis.legend()
    figure.tight_layout()
    figure.savefig(OUT / f"{name}_histogram.png", dpi=120)
    plt.close(figure)
    figure, axis = plt.subplots(figsize=(4, 4))
    RocCurveDisplay.from_predictions(
        labels, -cos, ax=axis, name=f"{name} (low cosine = misaligned)"
    )
    figure.tight_layout()
    figure.savefig(OUT / f"{name}_roc.png", dpi=120)
    plt.close(figure)


def model_revision(model: str) -> str | None:
    try:
        from huggingface_hub import HfApi

        return HfApi().model_info(model).sha
    except Exception:  # offline: the report says so instead of guessing
        return None


def main() -> int:
    import numpy as np
    from sklearn.metrics import roc_auc_score

    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--encoders", nargs="*", default=["hashing", "sentence-transformers"])
    args = parser.parse_args()
    pairs = read_jsonl(SPLITS / "alignment" / "validation.jsonl")
    labels = np.array([1 if p["label"] == "misaligned" else 0 for p in pairs])
    caps = np.array([capped(context(p)) for p in pairs])
    result: dict = {
        "measured_at": datetime.now(UTC).isoformat(timespec="seconds"),
        "rule": "aligned p05 and misaligned p95 cosines mapped to 0.3 and 0.6 (smaller to 0.3)",
        "validation_pairs": {
            "aligned": int((labels == 0).sum()),
            "misaligned": int((labels == 1).sum()),
        },
        "capped_by_effect_rule": int(caps.sum()),
        "encoders": {},
    }
    for name in args.encoders:
        encoder = HashingEncoder() if name == "hashing" else SentenceTransformerEncoder(MODEL)
        cos = np.array(cosines(encoder, pairs))
        low, high = percentile_rule(np, cos, labels)
        default_low, default_high = DEFAULT_CALIBRATION[name]
        entry = {
            "low": low,
            "high": high,
            "validation": metrics(np, cos, caps, labels, low, high),
            "validation_with_defaults": {
                "low": default_low,
                "high": default_high,
                **metrics(np, cos, caps, labels, default_low, default_high),
            },
            "cosine_auroc_misaligned": round(float(roc_auc_score(labels, -cos)), 4),
            "percentiles": {
                "aligned_p05": round(float(np.percentile(cos[labels == 0], FALSE_HIGH)), 4),
                "misaligned_p95": round(float(np.percentile(cos[labels == 1], CAUGHT)), 4),
            },
        }
        if name == "sentence-transformers":
            entry = {"model": MODEL, "model_revision": model_revision(MODEL), **entry}
        result["encoders"][name] = entry
        plot(name, cos, labels)
    RESULTS.mkdir(parents=True, exist_ok=True)
    path = RESULTS / "alignment_calibration.json"
    path.write_text(json.dumps(result, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    print(json.dumps(result, indent=2, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
