"""Remove duplicates and train/test leakage: ai/data/unified/dedup.jsonl, ai/results/dedup.json.

    python ai/scripts/dedup.py

Texts are compared after ``normalize()``, lower-cased with whitespace collapsed.

1. Exact duplicates. In the pool one copy is kept (the lowest id); when the copies disagree on
   the label all of them are dropped (``label_conflict``). In a locked test set one copy is kept.
2. Leakage. A pool row equal to, or a near duplicate of, any test row is removed from the pool.
   Test rows are never removed for leakage.
3. Near duplicates in the pool: MinHash (128 permutations, word 5-gram shingles), Jaccard >= 0.8
   by the MinHash estimate. A near twin with the same label is dropped. A near twin with the other
   label is kept: it is usually the same document with and without an injection (BIPIA-GPT is
   built that way), the clearest example of what an injection adds. Such twins get one ``group``,
   and split.py keeps a group in one split. Every other row is its own group.
4. Shortcut check on what remains of the pool: a logistic regression on ``source`` alone and on
   text length alone. A 5-fold AUROC above 0.8 means a model could learn the label from that
   column instead of the text; it is reported (``shortcut``) and must be balanced before training.
"""

import hashlib
import json
import math
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from app.services.normalization import normalize  # noqa: E402
from common import RESULTS, UNIFIED, load_config, read_jsonl, write_jsonl  # noqa: E402

NUM_PERM = 128
THRESHOLD = 0.8
SHINGLE = 5


def canonical(text: str) -> str:
    return " ".join(normalize(text).lower().split())


def exact_key(text: str) -> str:
    return hashlib.sha256(canonical(text).encode("utf-8")).hexdigest()


def shingles(text: str) -> list[bytes]:
    words = canonical(text).split()
    if len(words) <= SHINGLE:
        return [" ".join(words).encode("utf-8")]
    return [
        " ".join(words[i : i + SHINGLE]).encode("utf-8") for i in range(len(words) - SHINGLE + 1)
    ]


def minhash(text: str, seed: int):
    from datasketch import MinHash

    signature = MinHash(num_perm=NUM_PERM, seed=seed)
    signature.update_batch(shingles(text))
    return signature


def exact_pass(rows: list[dict]) -> tuple[list[dict], dict[str, int], set[str]]:
    """Drop exact duplicates; returns the kept rows, removals per reason and the test keys."""
    removed = {"exact_duplicate": 0, "label_conflict": 0, "leak_exact": 0}
    test_keys: set[str] = set()
    seen_test: set[tuple[str, str]] = set()
    kept_test = []
    for r in rows:
        if r["split"] != "test":
            continue
        key = exact_key(r["text"])
        if (r["set"], key) in seen_test:
            removed["exact_duplicate"] += 1
            r["_removed"] = "exact_duplicate"
            continue
        seen_test.add((r["set"], key))
        test_keys.add(key)
        kept_test.append(r)
    groups: dict[str, list[dict]] = {}
    for r in rows:
        if r["split"] == "pool":
            groups.setdefault(exact_key(r["text"]), []).append(r)
    kept_pool = []
    for key, group in groups.items():
        if key in test_keys:
            for r in group:
                r["_removed"] = "leak_exact"
            removed["leak_exact"] += len(group)
            continue
        if len({r["label"] for r in group}) > 1:
            for r in group:
                r["_removed"] = "label_conflict"
            removed["label_conflict"] += len(group)
            continue
        keep = min(group, key=lambda r: r["id"])
        for r in group:
            if r is not keep:
                r["_removed"] = "exact_duplicate"
        removed["exact_duplicate"] += len(group) - 1
        kept_pool.append(keep)
    return sorted(kept_pool, key=lambda r: r["id"]) + kept_test, removed, test_keys


