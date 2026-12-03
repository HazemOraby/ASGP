"""Validate untrusted upstream tool metadata and pin registered definitions."""

import hashlib
import json
import os
from collections.abc import Callable
from pathlib import Path

import mcp_types as types


def fingerprint(tool: types.Tool) -> str:
    definition = {
        "name": tool.name,
        "title": getattr(tool, "title", None),
        "description": tool.description,
        "input_schema": tool.input_schema,
        "output_schema": getattr(tool, "output_schema", None),
        "annotations": getattr(tool, "annotations", None),
    }
    payload = json.dumps(
        definition, sort_keys=True, separators=(",", ":"), ensure_ascii=False, default=str
    )
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def metadata_text(tool: types.Tool) -> str:
    """Return every model-visible definition field as one scanner payload."""
    definition = {
        "name": tool.name,
        "title": getattr(tool, "title", None),
        "description": tool.description,
        "input_schema": tool.input_schema,
        "output_schema": getattr(tool, "output_schema", None),
        "annotations": getattr(tool, "annotations", None),
    }
    # JSON contains object keys too, so instructions split between schema fields stay together.
    return json.dumps(definition, sort_keys=True, ensure_ascii=False, default=str)


def scan_metadata(tool: types.Tool, scan: Callable[[str], bool]) -> bool:
    """Scan all model-visible metadata in a single request where possible."""

    try:
        text = metadata_text(tool)
        chunk_size = 100_000
        overlap = 2_000
        step = chunk_size - overlap
        for start in range(0, len(text), step):
            if not scan(text[start : start + chunk_size]):
                return False
            if start + chunk_size >= len(text):
                break
        return True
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
