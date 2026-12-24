"""Download the pinned models of the v5 comparison and record each file's sha256.

    python ai/scripts/download_models.py [--only NAME ...]

Reads ai/config/models_v5.yaml, writes the files to ai/models/<owner>--<name>/ (git-ignored) and
their hashes to ai/data/MODELS_v5.json. Only the listed files are fetched: weights, config and
tokenizer. A model's own Python code is saved to be read; nothing here runs it.
"""

import argparse
import json
import sys
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from baselines import download  # noqa: E402
from common import AI, load_config  # noqa: E402
from split import file_sha256  # noqa: E402

MANIFEST = AI / "data" / "MODELS_v5.json"


def to_download(config: dict) -> dict[str, dict]:
    return {name: spec for name, spec in config["models"].items() if "repo" in spec}


def fetch(item: tuple[str, dict]) -> tuple[str, dict]:
    name, spec = item
    folder = download(spec)
    files = {
        f: {"bytes": (folder / f).stat().st_size, "sha256": file_sha256(folder / f)}
        for f in spec["files"]
    }
    print(f"{name}: {sum(d['bytes'] for d in files.values()) / 1e6:,.0f} MB", flush=True)
    return name, {k: spec[k] for k in ("repo", "revision", "license")} | {"files": files}


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--only", nargs="*", help="names from models_v5.yaml")
    args = parser.parse_args()
    models = to_download(load_config("models_v5.yaml"))
    chosen = {n: s for n, s in models.items() if not args.only or n in args.only}
    if unknown := set(args.only or []) - set(models):
        sys.exit(f"Nothing to download for: {', '.join(sorted(unknown))}")
    manifest = json.loads(MANIFEST.read_text(encoding="utf-8")) if MANIFEST.exists() else {}
    with ThreadPoolExecutor(3) as pool:
        manifest |= dict(pool.map(fetch, chosen.items()))
    text = json.dumps(manifest, indent=2, sort_keys=True) + "\n"
    MANIFEST.write_text(text, encoding="utf-8", newline="\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
