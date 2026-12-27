"""One table for every model of a comparison (ASGP-6): ai/results/<v5 or v6>/comparison.json.

    python ai/scripts/v5_compare.py [--data v6] [--final]

Reads the scores the runs saved (ai/data/<v5 or v6>/runs/), not the models. Every number is
the mean and the spread over a model's seeds. Two views, because they answer different questions:

- ``at_1_percent``: every model at the same false-positive rate, 1% of the benign text of these
  sets. This compares the models themselves.
- ``as_shipped``: the threshold that flags 1% of the *validation* benign text, applied to the other
  sets. This is what a user would get, so its false-positive rate can differ from 1%.

``--data v6`` also writes ``v5_models.json``: the models trained on v5, on v6's development sets.
Those sets are v4's and v5's spent tests, so the scores exist already and nothing is run again.

Without ``--final`` it covers validation and the development sets (spent tests of older versions).
With it, the locked tests, after their single run. v6's rule, written before any of its scores
existed: ``known_sources`` (it resembles the training data) and ``requests_to_ai`` (whether those
texts are attacks is not settled) are shown per set and are in no mean and in no 1% threshold.
Beside the main score, v6's final table has two more (asked for by the owner after the main scores
were seen; neither chooses a model): ``split`` is known_sources alone, the rows that were held out
of the training datasets, and ``split_and_unseen`` is that set and the eleven unseen ones, each
counted the same. Both have their own threshold: 1% of the benign text of their sets.
``--data v6 --final`` also writes ``final_checks.json``: other false-positive limits, the result
without claim_set (made by the makers of two compared models), 95% ranges, and each ready-made
model before and after training on v6.

The models of models_v6_more.yaml joined v6 later, or were trained again; their runs are in
ai/data/v6/more/runs. They replace an older run of the same model and carry a ``note``.
"""

import argparse
import json
import statistics
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from build_v5 import RESULTS, write_json  # noqa: E402
from common import data_folder, load_config, load_models  # noqa: E402
from v5_worker import average_precision, balanced_threshold  # noqa: E402

APART = {"v6": ("locked_known_sources", "locked_requests_to_ai")}  # in no main score
SPLIT = "locked_known_sources"
LIMITS = (0.002, 0.005, 0.01, 0.02, 0.03, 0.05)
AGAIN = {"fine_tune": "trained again", "as_released": "scored again"}  # after a repair
KINDS = {"seed": "{} data", "score": "as released", "v4data": "v4 data only"}


def runs_of(runs: Path, model: str) -> Path:
    """A model's runs; later ones (ai/data/v6/more/) count instead of the first."""
    later = runs.parent / "more" / "runs" / model
    return later if later.is_dir() else runs / model


def v6_models(runs: Path) -> tuple[list[str], dict[str, str]]:
    """Every model of v6 that has runs to compare, and a note for those that came later."""
    first, more = list(load_models("v6")["models"]), load_config("models_v6_more.yaml")
    notes = dict.fromkeys(more["models"], "added later")
    notes |= {m: AGAIN[load_models("v6")["models"][m]["group"]] for m in more["again"]}
    notes = {m: note for m, note in notes.items() if (runs.parent / "more" / "runs" / m).is_dir()}
    return first + [m for m in notes if m not in first], notes


def spread(values: list[float]) -> dict:
    return {
        "mean": round(statistics.mean(values), 4),
        "std": round(statistics.stdev(values), 4) if len(values) > 1 else 0.0,
    }


def rates(scores: dict, labels: dict, threshold: float, apart: tuple = ()) -> dict:
    """Per set: the share of attacks caught (tpr) and of benign text flagged (fpr)."""
    out = {}
    for name, margins in scores.items():
        flagged, y = margins >= threshold, labels[name]
        if (y == 1).any():
            out[f"{name}/tpr"] = float(flagged[y == 1].mean())
        if (y == 0).any():
            out[f"{name}/fpr"] = float(flagged[y == 0].mean())
    for what in ("tpr", "fpr"):  # each set counts the same
        out[f"mean/{what}"] = statistics.mean(
            v for k, v in out.items() if k.endswith(what) and k.split("/")[0] not in apart
        )
    return out


def benign_of(scores: dict, labels: dict, apart: tuple = ()) -> list:
    return [
        s[labels[n] == 0] for n, s in scores.items() if n not in apart and (labels[n] == 0).any()
    ]


