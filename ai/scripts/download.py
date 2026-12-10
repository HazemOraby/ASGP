"""Download every dataset in ai/config/datasets.yaml at its pinned revision.

    python ai/scripts/download.py [--only NAME ...]

Files go to ai/data/raw/<name>/ (git-ignored). ai/data/MANIFEST.json (committed) records each
file's revision, sha256 and size, so a rebuild on another machine can be checked. A gated
dataset without access (no HF_TOKEN, or its terms not accepted) is recorded as ``pending`` and
the rest still download; unify.py then leaves it out and says so.
"""

import argparse
import hashlib
import json
import os
import sys
import urllib.request
from datetime import UTC, datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from common import AI, RAW, load_config  # noqa: E402

MANIFEST = AI / "data" / "MANIFEST.json"


def sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for block in iter(lambda: handle.read(1 << 20), b""):
            digest.update(block)
    return digest.hexdigest()


def fetch_huggingface(name: str, spec: dict, target: Path) -> list[Path]:
    from huggingface_hub import hf_hub_download

    paths = []
    for filename in spec["files"]:
        local = hf_hub_download(
            spec["repo"],
            filename,
            repo_type="dataset",
            revision=spec["revision"],
            local_dir=target,
            token=os.environ.get("HF_TOKEN") or None,
        )
        paths.append(Path(local))
    return paths


def fetch_github(name: str, spec: dict, target: Path) -> list[Path]:
    paths = []
    for filename in spec["files"]:
        url = f"https://raw.githubusercontent.com/{spec['repo']}/{spec['revision']}/{filename}"
        local = target / filename
        local.parent.mkdir(parents=True, exist_ok=True)
        if not local.exists():
            with urllib.request.urlopen(url, timeout=120) as response:  # noqa: S310 (pinned https URL)
                local.write_bytes(response.read())
        paths.append(local)
    return paths


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--only", nargs="*", help="dataset names to download (default: all)")
    args = parser.parse_args()
    config = load_config()
    manifest = json.loads(MANIFEST.read_text(encoding="utf-8")) if MANIFEST.exists() else {}
    manifest.setdefault("datasets", {})
    for name, spec in config["datasets"].items():
        if args.only and name not in args.only:
            continue
        if spec["source"] in ("local", "generated"):
            continue
        target = RAW / name
        entry = {key: spec[key] for key in ("source", "repo", "revision", "license", "role")}
        try:
            fetch = fetch_huggingface if spec["source"] == "huggingface" else fetch_github
            paths = fetch(name, spec, target)
        except Exception as error:  # a gated or unreachable dataset must not stop the others
            if not spec.get("gated"):
                raise
            entry["status"] = "pending"
            entry["reason"] = (
                f"{type(error).__name__}: accept the terms on Hugging Face, set HF_TOKEN"
            )
            print(f"{name}: pending ({entry['reason']})")
        else:
            entry["status"] = "downloaded"
            entry["files"] = {
                path.relative_to(target).as_posix(): {
                    "sha256": sha256(path),
                    "bytes": path.stat().st_size,
                }
                for path in paths
            }
            print(f"{name}: {len(paths)} file(s)")
        entry["checked_at"] = datetime.now(UTC).date().isoformat()
        manifest["datasets"][name] = entry
    MANIFEST.parent.mkdir(parents=True, exist_ok=True)
    MANIFEST.write_text(json.dumps(manifest, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
