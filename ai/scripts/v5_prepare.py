"""Turn the v5 or v6 splits into token files, so the training server needs no text (ASGP-6).

    python ai/scripts/v5_prepare.py [--data v6] [--more] [--only NAME ...]
    python ai/scripts/v5_prepare.py --limit N --out DIR      # a smoke test

Every text goes through the backend's ``normalize()`` and each model's own tokenizer, cut into
windows, here on the laptop. The server gets numbers only: it needs no tokenizer, spends no CPU on
text, and no raw email is copied to a shared machine. (Token ids can be turned back into text by
someone who has the tokenizer, so the files are still private and git-ignored.)

Writes ai/data/<v5 or v6>/tokens/:

- ``rows/<split>.npz``: label, source and whether the row comes from v4, in file order.
- ``<family>/<split>.{ids,offsets,owner}.npy``: all windows of all rows, flat. A family is one
  tokenizer with one window size; models that share both share the files.
- ``index.json``: each model's family and pad id, the split groups, and every file's sha256.

Splits: ``train``, ``validation``, ``dev_*`` (v4's ten spent test sets, and for v6 also v5's:
development data only) and ``locked_*`` (the new tests, read only by the final run).

``--more`` writes to ai/data/<v5 or v6>/more/tokens/ and, for v6, takes the models of
models_v6_more.yaml, on the same texts. ``--only`` adds these models to the files already there.
"""

import argparse
import hashlib
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from app.services.normalization import normalize  # noqa: E402
from common import AI, SPLITS, data_folder, load_models, load_tokenizer, read_jsonl  # noqa: E402
from split import file_sha256  # noqa: E402

CHUNK = 256


def split_files(version: str) -> dict[str, Path]:
    data = data_folder(version)
    files = {"train": data / "train.jsonl", "validation": data / "validation.jsonl"}
    files |= {f"dev_{p.stem[5:]}": p for p in sorted(SPLITS.glob("test_*.jsonl"))}
    for older, names in load_models(version).get("development", {}).items():
        files |= {f"dev_{older}_{n}": data_folder(older) / f"test_{n}.jsonl" for n in names}
    return files | {f"locked_{p.stem[5:]}": p for p in sorted(data.glob("test_*.jsonl"))}


def check_locked(version: str) -> None:
    data = data_folder(version)
    locked = json.loads((data / "LOCKED.json").read_text(encoding="utf-8"))["locked"]
    for name, entry in locked.items():
        if file_sha256(data / f"test_{name}.jsonl") != entry["sha256"]:
            sys.exit(f"test_{name}.jsonl is not the locked file")


def neural(config: dict) -> dict[str, dict]:
    """The models with weights, each with its folder and window settings filled in."""
    found = {}
    for name, spec in config["models"].items():
        folder = spec.get("folder") or spec.get("repo", "").replace("/", "--")
        if folder:
            found[name] = {
                "folder": folder,
                "group": spec["group"],
                "window": spec.get("window", config["training"]["window"]),
                "overlap": spec.get("overlap", config["training"]["overlap"]),
                "pool": spec.get("pool", "max"),
            }
    return found


def tokenize(tokenizer, texts: list[str], window: int, overlap: int):
    """Flat ids, where each window starts, and the row each window belongs to.

    The same windows as ``tokenizer(..., stride=overlap, return_overflowing_tokens=True)``, cut
    here with arrays: on pages of 17,000 tokens the library's own way takes many times longer.
    """
    import numpy as np

    first, last = tokenizer("")["input_ids"]  # one token before and one after every window
    room = window - 2
    parts, lengths, owner = [], [0], []
    for start in range(0, len(texts), CHUNK):
        encoded = tokenizer.backend_tokenizer.encode_batch_fast(
            texts[start : start + CHUNK], add_special_tokens=False
        )
        for n, encoding in enumerate(encoded, start):
            ids, begin = np.asarray(encoding.ids, dtype=np.int32), 0
            while True:
                piece = ids[begin : begin + room]
                parts += [[first], piece, [last]]
                lengths.append(len(piece) + 2)
                owner.append(n)
                if begin + room >= len(ids):
                    break
                begin += room - overlap
    offsets = np.cumsum(np.asarray(lengths, dtype=np.int64))
    return np.concatenate(parts).astype(np.int32), offsets, np.asarray(owner, dtype=np.int32)


