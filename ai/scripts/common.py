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
