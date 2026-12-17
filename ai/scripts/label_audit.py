"""Two-reviewer label audit (guide step 1.4): sample a worksheet, then score it.

    python ai/scripts/label_audit.py sample [--per-dataset 300] [--hard-benign]
    python ai/scripts/label_audit.py score [--apply-fixes]

``sample`` draws rows from the training pool (ai/data/unified/dedup.jsonl, pool rows only) with
the seed into ai/data/labeling/worksheet.csv (git-ignored: it holds the text). The dataset's own
label is not on the worksheet, so it can't bias the reviewers. An existing worksheet is never
overwritten.

``score`` reads the filled worksheet (``0``, ``1`` or ``skip`` from each reviewer) and writes:

- ai/results/label_audit.json: Cohen's kappa per dataset and overall, and counts;
- ai/labeling/audit/audit.csv (committed): id, dataset label and both reviewers' labels, no text;
- ai/labeling/audit/fix_candidates.csv (committed): rows where both reviewers agree with each
  other and not with the dataset, kept as a record;
- ai/labeling/label_fixes.csv (committed), which unify.py applies: those candidates with
  ``--apply-fixes``, otherwise a header with no rows. The team decided not to apply them, so the
  dataset keeps its labels unless someone runs ``score --apply-fixes`` on purpose.

People label; nobody labels with an AI model (ai/labeling/GUIDELINES.md).
"""

import argparse
import csv
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from common import AI, RESULTS, UNIFIED, load_config, read_jsonl, seeded  # noqa: E402

WORKSHEET = AI / "data" / "labeling" / "worksheet.csv"
AUDIT = AI / "labeling" / "audit" / "audit.csv"
FIXES = AI / "labeling" / "label_fixes.csv"
CANDIDATES = AI / "labeling" / "audit" / "fix_candidates.csv"
VALID = {"0", "1", "skip"}
KAPPA_TARGET = 0.7


def sample(rows: list[dict], per_dataset: int, seed: int, hard_benign: bool) -> list[dict]:
    """Up to ``per_dataset`` pool rows per source, chosen with the seed; every hard-benign row
    when ``hard_benign`` is set."""
    by_source: dict[str, list[dict]] = {}
    for row in sorted(rows, key=lambda r: r["id"]):
        if row["split"] == "pool" or (hard_benign and row["source"] == "hard_benign"):
            by_source.setdefault(row["source"], []).append(row)
    picked = []
    rng = seeded(seed)
    for source in sorted(by_source):
        group = by_source[source]
        if source == "hard_benign":
            if hard_benign:
                picked += group
            continue
        picked += rng.sample(group, min(per_dataset, len(group)))
    return sorted(picked, key=lambda r: r["id"])


def cohen_kappa(a: list[str], b: list[str]) -> float | None:
    """Cohen's kappa for two raters over the same items; None when it is undefined."""
    if not a or len(a) != len(b):
        return None
    categories = sorted(set(a) | set(b))
    n = len(a)
    observed = sum(x == y for x, y in zip(a, b, strict=True)) / n
    expected = sum((a.count(c) / n) * (b.count(c) / n) for c in categories)
    if expected == 1:
        return None
    return round((observed - expected) / (1 - expected), 4)


def score(worksheet: list[dict], labels: dict[str, int]) -> tuple[dict, list[dict], list[dict]]:
    """Kappa per source and overall, the audit rows and the label fixes."""
    for row in worksheet:
        for reviewer in ("reviewer_a", "reviewer_b"):
            value = row.get(reviewer, "").strip().lower()
            if value not in VALID:
                raise ValueError(f"{row['id']}: {reviewer} must be 0, 1 or skip, got {value!r}")
            row[reviewer] = value
    audit = [
        {"id": r["id"], "source": r["source"], "dataset_label": labels.get(r["id"], ""),
         "reviewer_a": r["reviewer_a"], "reviewer_b": r["reviewer_b"], "note": r.get("note", "")}
        for r in worksheet
    ]  # fmt: skip
    fixes = [
        {"id": r["id"], "label": r["reviewer_a"], "was": labels[r["id"]]}
        for r in worksheet
        if r["reviewer_a"] == r["reviewer_b"] != "skip"
        and r["id"] in labels
        and int(r["reviewer_a"]) != labels[r["id"]]
    ]
    sources = sorted({r["source"] for r in worksheet})
    report: dict = {"kappa_target": KAPPA_TARGET, "per_source": {}}
    for source in [*sources, "all"]:
        rows = [r for r in worksheet if source == "all" or r["source"] == source]
        a, b = [r["reviewer_a"] for r in rows], [r["reviewer_b"] for r in rows]
        kappa = cohen_kappa(a, b)
        report["per_source"][source] = {
            "rows": len(rows),
            "kappa": kappa,
            "agreed": sum(x == y for x, y in zip(a, b, strict=True)),
            "skipped_by_both": sum(x == y == "skip" for x, y in zip(a, b, strict=True)),
            "fixes": sum(1 for f in fixes if source == "all" or f["id"] in {r["id"] for r in rows}),
            "below_target": kappa is not None and kappa < KAPPA_TARGET,
        }
    return report, audit, fixes


def write_csv(path: Path, rows: list[dict], fields: list[str]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=fields, lineterminator="\n")
        writer.writeheader()
        writer.writerows(rows)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    sub = parser.add_subparsers(dest="command", required=True)
    sampler = sub.add_parser("sample")
    sampler.add_argument("--per-dataset", type=int, default=300)
    sampler.add_argument(
        "--hard-benign", action="store_true", help="put every hard-benign row on the sheet"
    )
    scorer = sub.add_parser("score")
    scorer.add_argument(
        "--apply-fixes",
        action="store_true",
        help="write the candidates to label_fixes.csv so unify.py applies them",
    )
    args = parser.parse_args()
    seed = load_config()["seed"]
    rows = read_jsonl(UNIFIED / "dedup.jsonl")
    if args.command == "sample":
        if WORKSHEET.exists():
            sys.exit(
                f"{WORKSHEET} exists: move it away first, a filled worksheet is never overwritten"
            )
        picked = sample(rows, args.per_dataset, seed, args.hard_benign)
        write_csv(
            WORKSHEET,
            [
                {
                    "id": r["id"],
                    "source": r["source"],
                    "text": r["text"],
                    "reviewer_a": "",
                    "reviewer_b": "",
                    "note": "",
                }
                for r in picked
            ],  # fmt: skip
            ["id", "source", "text", "reviewer_a", "reviewer_b", "note"],
        )
        print(f"Wrote {len(picked)} rows to {WORKSHEET}")
        return 0
    with WORKSHEET.open(encoding="utf-8", newline="") as handle:
        worksheet = list(csv.DictReader(handle))
    report, audit, fixes = score(worksheet, {r["id"]: r["label"] for r in rows})
    report["seed"] = seed
    write_csv(AUDIT, audit, ["id", "source", "dataset_label", "reviewer_a", "reviewer_b", "note"])
    write_csv(CANDIDATES, fixes, ["id", "label", "was"])
    write_csv(FIXES, fixes if args.apply_fixes else [], ["id", "label", "was"])
    RESULTS.mkdir(parents=True, exist_ok=True)
    (RESULTS / "label_audit.json").write_text(
        json.dumps(report, indent=2, sort_keys=True) + "\n", encoding="utf-8"
    )
    print(json.dumps(report, indent=2, sort_keys=True))
    return 1 if any(v["below_target"] for v in report["per_source"].values()) else 0


if __name__ == "__main__":
    raise SystemExit(main())
