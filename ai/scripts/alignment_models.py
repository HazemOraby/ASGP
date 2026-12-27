"""The models of the alignment comparison (ASGP-7, ai/DECISIONS.md section 16).

    python ai/scripts/alignment_models.py download

Downloads every model of ai/config/models_alignment.yaml at its pinned revision into
ai/models/<owner>--<name>/ (git-ignored) and records each file's sha256 in
ai/data/MODELS_alignment.json. No model's own Python code is downloaded or run.
"""

import argparse
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from common import AI, load_config  # noqa: E402
from download import sha256  # noqa: E402

RECORD = AI / "data" / "MODELS_alignment.json"
FILES = ["*.json", "*.txt", "*.jinja", "*.model", "model.safetensors", "*/config.json", "README.md"]


def folder(spec: dict) -> Path:
    return AI / "models" / spec["repo"].replace("/", "--")


def download() -> None:
    from huggingface_hub import snapshot_download

    record = {}
    for name, spec in load_config("models_alignment.yaml")["models"].items():
        target = folder(spec)
        snapshot_download(
            spec["repo"],
            revision=spec["revision"],
            local_dir=target,
            allow_patterns=FILES,
            ignore_patterns=["onnx/*", "openvino/*"],
            token=False,
        )
        paths = [p for p in sorted(target.rglob("*")) if p.is_file() and ".cache" not in p.parts]
        record[name] = {key: spec[key] for key in ("repo", "revision", "license")} | {
            "files": {
                p.relative_to(target).as_posix(): {"bytes": p.stat().st_size, "sha256": sha256(p)}
                for p in paths
            }
        }
        print(name, round(sum(p.stat().st_size for p in paths) / 1e6), "MB", flush=True)
    RECORD.write_text(json.dumps(record, indent=1, sort_keys=True) + "\n", encoding="utf-8")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("action", choices=["download"])
    parser.parse_args()
    download()