def one_run(scores: dict, validation, labels: dict, apart: tuple = ()) -> dict:
    y = labels["validation"]
    benign = benign_of(scores, labels, apart)
    shipped = balanced_threshold([validation[y == 0]])
    views = {"split_scores": split_views(scores, labels)} if SPLIT in scores else {}
    return views | {
        "validation": {
            "auprc": average_precision(y, validation),
            "tpr_at_1_percent": float((validation[y == 1] >= shipped).mean()),
        },
        "at_1_percent": rates(scores, labels, balanced_threshold(benign), apart),
        "as_shipped": rates(scores, labels, shipped, apart),
    }


def split_views(scores: dict, labels: dict) -> dict:
    """TPR at 1% FPR on the held-out rows of the training datasets, and on them with the unseen."""
    every = {n: s for n, s in scores.items() if n != "locked_requests_to_ai"}
    out = {}
    for name, sets in (("split", {SPLIT: scores[SPLIT]}), ("split_and_unseen", every)):
        limit = balanced_threshold(benign_of(sets, labels))
        out[name] = rates(sets, labels, limit)["mean/tpr"]
    return out


def summary(found: list[dict]) -> dict:
    return {"runs": len(found)} | {
        view: {k: spread([f[view][k] for f in found]) for k in found[0][view]} for view in found[0]
    }


def compare(runs: Path, rows: Path, models: list[str], final: bool, version: str = "v5") -> dict:
    import numpy as np

    prefix = "locked_" if final else "dev_"
    apart = APART.get(version, ()) if final else ()
    labels = {p.stem: np.load(p)["label"] for p in sorted(rows.glob("*.npz"))}
    table = {}
    for model in models:
        groups: dict[str, list] = {}
        for path in sorted(runs_of(runs, model).glob("*/result.json")):
            job = json.loads(path.read_text(encoding="utf-8"))["job"]
            if job["kind"] not in KINDS:
                continue
            kept = np.load(path.parent / "scores.npz")
            tested = path.parent / "final.npz"
            if final and not tested.exists():
                sys.exit(f"{model}/{path.parent.name} has no scores on the locked tests")
            source = np.load(tested) if final else kept
            scores = {n: source[n] for n in source.files if n.startswith(prefix)}
            groups.setdefault(job["kind"], []).append(
                one_run(scores, kept["validation"], labels, apart)
            )
        for kind, found in groups.items():
            table[f"{model} ({KINDS[kind].format(version)})"] = summary(found)
    return table


def older_models(old: Path, new: Path, models: list[str]) -> dict:
    """The v5-trained models on v6's development sets, from the scores v5's runs saved."""
    import numpy as np

    rows, before = new / "tokens" / "rows", old / "tokens" / "rows"
    labels = {p.stem: np.load(p)["label"] for p in sorted(rows.glob("dev_*.npz"))}
    source = {n: n.replace("dev_v5_", "locked_") for n in labels}
    for name, y in labels.items():
        if not np.array_equal(y, np.load(before / f"{source[name]}.npz")["label"]):
            sys.exit(f"{name} is not the set the v5 models were scored on")
    labels["validation"] = np.load(before / "validation.npz")["label"]
    table = {}
    for model in models:
        found = []
        for path in sorted((old / "runs" / model).glob("seed-*/final.npz")):
            kept, tested = np.load(path.parent / "scores.npz"), np.load(path)
            scores = {
                n: (tested if s.startswith("locked_") else kept)[s] for n, s in source.items()
            }
            found.append(one_run(scores, kept["validation"], labels))
        if found:
            table[f"{model} (v5 data)"] = summary(found)
    return table


def older_final(old: Path, new: Path) -> dict:
    """The v5-trained models on v6's locked tests. Their thresholds come from v5's validation."""
    import numpy as np

    labels = {p.stem: np.load(p)["label"] for p in (new / "tokens" / "rows").glob("locked_*.npz")}
    labels["validation"] = np.load(old / "tokens" / "rows" / "validation.npz")["label"]
    groups: dict[str, list] = {}
    for path in sorted((new / "v5_runs").glob("*/seed-*/final.npz")):
        model, name = path.parts[-3:-1]
        kept, tested = np.load(old / "runs" / model / name / "scores.npz"), np.load(path)
        scores = {n: tested[n] for n in sorted(tested.files)}
        groups.setdefault(model, []).append(
            one_run(scores, kept["validation"], labels, APART["v6"])
        )
    return {f"{model} (v5 data)": summary(found) for model, found in groups.items()}


