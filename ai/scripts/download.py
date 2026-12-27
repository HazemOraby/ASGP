"""Download every dataset in ai/config/datasets.yaml at its pinned revision.

    python ai/scripts/download.py [--only NAME ...] [--config datasets_v5.yaml]

Files go to ai/data/raw/<name>/ (git-ignored). ai/data/MANIFEST.json (committed) records each
file's revision, sha256 and size, so a rebuild on another machine can be checked; another config
file gets its own manifest (datasets_v5.yaml -> MANIFEST_v5.json). A gated
dataset without access (no HF_TOKEN, or its terms not accepted) is recorded as ``pending`` and
the rest still download; unify.py then leaves it out and says so.
"""

import argparse
import fnmatch
import hashlib
import json
import os
import sys
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from common import AI, RAW, load_config  # noqa: E402

MANIFEST = AI / "data" / "MANIFEST.json"


def manifest_path(config: str) -> Path:
    """``datasets.yaml`` -> MANIFEST.json, ``datasets_v5.yaml`` -> MANIFEST_v5.json."""
    suffix = Path(config).stem.removeprefix("datasets")
    return MANIFEST.with_name(f"MANIFEST{suffix}.json")


def sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for block in iter(lambda: handle.read(1 << 20), b""):
            digest.update(block)
    return digest.hexdigest()


def matching(patterns: list[str], names: list[str]) -> list[str]:
    """The names to download; a pattern (``*``) that matches nothing is an error."""
    found: list[str] = []
    for pattern in patterns:
        hits = sorted(n for n in names if fnmatch.fnmatchcase(n, pattern))
        if not hits:
            raise ValueError(f"no file matches {pattern}")
        found += [n for n in hits if n not in found]
    return found


def fetch_huggingface(name: str, spec: dict, target: Path) -> list[Path]:
    from huggingface_hub import HfApi, hf_hub_download

    token = os.environ.get("HF_TOKEN") or None
    files = spec["files"]
    if any("*" in f for f in files):
        names = HfApi().list_repo_files(
            spec["repo"], repo_type="dataset", revision=spec["revision"], token=token
        )
        files = matching(files, names)

    def fetch(filename: str) -> Path:
        return Path(
            hf_hub_download(
                spec["repo"],
                filename,
                repo_type="dataset",
                revision=spec["revision"],
                local_dir=target,
                token=token,
            )
        )

    with ThreadPoolExecutor(8) as pool:
        return list(pool.map(fetch, files))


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
    parser.add_argument("--config", default="datasets.yaml", help="file in ai/config/")
    args = parser.parse_args()
    config = load_config(args.config)
    target_file = manifest_path(args.config)
    manifest = json.loads(target_file.read_text(encoding="utf-8")) if target_file.exists() else {}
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
    target_file.parent.mkdir(parents=True, exist_ok=True)
    target_file.write_text(json.dumps(manifest, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