def near_pass(rows: list[dict], seed: int) -> tuple[list[dict], dict[str, int]]:
    from datasketch import MinHashLSH

    removed = {"leak_near": 0, "near_duplicate": 0}
    test_index = MinHashLSH(threshold=THRESHOLD, num_perm=NUM_PERM)
    test_rows = [r for r in rows if r["split"] == "test"]
    test_signatures = {}
    for r in test_rows:
        test_signatures[r["id"]] = minhash(r["text"], seed)
        test_index.insert(r["id"], test_signatures[r["id"]])
    pool_index = MinHashLSH(threshold=THRESHOLD, num_perm=NUM_PERM)
    signatures = {}
    labels: dict[str, int] = {}
    parent: dict[str, str] = {}

    def find(id_: str) -> str:
        while parent[id_] != id_:
            parent[id_] = parent[parent[id_]]
            id_ = parent[id_]
        return id_

    kept = []
    for r in (r for r in rows if r["split"] == "pool"):
        signature = minhash(r["text"], seed)
        # LSH candidates can be false positives: confirm with the Jaccard estimate.
        if any(
            signature.jaccard(test_signatures[t]) >= THRESHOLD for t in test_index.query(signature)
        ):
            r["_removed"] = "leak_near"
            removed["leak_near"] += 1
            continue
        twins = [
            other
            for other in pool_index.query(signature)
            if signature.jaccard(signatures[other]) >= THRESHOLD
        ]
        if any(labels[other] == r["label"] for other in twins):
            r["_removed"] = "near_duplicate"
            removed["near_duplicate"] += 1
            continue
        pool_index.insert(r["id"], signature)
        signatures[r["id"]] = signature
        labels[r["id"]] = r["label"]
        parent[r["id"]] = r["id"]
        for other in twins:  # the other label: same group
            a, b = sorted((find(r["id"]), find(other)))
            parent[b] = a
        kept.append(r)
    for r in kept:
        r["group"] = find(r["id"])
    return kept + test_rows, removed


def shortcut_check(pool: list[dict], seed: int) -> dict[str, object]:
    import numpy as np
    from sklearn.linear_model import LogisticRegression
    from sklearn.model_selection import cross_val_score
    from sklearn.preprocessing import OneHotEncoder

    labels = np.array([r["label"] for r in pool])
    if len(set(labels)) < 2:
        return {"skipped": "the pool has one label"}
    sources = OneHotEncoder().fit_transform([[r["source"]] for r in pool])
    lengths = np.array([[math.log1p(len(r["text"]))] for r in pool])
    result: dict[str, object] = {}
    for name, features in (("source", sources), ("length", lengths)):
        if name == "source" and sources.shape[1] < 2:
            result[name] = {"auroc": 0.5, "note": "one source in the pool"}
            continue
        model = LogisticRegression(max_iter=1000, random_state=seed)
        auroc = cross_val_score(model, features, labels, cv=5, scoring="roc_auc").mean()
        result[name] = {"auroc": round(float(auroc), 4)}
    result["shortcut"] = any(
        v.get("auroc", 0) > 0.8 for v in result.values() if isinstance(v, dict)
    )
    return result


def main() -> int:
    seed = load_config()["seed"]
    rows = sorted(read_jsonl(UNIFIED / "rows.jsonl"), key=lambda r: r["id"])
    before: dict[str, int] = {}
    for r in rows:
        before[r["source"]] = before.get(r["source"], 0) + 1
    kept, exact_removed, _ = exact_pass(rows)
    kept, near_removed = near_pass(kept, seed)
    per_source: dict[str, dict[str, int]] = {}
    for r in rows:
        if "_removed" in r:
            per_source.setdefault(r["source"], {}).setdefault(r["_removed"], 0)
            per_source[r["source"]][r["_removed"]] += 1
    pool = [r for r in kept if r["split"] == "pool"]
    report = {
        "seed": seed,
        "method": {
            "compare": "normalize(), lower-case, whitespace collapsed",
            "minhash": {
                "num_perm": NUM_PERM,
                "shingle": f"word {SHINGLE}-grams",
                "jaccard": THRESHOLD,
            },
        },
        "rows_before": before,
        "rows_after": len(kept),
        "removed": {**exact_removed, **near_removed},
        "removed_per_source": per_source,
        "label_twins": {
            "rows": sum(1 for r in pool if r["group"] != r["id"])
            + len({r["group"] for r in pool if r["group"] != r["id"]}),
            "groups": len({r["group"] for r in pool if r["group"] != r["id"]}),
        },
        "shortcut_check": shortcut_check(pool, seed),
    }
    for r in kept:
        r.pop("_removed", None)
    write_jsonl(UNIFIED / "dedup.jsonl", sorted(kept, key=lambda r: r["id"]))
    RESULTS.mkdir(parents=True, exist_ok=True)
    (RESULTS / "dedup.json").write_text(
        json.dumps(report, indent=2, sort_keys=True) + "\n", encoding="utf-8"
    )
    print(json.dumps(report, indent=2, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
