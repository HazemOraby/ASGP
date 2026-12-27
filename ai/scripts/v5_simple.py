"""The simple models of the v5 and v6 comparison, and the regex, on the laptop's CPU (ASGP-6).

    python ai/scripts/v5_simple.py [--data v6] [--final]

- ``tfidf-logistic-regression``: word (1-2) and character (3-5) TF-IDF, then logistic regression.
- ``xgboost``: gradient-boosted trees on the 20,000 most useful of the same features, five seeds.
- ``regex``: the rules ASGP had before the classifier, on the raw text.

Trained on that version's training rows with the same class weights as the neural models. Settings
are picked like their learning rate: the best ``mean_tpr`` on development data. Whole texts are
read, so long attacks are not left out here. Results have the format of v5_worker.py, in
ai/data/<v5 or v6>/runs/.
``--final`` scores the locked tests with the kept models, once.
"""

import argparse
import json
import os
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from app.services.injection import InjectionDetector  # noqa: E402
from app.services.normalization import normalize  # noqa: E402
from common import data_folder, load_models, read_jsonl  # noqa: E402
from v5_prepare import check_locked, split_files  # noqa: E402
from v5_worker import average_precision, development  # noqa: E402

THREADS = max(1, (os.cpu_count() or 2) - 2)  # leaves the laptop usable
REGULARIZATION = (0.3, 1.0, 3.0, 10.0)
TREES = ({"max_depth": 6, "learning_rate": 0.3}, {"max_depth": 8, "learning_rate": 0.1})
# All 200,000 features need 15 GB for the trees' histograms, more than the laptop has. The trees get
# the 20,000 that separate the training classes best (chi-squared), in 64 steps each.
TREE_FEATURES = 20_000
FEATURES = 100_000


def load(version: str, prefixes: tuple[str, ...]):
    import numpy as np

    texts, rows = {}, {}
    for split, path in split_files(version).items():
        if split.startswith(prefixes):
            found = read_jsonl(path)
            texts[split] = [r["text"] for r in found]
            rows[split] = {"label": np.asarray([r["label"] for r in found])}
    return texts, rows


def vectorizer():
    from sklearn.feature_extraction.text import TfidfVectorizer
    from sklearn.pipeline import make_union

    shared = {"sublinear_tf": True, "min_df": 3, "max_features": FEATURES, "dtype": "float32"}
    return make_union(
        TfidfVectorizer(ngram_range=(1, 2), **shared),
        TfidfVectorizer(analyzer="char_wb", ngram_range=(3, 5), **shared),
    )


def save(
    runs: Path, model: str, name: str, scores: dict, rows: dict, started: float, **extra
) -> dict:
    import numpy as np

    folder = runs / model / name
    folder.mkdir(parents=True, exist_ok=True)
    np.savez(folder / "scores.npz", **scores)
    record = {
        "job": {"model": model, "name": name, **extra},
        "development": development(scores, rows),
        "validation_auprc": average_precision(rows["validation"]["label"], scores["validation"]),
        "seconds": round(time.perf_counter() - started, 1),
    }
    text = json.dumps(record, indent=1, sort_keys=True) + "\n"
    (folder / "result.json").write_text(text, encoding="utf-8")
    print(
        model, name, f"dev {record['development']['mean_tpr']:.3f}", record["seconds"], flush=True
    )
    return record


def regex_scores(texts: dict) -> dict:
    import numpy as np

    detector = InjectionDetector()
    return {
        split: np.asarray([1.0 if detector.scan_text(t).suspicious else -1.0 for t in part])
        for split, part in texts.items()
    }


def margins(model, features: dict) -> dict:
    if hasattr(model, "decision_function"):
        return {s: model.decision_function(x) for s, x in features.items()}
    return {s: model.predict(x, output_margin=True).astype(float) for s, x in features.items()}


