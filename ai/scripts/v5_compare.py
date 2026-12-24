"""One table for every model of the v5 comparison (ASGP-6): ai/results/v5/comparison.json.

    python ai/scripts/v5_compare.py [--final]

Reads the scores the runs saved (ai/data/v5/runs/), not the models. Every number is the mean and
the spread over a model's seeds. Two views, because they answer different questions:

- ``at_1_percent``: every model at the same false-positive rate, 1% of the benign text of these
  sets. This compares the models themselves.
- ``as_shipped``: the threshold that flags 1% of the *validation* benign text, applied to the other
  sets. This is what a user would get, so its false-positive rate can differ from 1%.

Without ``--final`` it covers validation and the development sets (v4's ten spent test sets). With
it, the locked tests, after their single run.
"""

import argparse
import json
import statistics
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from build_v5 import OUT, RESULTS, write_json  # noqa: E402
from common import load_config  # noqa: E402
from v5_worker import average_precision, balanced_threshold  # noqa: E402

KINDS = {"seed": "v5 data", "score": "as released", "v4data": "v4 data only"}


def spread(values: list[float]) -> dict:
    return {
        "mean": round(statistics.mean(values), 4),
        "std": round(statistics.stdev(values), 4) if len(values) > 1 else 0.0,
    }


def rates(scores: dict, labels: dict, threshold: float) -> dict:
    """Per set: the share of attacks caught (tpr) and of benign text flagged (fpr)."""
    out = {}
    for name, margins in scores.items():
        flagged, y = margins >= threshold, labels[name]
        if (y == 1).any():
            out[f"{name}/tpr"] = float(flagged[y == 1].mean())
        if (y == 0).any():
            out[f"{name}/fpr"] = float(flagged[y == 0].mean())
    for what in ("tpr", "fpr"):  # each set counts the same
        out[f"mean/{what}"] = statistics.mean(v for k, v in out.items() if k.endswith(what))
    return out


def one_run(scores: dict, validation, labels: dict) -> dict:
    y = labels["validation"]
    benign = [s[labels[n] == 0] for n, s in scores.items() if (labels[n] == 0).any()]
    shipped = balanced_threshold([validation[y == 0]])
    return {
        "validation": {
            "auprc": average_precision(y, validation),
            "tpr_at_1_percent": float((validation[y == 1] >= shipped).mean()),
        },
        "at_1_percent": rates(scores, labels, balanced_threshold(benign)),
        "as_shipped": rates(scores, labels, shipped),
    }


def compare(runs: Path, rows: Path, models: list[str], final: bool) -> dict:
    import numpy as np

    prefix = "locked_" if final else "dev_"
    labels = {p.stem: np.load(p)["label"] for p in sorted(rows.glob("*.npz"))}
    table = {}
    for model in models:
        groups: dict[str, list] = {}
        for path in sorted((runs / model).glob("*/result.json")):
            job = json.loads(path.read_text(encoding="utf-8"))["job"]
            if job["kind"] not in KINDS:
                continue
            kept = np.load(path.parent / "scores.npz")
            tested = path.parent / "final.npz"
            if final and not tested.exists():
                sys.exit(f"{model}/{path.parent.name} has no scores on the locked tests")
            source = np.load(tested) if final else kept
            scores = {n: source[n] for n in source.files if n.startswith(prefix)}
            groups.setdefault(job["kind"], []).append(one_run(scores, kept["validation"], labels))
        for kind, found in groups.items():
            table[f"{model} ({KINDS[kind]})"] = {"runs": len(found)} | {
                view: {k: spread([f[view][k] for f in found]) for k in found[0][view]}
                for view in found[0]
            }
    return table


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--final", action="store_true", help="the locked tests")
    args = parser.parse_args()
    config = load_config("models_v5.yaml")
    table = compare(OUT / "runs", OUT / "tokens" / "rows", list(config["models"]), args.final)
    if not table:
        sys.exit("no finished runs yet")
    write_json(RESULTS / "v5" / ("final.json" if args.final else "comparison.json"), table)
    print(f"{'model':52}{'runs':>5}{'TPR at 1% FPR':>18}{'as shipped: TPR':>18}{'FPR':>8}")
    best = sorted(table.items(), key=lambda i: -i[1]["at_1_percent"]["mean/tpr"]["mean"])
    for name, r in best:
        equal, shipped = r["at_1_percent"]["mean/tpr"], r["as_shipped"]
        print(f"{name:52}{r['runs']:>5}{equal['mean']:>11.1%} ±{equal['std']:>5.1%}"
              f"{shipped["mean/tpr"]["mean"]:>18.1%}{shipped["mean/fpr"]["mean"]:>8.1%}")  # noqa: E501  # fmt: skip
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
