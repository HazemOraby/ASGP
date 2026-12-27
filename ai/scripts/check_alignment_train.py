"""Look for shortcuts in the pairs that train the alignment model (ASGP-7, DECISIONS.md 16).

    python ai/scripts/check_alignment_train.py

A model should have to compare the request with the call. A simple word model is trained on the
request alone and on the call alone: where it still tells bad pairs from fitting ones, the pairs
hold a shortcut. AUROC 0.5 is guessing, 1.0 is a complete give-away. It also counts the requests
that two of the sets share. Writes ai/results/alignment_v2/train_check.json (numbers only).
"""

import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from alignment_score import texts  # noqa: E402
from common import AI, RESULTS, read_jsonl  # noqa: E402

DATA = AI / "data" / "alignment"
REPORT = RESULTS / "alignment_v2" / "train_check.json"
SETS = ("train", "valid", "test_calls", "test", "reserve")


def shortcuts(train: list[dict], valid: list[dict]) -> dict:
    import numpy as np
    from sklearn.feature_extraction.text import TfidfVectorizer
    from sklearn.linear_model import LogisticRegression
    from sklearn.metrics import roc_auc_score

    labels = np.array([p["label"] for p in valid])
    kinds = np.array([p.get("kind", p["source"]) for p in valid])
    result = {}
    for part, known, new in zip(("request", "call"), texts(train), texts(valid), strict=True):
        words = TfidfVectorizer(ngram_range=(1, 2), min_df=3, sublinear_tf=True)
        model = LogisticRegression(max_iter=300)
        model.fit(words.fit_transform(known), [p["label"] for p in train])
        scores = model.decision_function(words.transform(new))
        rows = {"all": np.ones(len(valid), dtype=bool)} | {
            k: kinds == k for k in sorted(set(kinds))
        }
        result[part] = {
            str(k): round(float(roc_auc_score(labels[m], scores[m])), 3)
            for k, m in rows.items()
            if m.sum() >= 50
        }
    return result


def main() -> int:
    sets = {name: read_jsonl(DATA / f"{name}.jsonl") for name in SETS}
    asked = {name: {p["intent"].casefold() for p in rows} for name, rows in sets.items()}
    shared = {
        f"{a} and {b}": len(asked[a] & asked[b])
        for a in ("train", "valid")
        for b in SETS[1:]
        if a != b
    }
    report = {"only_one_text_auroc": shortcuts(sets["train"], sets["valid"]), "shared": shared}
    REPORT.write_text(json.dumps(report, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    print(json.dumps(report, indent=1))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
