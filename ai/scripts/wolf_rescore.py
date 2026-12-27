"""Score Wolf Defender base as the backend will run it: 512-token windows, highest window wins.

    python ai/scripts/wolf_rescore.py --weights FOLDER [--limit N]

The v6 comparison ran the model with its makers' settings: windows of 2,048 tokens and a smooth
maximum over them. On a laptop CPU one such window takes over 10 seconds, so the backend uses its
own setting instead (512 tokens, 64 overlap, highest window). A text of one 512-token window gets
the same score either way, so only longer texts are scored again, on the GPU.

Reads the token ids of the comparison (``ai/data/v6/more/tokens``) and its saved scores. Writes
``ai/data/v6/wolf_512.npz`` (git-ignored): one margin per text for the validation split and the
development sets. The locked test sets are never read.
"""

import argparse
import json
import sys
import time
from pathlib import Path

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parent))
from common import RESULTS  # noqa: E402

DATA = RESULTS.parent / "data"

WINDOW, OVERLAP = 512, 64
RUN = DATA / "v6" / "more" / "runs" / "wolf-defender-base" / "as-is"
OUT = DATA / "v6" / "wolf_512.npz"


def windows(content: np.ndarray, first: int, last: int) -> list[np.ndarray]:
    """The tokenizer's own cut: ``WINDOW`` tokens with the two special ones, ``OVERLAP`` shared."""
    room, out, begin = WINDOW - 2, [], 0
    while True:
        out.append(np.concatenate([[first], content[begin : begin + room], [last]]))
        if begin + room >= len(content):
            return out
        begin += room - OVERLAP


def content_of(ids, offsets, rows: range, overlap: int = 64) -> np.ndarray:
    """A text's tokens again from its long windows, which share ``overlap`` tokens."""
    parts = [np.asarray(ids[offsets[w] + 1 : offsets[w + 1] - 1]) for w in rows]
    return np.concatenate([parts[0], *(part[overlap:] for part in parts[1:])])


def main() -> int:
    import torch
    from transformers import AutoModelForSequenceClassification

    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--weights", type=Path, required=True)
    parser.add_argument("--batch", type=int, default=8)
    parser.add_argument("--limit", type=int, help="long texts per split (a trial, nothing saved)")
    args = parser.parse_args()
    tokens = (
        DATA / "v6" / "more" / "tokens" / json.loads((RUN / "result.json").read_text())["family"]
    )
    saved = np.load(RUN / "scores.npz")
    model = AutoModelForSequenceClassification.from_pretrained(args.weights, dtype=torch.float32)
    model.cuda().eval()
    out = {}
    for split in saved.files:
        if split != "validation" and not split.startswith("dev_"):
            raise ValueError(f"{split} is not a validation or development split")
        started = time.perf_counter()
        ids = np.load(tokens / f"{split}.ids.npy", mmap_mode="r")
        offsets = np.load(tokens / f"{split}.offsets.npy")
        count = np.bincount(np.load(tokens / f"{split}.owner.npy"))
        begin = np.concatenate([[0], np.cumsum(count)])
        margins = saved[split].astype(np.float64).copy()
        cut, owner = [], []
        for row in np.flatnonzero((count > 1) | (np.diff(offsets)[begin[:-1]] > WINDOW))[
            : args.limit
        ]:
            where = range(begin[row], begin[row + 1])
            pieces = windows(content_of(ids, offsets, where), int(ids[0]), int(ids[offsets[1] - 1]))
            cut += pieces
            owner += [row] * len(pieces)
        scores = np.empty(len(cut))
        order = sorted(range(len(cut)), key=lambda i: -len(cut[i]))
        for start in range(0, len(order), args.batch):
            part = order[start : start + args.batch]
            batch = np.zeros((len(part), len(cut[part[0]])), dtype=np.int64)
            for line, index in enumerate(part):
                batch[line, : len(cut[index])] = cut[index]
            mask = np.arange(batch.shape[1]) < np.array([[len(cut[i])] for i in part])
            with torch.inference_mode(), torch.autocast("cuda", dtype=torch.float16):
                logits = model(
                    input_ids=torch.from_numpy(batch).cuda(),
                    attention_mask=torch.from_numpy(mask.astype(np.int64)).cuda(),
                ).logits.float()
            scores[part] = (logits[:, 1] - logits[:, 0]).cpu().numpy()
        if not np.isfinite(scores).all():
            raise FloatingPointError("a score is not a number")
        margins[np.unique(owner).astype(int)] = -np.inf
        np.maximum.at(margins, np.array(owner, dtype=int), scores)
        out[split] = margins
        print(
            split, len(set(owner)), "texts", round(time.perf_counter() - started), "s", flush=True
        )
    if args.limit is None:
        np.savez(OUT, **out)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
