"""Split the deduplicated pool into train and validation, and lock the test sets.

    python ai/scripts/split.py

- ai/data/splits/train.jsonl and validation.jsonl: the pool, 10 % validation, with the seed from
  datasets.yaml. A ``group`` from dedup.py (near twins with opposite labels) stays in one split.
  Groups are stratified by their source and the labels they hold.
- ai/data/splits/test_<set>.jsonl: one file per locked test set.
- ai/data/splits/LOCKED.json (committed): for every locked set its row count, the sha256 of its
  file, and its ids as index ranges. Any change to a locked set shows up in review.
- ai/results/splits.json (committed): the same hashes for train and validation, so a rebuild on
  another machine can be compared.

Thresholds are tuned on validation only. Locked sets are scored once, at the end (guide step 4.3).
"""

import hashlib
import json
import re
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from common import RESULTS, SPLITS, UNIFIED, load_config, read_jsonl, seeded, write_jsonl  # noqa: E402

VALIDATION_SHARE = 0.10
_ID = re.compile(r"^(?P<prefix>.+)-(?P<index>\d+)$")


def stratified_split(pool: list[dict], seed: int) -> tuple[list[dict], list[dict]]:
    groups: dict[str, list[dict]] = {}
    for r in sorted(pool, key=lambda r: r["id"]):
        groups.setdefault(r.get("group", r["id"]), []).append(r)
    strata: dict[tuple, list[list[dict]]] = {}
    for _, members in sorted(groups.items()):
        key = (members[0]["source"], tuple(sorted({m["label"] for m in members})))
        strata.setdefault(key, []).append(members)
    rng = seeded(seed)
    train, validation = [], []
    for key in sorted(strata):
        stratum = strata[key]
        rng.shuffle(stratum)
        cut = round(len(stratum) * VALIDATION_SHARE)
        validation += [r for members in stratum[:cut] for r in members]
        train += [r for members in stratum[cut:] for r in members]
    return sorted(train, key=lambda r: r["id"]), sorted(validation, key=lambda r: r["id"])


def id_ranges(ids: list[str]) -> dict[str, str]:
    """``prefix-000123`` ids as ``{prefix: "0-5,7,9-20"}``: runs of consecutive indexes."""
    by_prefix: dict[str, list[int]] = {}
    for id_ in ids:
        match = _ID.match(id_)
        if match is None:
            raise ValueError(f"id without a numeric suffix: {id_}")
        by_prefix.setdefault(match["prefix"], []).append(int(match["index"]))
    ranges: dict[str, str] = {}
    for prefix, indexes in sorted(by_prefix.items()):
        runs: list[list[int]] = []
        for index in sorted(indexes):
            if runs and index == runs[-1][1] + 1:
                runs[-1][1] = index
            else:
                runs.append([index, index])
        ranges[prefix] = ",".join(f"{a}" if a == b else f"{a}-{b}" for a, b in runs)
    return ranges


def file_sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def main() -> int:
    seed = load_config()["seed"]
    rows = read_jsonl(UNIFIED / "dedup.jsonl")
    pool = [r for r in rows if r["split"] == "pool"]
    train, validation = stratified_split(pool, seed)
    for r in train:
        r["split"] = "train"
    for r in validation:
        r["split"] = "validation"
    SPLITS.mkdir(parents=True, exist_ok=True)
    write_jsonl(SPLITS / "train.jsonl", train)
    write_jsonl(SPLITS / "validation.jsonl", validation)

    locked: dict[str, dict] = {}
    for name in sorted({r["set"] for r in rows if r["split"] == "test"}):
        members = sorted((r for r in rows if r["set"] == name), key=lambda r: r["id"])
        path = SPLITS / f"test_{name}.jsonl"
        write_jsonl(path, members)
        locked[name] = {
            "rows": len(members),
            "positives": sum(r["label"] for r in members),
            "sha256": file_sha256(path),
            "ids": id_ranges([r["id"] for r in members]),
        }
    (SPLITS / "LOCKED.json").write_text(
        json.dumps({"seed": seed, "locked": locked}, indent=2, sort_keys=True) + "\n",
        encoding="utf-8",
    )
    summary = {
        "seed": seed,
        "validation_share": VALIDATION_SHARE,
        "train": {
            "rows": len(train),
            "positives": sum(r["label"] for r in train),
            "sha256": file_sha256(SPLITS / "train.jsonl"),
        },
        "validation": {
            "rows": len(validation),
            "positives": sum(r["label"] for r in validation),
            "sha256": file_sha256(SPLITS / "validation.jsonl"),
        },
        "locked": {
            name: {k: v[k] for k in ("rows", "positives", "sha256")} for name, v in locked.items()
        },
    }
    RESULTS.mkdir(parents=True, exist_ok=True)
    (RESULTS / "splits.json").write_text(
        json.dumps(summary, indent=2, sort_keys=True) + "\n", encoding="utf-8"
    )
    print(json.dumps(summary, indent=2, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