def final_checks(data: Path, models: list[str], draws: int = 200) -> dict:
    """How sure is the order of v6's final table? Made after the scores were seen: it explains the
    table and changes no score. The 95% ranges redraw the texts of every set and the seeds."""
    import numpy as np

    rows, apart = data / "tokens" / "rows", APART["v6"]
    labels = {p.stem: np.load(p)["label"] for p in sorted(rows.glob("locked_*.npz"))}
    main = [n for n in labels if n not in apart]
    without = [n for n in main if n != "locked_claim_set"]

    def caught(run: dict, sets: list, limit: float, drawn: dict | None = None) -> float:
        s = {n: run[n][drawn[n]] if drawn else run[n] for n in sets}
        threshold = balanced_threshold(benign_of(s, labels), limit)  # drawn rows keep their class
        found = [(s[n][labels[n] == 1] >= threshold).mean() for n in sets if labels[n].any()]
        return float(np.mean(found))

    runs: dict[str, list] = {}
    for model in models:
        for kind, folder in (("seed", "seed-*"), ("score", "as-is")):
            paths = sorted(runs_of(data / "runs", model).glob(f"{folder}/final.npz"))
            if paths:
                loaded = [{n: f[n] for n in main} for f in map(np.load, paths)]
                runs[f"{model} ({KINDS[kind].format('v6')})"] = loaded
    rng = np.random.default_rng(0)
    values: dict[str, list] = {name: [] for name in runs}
    for _ in range(draws):  # the same texts for every model, so differences are paired
        drawn = {}
        for n in main:
            drawn[n] = np.arange(len(labels[n]))
            for c in (0, 1):
                place = np.flatnonzero(labels[n] == c)
                drawn[n][place] = rng.choice(place, len(place))
        for name, seeds in runs.items():
            picked = rng.integers(0, len(seeds), len(seeds))
            values[name].append(np.mean([caught(seeds[i], main, 0.01, drawn) for i in picked]))
    first = max(runs, key=lambda name: np.mean([caught(s, main, 0.01) for s in runs[name]]))

    def middle(v) -> list[float]:
        return [round(float(x), 4) for x in np.percentile(v, [2.5, 97.5])]

    # The same ready-made model before and after training on v6, on the same drawn texts.
    pairs = {n: n.replace("-fine-tuned (v6 data)", " (as released)") for n in runs}
    pairs = {n: before for n, before in pairs.items() if before != n and before in runs}
    return {
        "best": first,
        "draws": draws,
        "trained_minus_released_95": {
            n.split("-fine-tuned")[0]: middle(np.subtract(values[n], values[before]))
            for n, before in pairs.items()
        },
        "models": {
            name: {
                "tpr_at_fpr": {
                    str(q): round(float(np.mean([caught(s, main, q) for s in seeds])), 4)
                    for q in LIMITS
                },
                "without_claim_set": round(
                    float(np.mean([caught(s, without, 0.01) for s in seeds])), 4
                ),
                "range_95": middle(values[name]),
                "best_minus_this_95": middle(np.subtract(values[first], values[name])),
            }
            for name, seeds in runs.items()
        },
    }


def show(table: dict) -> None:
    print(f"{'model':52}{'runs':>5}{'TPR at 1% FPR':>18}{'as shipped: TPR':>18}{'FPR':>8}")
    best = sorted(table.items(), key=lambda i: -i[1]["at_1_percent"]["mean/tpr"]["mean"])
    for name, r in best:
        equal, shipped = r["at_1_percent"]["mean/tpr"], r["as_shipped"]
        print(f"{name:52}{r['runs']:>5}{equal['mean']:>11.1%} ±{equal['std']:>5.1%}"
              f"{shipped["mean/tpr"]["mean"]:>18.1%}{shipped["mean/fpr"]["mean"]:>8.1%}")  # noqa: E501  # fmt: skip


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--final", action="store_true", help="the locked tests")
    parser.add_argument("--data", choices=("v5", "v6"), default="v5")
    args = parser.parse_args()
    data, notes = data_folder(args.data), {}
    models = list(load_models(args.data)["models"])
    if args.data == "v6":
        models, notes = v6_models(data / "runs")
    table = compare(data / "runs", data / "tokens" / "rows", models, args.final, args.data)
    if not table:
        sys.exit("no finished runs yet")
    for name, result in table.items():
        if note := notes.get(name.split(" (")[0]):
            result["note"] = note
    write_json(RESULTS / args.data / ("final.json" if args.final else "comparison.json"), table)
    show(table)
    if args.data == "v6" and not args.final:
        older = older_models(data_folder("v5"), data, models)
        write_json(RESULTS / "v6" / "v5_models.json", older)
        print("\nThe models trained on v5, on the same sets")
        show(older)
    if args.data == "v6" and args.final and (older := older_final(data_folder("v5"), data)):
        write_json(RESULTS / "v6" / "v5_models_final.json", older)
        print("\nThe models trained on v5, on the same locked tests")
        show(older)
        write_json(RESULTS / "v6" / "final_checks.json", final_checks(data, models))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
