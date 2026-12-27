"""Does a model give the same scores in two versions of transformers? (ASGP-6)

    python ai/scripts/check_versions.py score --tokens DIR --out FILE.npz [--plain] [--lib DIR] \\
        NAME=MODEL_FOLDER:TOKEN_FAMILY ...
    python ai/scripts/check_versions.py compare ONE.npz OTHER.npz

Version 4 ignored a setting that version 5 had written, without a warning, and two models were
trained with wrong positions. ``score`` reads validation texts with the released or trained weights;
``--plain`` loads them without v5_worker's own checks, as a second opinion; ``--lib`` is a folder
with another version of the library (its Python files are enough). ``compare`` exits with 1 when
a score differs by more than 0.02.
"""

import argparse
import importlib.metadata
import sys
from pathlib import Path

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parent))
LIMIT, TEXTS = 0.02, 120


def other_library(folder: Path) -> None:
    """Use the transformers in ``folder``. Its own wishes for other packages are not checked: only
    model code and weight loading are used, no tokenizer."""
    import enum
    import types
    import typing

    import typing_extensions

    # The server's Python 3.10 is older than version 5 wants: give it the names it misses.
    for name in ("Self", "NotRequired", "Required", "Unpack", "assert_never", "override"):
        if not hasattr(typing, name):
            setattr(typing, name, getattr(typing_extensions, name))
    if not hasattr(enum, "StrEnum"):

        class StrEnum(str, enum.Enum):  # noqa: UP042
            __str__ = str.__str__

        enum.StrEnum = StrEnum
    unchecked = "transformers.dependency_versions_check"
    sys.modules[unchecked] = types.ModuleType(unchecked)
    sys.modules[unchecked].dep_version_check = lambda *_: None
    sys.path.insert(0, str(folder))
    real = importlib.metadata.version
    wished = {"tokenizers": "0.23.3", "safetensors": "0.8.0", "huggingface-hub": "2.6.0"}
    if (folder / "OLD").exists():
        wished = {"tokenizers": "0.22.1", "safetensors": "0.7.0", "huggingface-hub": "0.36.0"}
    importlib.metadata.version = lambda name: wished.get(name) or real(name)


def score(args) -> None:
    if args.lib:
        other_library(args.lib)
    import torch
    import transformers
    import v5_worker

    transformers.logging.set_verbosity_error()
    print("transformers", transformers.__version__, flush=True)
    out = {}
    for item in args.models:
        name, place = item.split("=", 1)
        folder, family = place.rsplit(":", 1)
        ids = np.load(args.tokens / family / "validation.ids.npy", mmap_mode="r")
        offsets = np.load(args.tokens / family / "validation.offsets.npy")
        if args.plain:
            model = transformers.AutoModelForSequenceClassification.from_pretrained(
                folder, dtype=torch.float32
            )
        else:
            model = v5_worker.load(Path(folder), False)
        model.cuda().eval()
        margins = []
        with torch.inference_mode():
            for i in np.linspace(0, len(offsets) - 2, TEXTS).astype(int):
                text = np.array(ids[offsets[i] : offsets[i + 1]][:512], dtype=np.int64)
                x = torch.from_numpy(text[None]).cuda()
                logits = model(input_ids=x, attention_mask=torch.ones_like(x)).logits.float()[0]
                margins.append(float(logits[1] - logits[0]))
        out[name] = np.array(margins)
        print(f"{name:44} mean {out[name].mean():8.3f}  spread {out[name].std():7.3f}", flush=True)
        del model
        torch.cuda.empty_cache()
    np.savez(args.out, **out)


def compare(one: Path, other: Path) -> int:
    a, b = np.load(one), np.load(other)
    bad = 0
    for name in sorted(set(a.files) & set(b.files)):
        gap = np.abs(a[name] - b[name])
        bad += gap.max() > LIMIT
        verdict = "DIFFERENT" if gap.max() > LIMIT else "same"
        print(f"{name:44} mean gap {gap.mean():.5f}  largest {gap.max():.5f}  {verdict}")
    if alone := set(a.files) ^ set(b.files):
        print("in one file only:", sorted(alone))
    return int(bad > 0)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    commands = parser.add_subparsers(dest="command", required=True)
    scoring = commands.add_parser("score")
    scoring.add_argument("models", nargs="+")
    scoring.add_argument("--tokens", type=Path, required=True)
    scoring.add_argument("--out", type=Path, required=True)
    scoring.add_argument("--lib", type=Path)
    scoring.add_argument("--plain", action="store_true")
    comparing = commands.add_parser("compare")
    comparing.add_argument("files", type=Path, nargs=2)
    args = parser.parse_args()
    if args.command == "compare":
        return compare(*args.files)
    score(args)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