def main() -> int:
    import numpy as np
    from transformers.utils import logging

    logging.set_verbosity_error()
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--limit", type=int, help="smoke test: about N rows of each split")
    parser.add_argument("--splits", nargs="*", help="smoke test: only these splits")
    parser.add_argument("--data", choices=("v5", "v6"), default="v5")
    parser.add_argument("--more", action="store_true", help="later or repeated models")
    parser.add_argument("--only", nargs="+", metavar="NAME", help="add only these models")
    parser.add_argument("--out", type=Path)
    args = parser.parse_args()
    if (args.limit or args.splits) and not args.out:
        parser.error("a smoke test needs its own --out")
    if args.more and args.data != "v6" and not args.only:
        parser.error("--more needs --data v6 or --only")
    args.out = args.out or data_folder(args.data) / ("more/tokens" if args.more else "tokens")
    check_locked(args.data)
    config = load_models("v6_more" if args.more and args.data == "v6" else args.data)
    models = neural(config)
    if unknown := set(args.only or ()) - set(models):
        parser.error(f"unknown: {sorted(unknown)}")
    families: dict[str, tuple] = {}
    index: dict = {"training": config["training"], "seeds": config["seeds"], "models": {}}
    index |= {"data": args.data, "old_data_runs": config.get("old_data_runs", True), "splits": {}}
    if args.only and (args.out / "index.json").exists():
        index = json.loads((args.out / "index.json").read_text(encoding="utf-8"))
    for name, spec in models.items():
        if args.only and name not in args.only:
            continue
        tokenizer = load_tokenizer(AI / "models" / spec["folder"])
        tokenizer.backend_tokenizer.no_truncation()
        tokenizer.backend_tokenizer.no_padding()
        described = tokenizer.backend_tokenizer.to_str() + f"{spec['window']}/{spec['overlap']}"
        family = hashlib.sha256(described.encode()).hexdigest()[:12]
        families.setdefault(family, (tokenizer, spec["window"], spec["overlap"]))
        index["models"][name] = spec | {"family": family, "pad": tokenizer.pad_token_id}
    for split, path in split_files(args.data).items():
        if args.splits and split not in args.splits:
            continue
        rows = read_jsonl(path)
        if args.limit:
            rows = rows[:: max(1, len(rows) // args.limit)]
        texts = [normalize(r["text"]) for r in rows]
        (args.out / "rows").mkdir(parents=True, exist_ok=True)
        np.savez(
            args.out / "rows" / f"{split}.npz",
            label=np.asarray([r["label"] for r in rows], dtype=np.int8),
            source=np.asarray([r["source"] for r in rows]),
            v4=np.asarray([r.get("unit", "").startswith("v4:") for r in rows]),
        )
        index["splits"].setdefault(split, {"rows": len(rows), "windows": {}})
        for family, (tokenizer, window, overlap) in families.items():
            ids, offsets, owner = tokenize(tokenizer, texts, window, overlap)
            folder = args.out / family
            folder.mkdir(exist_ok=True)
            for part, values in (("ids", ids), ("offsets", offsets), ("owner", owner)):
                np.save(folder / f"{split}.{part}.npy", values)
            index["splits"][split]["windows"][family] = len(owner)
        print(split, len(rows), index["splits"][split]["windows"], flush=True)
    index["files"] = {
        p.relative_to(args.out).as_posix(): file_sha256(p)
        for p in sorted(args.out.rglob("*.np[yz]"))
    }
    text = json.dumps(index, indent=1, sort_keys=True) + "\n"
    (args.out / "index.json").write_text(text, encoding="utf-8", newline="\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
