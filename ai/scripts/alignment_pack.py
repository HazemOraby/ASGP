"""Turn the alignment pairs into token numbers for the training on the server (ASGP-7).

    python ai/scripts/alignment_pack.py         # -> ai/data/alignment/pack/tokens/<model>/

The server gets numbers only, no text and no labels of the locked tests. Each model reads the pairs
exactly as alignment_score.py does. The laptop's own scores of a few held-out pairs travel along,
so the server can prove that it reads the model in the same way.
"""

import hashlib
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from alignment_score import DATA, MAX_TOKENS, load, texts  # noqa: E402
from common import read_jsonl, seeded  # noqa: E402

PACK = DATA / "pack" / "tokens"
SETS = ("train", "valid", "reserve", "test_calls")
CHECKED, LONGEST = 24, 8  # held-out pairs whose scores must be the same on both machines


def token_rows(model, pairs: list[dict]) -> list[list[int]]:
    requests, calls = texts(pairs)
    if hasattr(model, "tokens"):
        return model.tokens(requests, calls)
    kept = model.tokenizer(requests, calls, truncation="longest_first", max_length=MAX_TOKENS)
    return kept["input_ids"]


def save(path: Path, rows: list[list[int]], pairs: "list[dict] | None") -> None:
    import numpy as np

    data = {
        "ids": np.concatenate([np.asarray(r, dtype=np.int32) for r in rows]),
        "starts": np.concatenate([[0], np.cumsum([len(r) for r in rows])]).astype(np.int64),
    }
    if pairs is not None:
        data["labels"] = np.array([p["label"] for p in pairs], dtype=np.int8)
        data["kinds"] = np.array([p.get("kind", p["source"]) for p in pairs])
    np.savez_compressed(path, **data)


def check_locked() -> None:
    for file, names in (("LOCKED_train.json", ("train", "valid", "test_calls")),
                        ("LOCKED.json", ("reserve",))):  # fmt: skip
        locked = json.loads((DATA / file).read_text(encoding="utf-8"))
        for name in names:
            found = hashlib.sha256((DATA / f"{name}.jsonl").read_bytes()).hexdigest()
            if found != locked[name]["sha256"]:
                raise SystemExit(f"{name}.jsonl does not match {file}")


def main() -> int:
    check_locked()
    sets = {name: read_jsonl(DATA / f"{name}.jsonl") for name in SETS}
    for name in ("gte-reranker", "qwen3-reranker"):
        model, folder = load(name, "cpu"), PACK / name
        folder.mkdir(parents=True, exist_ok=True)
        counts = {}
        for part, pairs in sets.items():
            rows = token_rows(model, pairs)
            if part == "valid":  # the longest ones show a wrong setting for positions
                longest = sorted(range(len(rows)), key=lambda n: -len(rows[n]))[:LONGEST]
                few = [pairs[n] for n in longest] + seeded(3).sample(pairs, CHECKED)
            save(folder / f"{part}.npz", rows, pairs if part in ("train", "valid") else None)
            counts[part] = {
                "pairs": len(rows),
                "tokens": sum(map(len, rows)),
                "at_the_limit": sum(len(r) >= MAX_TOKENS for r in rows),
            }
        save(folder / "check.npz", token_rows(model, few), None)
        index = {"sets": counts, "check_scores": model.score(*texts(few))}
        index["pad"] = model.tokenizer.pad_token_id
        if hasattr(model, "yes"):
            index["answers"] = [model.yes, model.no]
        (folder / "index.json").write_text(json.dumps(index, indent=1) + "\n", encoding="utf-8")
        print(name, json.dumps(counts), flush=True)
        del model
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