def train(version: str, runs: Path, seeds: int) -> None:
    import joblib
    from sklearn.feature_selection import SelectKBest, chi2
    from sklearn.linear_model import LogisticRegression
    from xgboost import XGBClassifier

    texts, rows = load(version, ("train", "validation", "dev_"))
    started = time.perf_counter()
    raw = {s: t for s, t in texts.items() if s != "train"}
    save(runs, "regex", "as-is", regex_scores(raw), rows, started, kind="score")
    encoder = vectorizer()
    train_x = encoder.fit_transform([normalize(t) for t in texts["train"]]).tocsr()
    features = {
        s: encoder.transform([normalize(t) for t in part]).tocsr() for s, part in raw.items()
    }
    joblib.dump(encoder, runs / "tfidf.joblib")
    y = rows["train"]["label"]
    chosen = SelectKBest(chi2, k=min(TREE_FEATURES, train_x.shape[1])).fit(train_x, y)
    columns = chosen.get_support(indices=True)
    tree_x = train_x[:, columns]
    tree_features = {s: x[:, columns] for s, x in features.items()}
    print(f"features ready after {time.perf_counter() - started:.0f} s", flush=True)

    def linear(c: float, name: str, kind: str) -> dict:
        begun = time.perf_counter()
        model = LogisticRegression(C=c, class_weight="balanced", max_iter=2000).fit(train_x, y)
        kept = save(runs, "tfidf-logistic-regression", name, margins(model, features), rows,
                    begun, kind=kind, C=c)  # fmt: skip
        if kind == "seed":
            joblib.dump((model, None), runs / "tfidf-logistic-regression" / name / "model.joblib")
        return kept

    def trees(setting: dict, seed: int, name: str, kind: str) -> dict:
        begun = time.perf_counter()
        model = XGBClassifier(
            n_estimators=400,
            subsample=0.8,
            colsample_bytree=0.3,
            tree_method="hist",
            max_bin=64,
            scale_pos_weight=float((y == 0).sum() / (y == 1).sum()),
            n_jobs=THREADS,
            random_state=seed,
            **setting,
        ).fit(tree_x, y)
        kept = save(runs, "xgboost", name, margins(model, tree_features), rows, begun,
                    kind=kind, seed=seed, **setting)  # fmt: skip
        if kind == "seed":
            joblib.dump((model, columns), runs / "xgboost" / name / "model.joblib")
        return kept

    def dev(record: dict) -> float:
        return record["development"]["mean_tpr"]

    trials = {c: dev(linear(c, f"tune-{c:g}", "tune")) for c in REGULARIZATION}
    # Logistic regression has no randomness here: one run stands for every seed.
    linear(max(trials, key=trials.get), "seed-1", "seed")
    found = [dev(trees(s, 0, f"tune-{n}", "tune")) for n, s in enumerate(TREES)]
    best = TREES[found.index(max(found))]
    for seed in range(1, seeds + 1):
        trees(best, seed, f"seed-{seed}", "seed")


def final(version: str, runs: Path, trained: str) -> None:
    """The locked tests of ``version``. Models trained on an older version get their own folder."""
    import joblib
    import numpy as np

    check_locked(version)
    own = trained == version
    target = runs if own else data_folder(version) / f"{trained}_runs"
    runs = data_folder(trained) / "runs"
    done = [p for p in target.glob("*/*/final.npz") if p.parts[-3] in ("regex", "xgboost")]
    if done:
        sys.exit("The simple models were already scored on the locked tests.")
    texts, _ = load(version, ("locked_",))
    if own:
        np.savez(target / "regex" / "as-is" / "final.npz", **regex_scores(texts))
    encoder = joblib.load(runs / "tfidf.joblib")
    features = {
        s: encoder.transform([normalize(t) for t in part]).tocsr() for s, part in texts.items()
    }
    for path in sorted(runs.glob("*/seed-*/model.joblib")):
        model, columns = joblib.load(path)
        used = features if columns is None else {s: x[:, columns] for s, x in features.items()}
        folder = target / path.parent.relative_to(runs)
        folder.mkdir(parents=True, exist_ok=True)
        np.savez(folder / "final.npz", **margins(model, used))


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--final", action="store_true", help="score the locked tests, once")
    parser.add_argument("--data", choices=("v5", "v6"), default="v5")
    parser.add_argument("--trained", choices=("v5", "v6"), help="for --final: other models")
    args = parser.parse_args()
    runs = data_folder(args.data) / "runs"
    runs.mkdir(parents=True, exist_ok=True)
    if args.final:
        final(args.data, runs, args.trained or args.data)
    else:
        train(args.data, runs, load_models(args.data)["seeds"])
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
