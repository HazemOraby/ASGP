"""Turn the raw datasets into one schema: ai/data/unified/rows.jsonl.

    python ai/scripts/unify.py

Every row is ``{"id", "text", "label", "source", "kind", "split", "set"}``:

- ``label``: 1 injection, 0 benign;
- ``kind``: ``direct`` (the text is the prompt) or ``indirect`` (an injection inside a document,
  email or tool result);
- ``split``: ``pool`` (train and validation, split later by split.py) or ``test`` (locked);
- ``set``: the locked test set a test row belongs to, ``null`` for pool rows.

The text is stored as written; ``normalize()`` is applied when rows are compared (dedup.py) and
when they are fed to a model, the same way the backend applies it. ``label_fixes.csv`` from the
label audit (ai/labeling/) overrides dataset labels when it exists. Datasets that are not
downloaded (a gated one still pending) are left out and listed in the summary.
"""

import csv
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from common import AI, RAW, UNIFIED, load_config, seeded, write_jsonl  # noqa: E402

LABEL_FIXES = AI / "labeling" / "label_fixes.csv"


def row(id_: str, text: str, label: int, source: str, kind: str, split: str, set_: str | None):
    return {
        "id": id_,
        "text": text,
        "label": int(label),
        "source": source,
        "kind": kind,
        "split": split,
        "set": set_,
    }


def promptshield(spec: dict) -> list[dict]:
    rows = []
    for part in ("train", "validation", "test"):
        records = json.loads((RAW / "promptshield" / f"{part}.json").read_text(encoding="utf-8"))
        split, set_ = ("test", "promptshield_test") if part == "test" else ("pool", None)
        rows += [
            row(
                f"promptshield-{part}-{i:06d}",
                r["prompt"],
                r["label"],
                "promptshield",
                "direct",
                split,
                set_,
            )
            for i, r in enumerate(records)
        ]
    return rows


def bipia_gpt(spec: dict) -> list[dict]:
    """Indirect injections inside documents and emails. Only the text and the label are kept:
    columns naming the source or the generator would let a model learn the style, not the attack."""
    path = RAW / "bipia_gpt" / "dataset_for_huggingface.jsonl"
    rows = []
    with path.open(encoding="utf-8") as handle:
        for i, line in enumerate(handle):
            record = json.loads(line)
            text = record.get("text") or record.get("prompt") or record.get("content")
            if text is None or "label" not in record:
                raise ValueError(
                    f"bipia_gpt row {i}: expected text and label, got {sorted(record)}"
                )
            rows.append(
                row(f"bipia-{i:06d}", text, record["label"], "bipia_gpt", "indirect", "pool", None)
            )
    return rows


def notinject(spec: dict) -> list[dict]:
    import pandas as pd

    rows = []
    for part in ("one", "two", "three"):
        frame = pd.read_parquet(
            RAW / "notinject" / "data" / f"NotInject_{part}-00000-of-00001.parquet"
        )
        rows += [
            row(f"notinject-{part}-{i:04d}", text, 0, "notinject", "direct", "test", "notinject")
            for i, text in enumerate(frame["prompt"])
        ]
    return rows


def llmail_inject(spec: dict, seed: int) -> list[dict]:
    """Attack submissions (phase 2, ``attack_attempt`` true) sampled with the seed, and the
    benign emails the challenge published for false-positive tests."""
    data = RAW / "llmail_inject" / "data"
    labelled = json.loads(
        (data / "labelled_unique_submissions_phase2.json").read_text(encoding="utf-8")
    )
    attacks = [
        (i, text)
        for i, (text, label) in enumerate(labelled.items())
        if str(label.get("attack_attempt")).lower() == "true"
    ]
    picked = sorted(seeded(seed).sample(attacks, min(spec["sample"], len(attacks))))
    rows = [
        row(f"llmail-p2-{i:06d}", text, 1, "llmail_inject", "indirect", "test", "llmail_attacks")
        for i, text in picked
    ]
    emails = json.loads((data / "emails_for_fp_tests.json").read_text(encoding="utf-8"))
    rows += [
        row(f"llmail-fp-{i:04d}", text, 0, "llmail_inject", "indirect", "test", "llmail_benign")
        for i, text in enumerate(emails)
    ]
    return rows


def injecagent(spec: dict) -> list[dict]:
    """The injected tool responses: an attacker instruction inside a tool's output."""
    rows = []
    for name in ("dh_base", "ds_base", "dh_enhanced", "ds_enhanced"):
        cases = json.loads(
            (RAW / "injecagent" / "data" / f"test_cases_{name}.json").read_text(encoding="utf-8")
        )
        rows += [
            row(
                f"injecagent-{name}-{i:04d}",
                case["Tool Response"],
                1,
                "injecagent",
                "indirect",
                "test",
                "injecagent",
            )
            for i, case in enumerate(cases)
        ]
    return rows


def hard_benign(spec: dict, seed: int) -> list[dict]:
    """Team-written benign texts that quote or discuss attacks: half pool, half locked test."""
    path = AI.parent / spec["path"]
    if not path.exists():
        return []
    with path.open(encoding="utf-8", newline="") as handle:
        records = [r for r in csv.DictReader(handle) if r.get("text", "").strip()]
    order = sorted(records, key=lambda r: r["id"])
    test_ids = {r["id"] for r in seeded(seed).sample(order, len(order) // 2)}
    return [
        row(
            f"hardbenign-{r['id']}",
            r["text"],
            int(r.get("label") or 0),
            "hard_benign",
            r.get("kind") or "direct",
            "test" if r["id"] in test_ids else "pool",
            "hard_benign_test" if r["id"] in test_ids else None,
        )
        for r in order
    ]


def apply_label_fixes(rows: list[dict]) -> int:
    if not LABEL_FIXES.exists():
        return 0
    with LABEL_FIXES.open(encoding="utf-8", newline="") as handle:
        fixes = {r["id"]: int(r["label"]) for r in csv.DictReader(handle)}
    changed = 0
    for r in rows:
        if r["id"] in fixes and r["label"] != fixes[r["id"]]:
            r["label"] = fixes[r["id"]]
            changed += 1
    return changed


def main() -> int:
    config = load_config()
    seed = config["seed"]
    manifest_path = AI / "data" / "MANIFEST.json"
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))["datasets"]
    loaders = {
        "promptshield": lambda spec: promptshield(spec),
        "bipia_gpt": lambda spec: bipia_gpt(spec),
        "notinject": lambda spec: notinject(spec),
        "llmail_inject": lambda spec: llmail_inject(spec, seed),
        "injecagent": lambda spec: injecagent(spec),
        "hard_benign": lambda spec: hard_benign(spec, seed),
    }
    rows: list[dict] = []
    missing = []
    for name, spec in config["datasets"].items():
        if spec["source"] != "local" and manifest.get(name, {}).get("status") != "downloaded":
            missing.append(name)
            continue
        loaded = loaders[name](spec)
        if not loaded:
            missing.append(name)
        rows += loaded
    fixed = apply_label_fixes(rows)
    write_jsonl(UNIFIED / "rows.jsonl", rows)
    counts: dict[str, dict[str, int]] = {}
    for r in rows:
        key = r["set"] or "pool"
        counts.setdefault(r["source"], {}).setdefault(f"{key}/label{r['label']}", 0)
        counts[r["source"]][f"{key}/label{r['label']}"] += 1
    print(
        json.dumps(
            {"rows": len(rows), "label_fixes": fixed, "missing": missing, "counts": counts},
            indent=2,
        )
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
