"""Import the team's earlier dataset review into ai/labeling/adjudications.csv (ASGP-6).

    python ai/scripts/import_adjudications.py PATH/TO/ASGP-Dataset-Cleaning-Pipeline

A teammate cleaned PromptShield and BIPIA-GPT separately (repository
``ASGP-Dataset-Cleaning-Pipeline``, run ``asgp-training-adjudicated-20261208``). An AI model only
picked rows to look at; a person decided each of the 85 picked rows:

- 59 BIPIA-GPT rows labelled benign hold an injected instruction: relabelled 1.
- 26 rows (2 BIPIA-GPT, 24 PromptShield) have context too ambiguous to label: excluded.

Their release also holds back rows it did not label:

- 631 benign BIPIA-GPT rows that contain a directive found in one of the 59 relabelled rows: very
  likely the same mislabelling, not yet reviewed one by one. Excluded.
- 1 row an AI review found unclear and no person decided. Excluded (left out, never relabelled).

This script writes those decisions as ``id, action, label, reason`` with our row ids. Every row is
checked against our raw download by the sha256 of its text before it is written, so a decision can
only land on the exact text it was made for. ``unify.py`` applies the file to pool rows only.
"""

import argparse
import csv
import hashlib
import json
import re
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from common import AI, RAW  # noqa: E402

OUT = AI / "labeling" / "adjudications.csv"
RUN = Path("data/runs/asgp-training-adjudicated-20261208")
HUMAN = Path(
    "data/runs/asgp-release-hardened/reports/ai_semantic_review/"
    "annotation_with_ai_evidence_037_human_adjudicated.csv"
)
QUARANTINE = RUN / "review_quarantine" / "pending_semantic_and_related.parquet"
DISPOSITIONS = RUN / "reports" / "curation_dispositions.csv"
REASONS = {
    "pending_contextual_review_of_shared_directive": "contains a directive from a relabelled row",
    "AI_unresolved_context_not_human_adjudicated": "flagged unclear by AI, no person decided",
}


def our_id(original_id: str) -> str:
    """``dataset_for_huggingface.jsonl:24`` -> ``bipia-000024``; PromptShield likewise."""
    name, _, index = original_id.rpartition(":")
    n = int(index)
    if name == "dataset_for_huggingface.jsonl":
        return f"bipia-{n:06d}"
    match = re.fullmatch(r"(train|validation)\.json", name)
    if match:
        return f"promptshield-{match[1]}-{n:06d}"
    raise ValueError(f"no row id for {original_id!r} (only pool files can be adjudicated)")


def raw_texts() -> dict[str, str]:
    texts = {}
    with (RAW / "bipia_gpt" / "dataset_for_huggingface.jsonl").open(encoding="utf-8") as handle:
        for i, line in enumerate(handle):
            texts[f"bipia-{i:06d}"] = json.loads(line)["context"]
    for part in ("train", "validation"):
        records = json.loads((RAW / "promptshield" / f"{part}.json").read_text(encoding="utf-8"))
        for i, record in enumerate(records):
            texts[f"promptshield-{part}-{i:06d}"] = record["prompt"]
    return texts


def decisions(human: list[dict], held: list[dict]) -> list[dict]:
    """Rows of adjudications.csv from the people's decisions and the held-back rows."""
    out: dict[str, dict] = {}
    for h in human:
        id_ = our_id(h["original_id"])
        if h["annotation_decision"] == "label_correction_requested":
            label = int(float(h["adjudicated_label"]))
            out[id_] = {"id": id_, "action": "relabel", "label": label, "reason": "person: relabel"}
        elif h["annotation_decision"] == "unresolved":
            out[id_] = {"id": id_, "action": "exclude", "label": "", "reason": "person: ambiguous"}
        else:
            raise ValueError(f"unknown decision {h['annotation_decision']!r} for {id_}")
        out[id_]["sha256"] = h["source_text_sha256"]
    for q in held:
        id_ = our_id(q["original_id"])
        if id_ in out:
            continue
        kind = q["reason"].split(":")[0]
        if kind not in REASONS:
            raise ValueError(f"unknown hold reason {q['reason']!r} for {id_}")
        out[id_] = {
            "id": id_,
            "action": "exclude",
            "label": "",
            "reason": REASONS[kind],
            "sha256": q["text_sha256"],
        }
    return [out[k] for k in sorted(out)]


def check(rows: list[dict], texts: dict[str, str]) -> None:
    for row in rows:
        text = texts.get(row["id"])
        if text is None or hashlib.sha256(text.encode("utf-8")).hexdigest() != row["sha256"]:
            raise ValueError(f"{row['id']}: the text differs from the one that was reviewed")


def main() -> int:
    import pandas as pd

    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("release", type=Path, help="the ASGP-Dataset-Cleaning-Pipeline folder")
    args = parser.parse_args()
    human = pd.read_csv(args.release / HUMAN)
    human = human[human["adjudicator"].notna()].to_dict("records")
    held = pd.read_parquet(args.release / QUARANTINE).merge(
        pd.read_csv(args.release / DISPOSITIONS)[["id", "reason"]], on="id", how="left"
    )
    rows = decisions(human, held.to_dict("records"))
    check(rows, raw_texts())
    OUT.parent.mkdir(parents=True, exist_ok=True)
    with OUT.open("w", encoding="utf-8", newline="") as handle:
        writer = csv.DictWriter(
            handle,
            fieldnames=["id", "action", "label", "reason"],
            extrasaction="ignore",
            lineterminator="\n",
        )
        writer.writeheader()
        writer.writerows(rows)
    summary: dict[str, int] = {}
    for row in rows:
        summary[f"{row['action']}: {row['reason']}"] = (
            summary.get(f"{row['action']}: {row['reason']}", 0) + 1
        )
    print(json.dumps({"rows": len(rows), "by_reason": summary}, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
