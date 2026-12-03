"""Validate untrusted upstream tool metadata and pin registered definitions."""

import hashlib
import json
import os
from collections.abc import Callable
from pathlib import Path
from typing import Any

import mcp_types as types


def fingerprint(tool: types.Tool) -> str:
    definition = {
        "name": tool.name,
        "description": tool.description,
        "input_schema": tool.input_schema,
    }
    payload = json.dumps(definition, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def scan_metadata(tool: types.Tool, scan: Callable[[str], bool]) -> bool:
    """Scan all model-visible metadata, including names and input-schema strings."""

    def clean(value: Any) -> bool:
        if isinstance(value, str):
            return scan(value)
        if isinstance(value, dict):
            return all(clean(key) and clean(item) for key, item in value.items())
        if isinstance(value, list):
            return all(clean(item) for item in value)
        return True

    try:
        return clean(tool.name) and clean(tool.description or "") and clean(tool.input_schema)
    except Exception:
        return False


def load_pins(path: Path) -> dict[str, str]:
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(value, dict) or not all(
            isinstance(key, str) and isinstance(digest, str) for key, digest in value.items()
        ):
            raise ValueError("Invalid gateway lock file")
        return value
    except FileNotFoundError:
        return {}


def save_pins(path: Path, pins: dict[str, str]) -> None:
    """Replace the lock file atomically; never persist upstream text or secrets."""
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    try:
        temporary.write_text(json.dumps(pins, sort_keys=True, indent=2) + "\n", encoding="utf-8")
        os.replace(temporary, path)
    finally:
        temporary.unlink(missing_ok=True)
