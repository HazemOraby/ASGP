"""Check the v6 data independently of build_v6.py: ai/results/v6/overlap.json.

    python ai/scripts/check_v6.py

It stops with an error if an id repeats, a unit is in two splits, a test text is in train, a
dataset that is only for testing is in train or validation, or a text occurs twice in train and
validation. Then it measures what the build can miss, a wording reused inside a longer text:

- ``wording_reuse``: how many test attacks have runs of 8 words that a training attack has too;
- ``shared_between_datasets``: how many training rows have at least half of their runs of 8 words
  in a row of another dataset (estimated on one run in eight). Built rows are left out, because
  they consist of other rows' words on purpose;
- ``new_train_rows``: how many new rows are longer than the 512-token window.
"""

import json
import sys
import zlib
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from build_v5 import write_json  # noqa: E402
from build_v6 import OUT, TARGETS, TESTS  # noqa: E402
from check_v5 import RUN, lengths, problems, reuse, runs  # noqa: E402
from common import RESULTS, read_jsonl  # noqa: E402
from dedup import canonical  # noqa: E402
from v6_built import SOURCE  # noqa: E402


def more_problems(splits: dict[str, list[dict]]) -> list[str]:
    found = problems(splits)
    ours = splits["train"] + splits["validation"]
    used = {r["source"] for r in ours + splits["test_known_sources"]} & set(TESTS)
    if used:
        found.append(f"a test-only dataset is used for training: {sorted(used)}")
    if len({canonical(r["text"]) for r in ours}) != len(ours):
        found.append("a text occurs twice in train and validation")
    return found


def shared_between_datasets(rows: list[dict]) -> dict[str, dict[str, int]]:
    sampled = []
    where: dict[int, str | None] = {}  # a run of words -> its dataset, None for more than one
    for r in rows:
        own = {h for h in (zlib.crc32(x.encode()) for x in runs(r["text"])) if h % 8 == 0}
        sampled.append(own)
        for h in own:
            where[h] = r["source"] if where.setdefault(h, r["source"]) == r["source"] else None
    table: dict[str, dict[str, int]] = {}
    for r, own in zip(rows, sampled, strict=True):
        counts = table.setdefault(r["source"], {"rows": 0, "half_or_more_elsewhere": 0})
        counts["rows"] += 1
        counts["half_or_more_elsewhere"] += (
            len(own) >= 3 and sum(where[h] is None for h in own) >= len(own) / 2
        )
    return dict(sorted(table.items()))


def main() -> int:
    splits = {path.stem: read_jsonl(path) for path in sorted(OUT.glob("*.jsonl"))}
    found = more_problems(splits)
    if found:
        sys.exit("; ".join(found))
    new = [r for r in splits["train"] if r["source"] in (*TARGETS, SOURCE)]
    report = {
        "run_of_words": RUN,
        "wording_reuse": reuse(splits),
        "shared_between_datasets": shared_between_datasets(
            [r for r in splits["train"] if r["source"] != SOURCE]
        ),
        "new_train_rows": lengths(new),
    }
    write_json(RESULTS / "v6" / "overlap.json", report)
    print(json.dumps(report, indent=1))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
