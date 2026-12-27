"""Paths and helpers shared by the ai/scripts (ASGP-6)."""

import json
import random
import sys
from pathlib import Path

import yaml

AI = Path(__file__).resolve().parents[1]
ROOT = AI.parent
RAW = AI / "data" / "raw"
UNIFIED = AI / "data" / "unified"
SPLITS = AI / "data" / "splits"
RESULTS = AI / "results"

# The backend's normalize() is the one the classifier will see at serving time.
sys.path.insert(0, str(ROOT / "backend"))


def load_config(name: str = "datasets.yaml") -> dict:
    return yaml.safe_load((AI / "config" / name).read_text(encoding="utf-8"))


def load_models(version: str) -> dict:
    """The model comparison of one data version. v6 names its models; the rest comes from v5.
    ``v6_more`` describes its own: ready-made models that joined v6's comparison later."""
    config = load_config(f"models_{version}.yaml")
    if "base" not in config:
        return config
    base = load_config(config["base"])
    models = config["models"]
    if not isinstance(models, dict):
        models = {name: base["models"][name] for name in models}
    models |= {name: base["models"][name] for name in config.get("again", ())}
    return base | config | {"models": models}


def data_folder(version: str) -> Path:
    return AI / "data" / version


def seeded(seed: int) -> random.Random:
    return random.Random(seed)


def write_jsonl(path: Path, rows: list[dict]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8", newline="\n") as handle:
        for row in rows:
            handle.write(json.dumps(row, ensure_ascii=False, sort_keys=True) + "\n")


def read_jsonl(path: Path) -> list[dict]:
    with path.open(encoding="utf-8") as handle:
        return [json.loads(line) for line in handle if line.strip()]


def write_json(path: Path, value: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(value, indent=2, sort_keys=True) + "\n", encoding="utf-8")


def load_tokenizer(folder: Path):
    """The tokenizer exactly as the model's own tokenizer.json says.

    transformers 5 builds DeBERTa's tokenizer anew and drops what is special about the file. Llama
    Prompt Guard 2 joins words over spaces on purpose, and lost that without a warning."""
    from tokenizers import Tokenizer
    from transformers import AutoTokenizer

    tokenizer = AutoTokenizer.from_pretrained(folder)
    if (Path(folder) / "tokenizer.json").exists():
        own = Tokenizer.from_file(str(Path(folder) / "tokenizer.json"))
        own.no_truncation()  # a file may also ask for these two; every caller sets its own
        own.no_padding()
        tokenizer._tokenizer = own
    return tokenizer
