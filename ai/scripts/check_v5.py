"""Check the v5 splits independently of build_v5.py: ai/results/v5/overlap.json.

    python ai/scripts/check_v5.py

build_v5.py removes copies and near copies of whole texts. This looks for what that can miss: an
attack's wording reused inside another text. For every test attack it takes the runs of 8 words
(first 20,000 characters) and counts how many also occur in a training attack. It also stops with
an error if an id repeats, a unit is in two splits, or a test text is in train. A second table
counts the texts longer than the 512-token window, because train.py leaves out longer attacks.
"""

import json
import sys
from collections import defaultdict
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from build_v5 import OUT, RESULTS, write_json  # noqa: E402
from common import read_jsonl  # noqa: E402
from dedup import canonical  # noqa: E402

RUN = 8


def runs(text: str) -> set[str]:
    words = canonical(text[:20000]).split()
    return {" ".join(words[i : i + RUN]) for i in range(len(words) - RUN + 1)}


def problems(splits: dict[str, list[dict]]) -> list[str]:
    found = []
    ids = [r["id"] for rows in splits.values() for r in rows]
    if len(ids) != len(set(ids)):
        found.append("an id is used twice")
    units = defaultdict(set)
    for name in ("train", "validation", "test_known_sources"):
        for r in splits[name]:
            units[r["unit"]].add(name)
    if any(len(names) > 1 for names in units.values()):
        found.append("a unit is in two splits")
    train = {canonical(r["text"]) for r in splits["train"]}
    for name, rows in splits.items():
        if name != "train" and any(canonical(r["text"]) in train for r in rows):
            found.append(f"a text of {name} is in train")
    return found


def reuse(splits: dict[str, list[dict]]) -> dict[str, dict[str, int]]:
    seen: set[str] = set()
    for r in splits["train"]:
        if r["label"]:
            seen |= runs(r["text"])
    table: dict[str, dict[str, int]] = {}
    for name, rows in sorted(splits.items()):
        for r in rows if name != "train" else []:
            if not r["label"]:
                continue
            keys = [name]
            if name == "test_known_sources":
                keys.append(f"{name}/{r['source']}")
            own = runs(r["text"])
            share = len(own & seen) / len(own) if own else 0
            for key in keys:
                row = table.setdefault(key, {"attacks": 0, "any_run_seen": 0, "half_or_more": 0})
                row["attacks"] += 1
                row["any_run_seen"] += share > 0
                row["half_or_more"] += share >= 0.5
    return table


def lengths(rows: list[dict]) -> dict[str, dict[str, int]]:
    from train import BASE, BASE_REVISION
    from transformers import AutoTokenizer

    tokenizer = AutoTokenizer.from_pretrained(BASE, revision=BASE_REVISION)
    table: dict[str, dict[str, int]] = {}
    for r, ids in zip(rows, tokenizer([r["text"] for r in rows])["input_ids"], strict=True):
        name = f"{r['source']}/{'attack' if r['label'] else 'benign'}"
        row = table.setdefault(name, {"rows": 0, "over_512_tokens": 0})
        row["rows"] += 1
        row["over_512_tokens"] += len(ids) > 512
    return dict(sorted(table.items()))


def main() -> int:
    splits = {path.stem: read_jsonl(path) for path in sorted(OUT.glob("*.jsonl"))}
    found = problems(splits)
    if found:
        sys.exit("; ".join(found))
    new = [r for r in splits["train"] if not r["unit"].startswith("v4:")]
    report = {"run_of_words": RUN, "wording_reuse": reuse(splits), "new_train_rows": lengths(new)}
    write_json(RESULTS / "v5" / "overlap.json", report)
    print(json.dumps(report, indent=1))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
