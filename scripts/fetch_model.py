"""Download the injection classifier and check it against the hashes in the repository (ASGP-6).

    python scripts/fetch_model.py [--target DIR] [--zip FILE]

Reads ``ai/config/model_release.json`` (the release asset's URL and SHA-256, and the SHA-256 of
each file inside), downloads the asset, and refuses to continue on any mismatch: nothing is
written to ``--target`` unless every hash matches. ``--zip`` checks a copy you already have
instead of downloading; it is the only way while the manifest says ``"published": false`` (the
asset is not on the release page yet). Then point the backend at the folder:

    ASGP_INJECTION_CLASSIFIER=onnx ASGP_INJECTION_MODEL_DIR=<target>

Only the three expected files are extracted, by name, so the archive cannot write anywhere else.
"""

import argparse
import hashlib
import json
import shutil
import sys
import tempfile
import urllib.error
import urllib.request
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
MANIFEST = ROOT / "ai" / "config" / "model_release.json"
DEFAULT_TARGET = ROOT / "ai" / "models" / "injection-classifier" / "release"
FILES = ("model.onnx", "tokenizer.json", "calibration.json")
CHUNK = 1 << 20


class FetchError(RuntimeError):
    pass


def sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for block in iter(lambda: handle.read(CHUNK), b""):
            digest.update(block)
    return digest.hexdigest()


def load_manifest(path: Path = MANIFEST) -> dict:
    manifest = json.loads(path.read_text(encoding="utf-8"))
    if not str(manifest.get("url", "")).startswith("https://"):
        raise FetchError("The manifest's url must be https")
    if set(manifest.get("files", {})) != set(FILES):
        raise FetchError(f"The manifest must list the hashes of exactly {', '.join(FILES)}")
    return manifest


def download(url: str, target: Path) -> None:
    with urllib.request.urlopen(url, timeout=60) as response, target.open("wb") as out:  # noqa: S310
        shutil.copyfileobj(response, out, CHUNK)


def install(archive: Path, manifest: dict, target: Path) -> Path:
    """Check ``archive`` and the files in it, then move them to ``target`` together."""
    if sha256(archive) != manifest["asset_sha256"]:
        raise FetchError("The downloaded asset's SHA-256 does not match the manifest")
    staged = Path(tempfile.mkdtemp(prefix=".fetch-", dir=target.parent))
    try:
        with zipfile.ZipFile(archive) as bundle:
            names = set(bundle.namelist())
            if names != set(FILES):
                raise FetchError(f"The asset holds {sorted(names)}, expected {list(FILES)}")
            for name in FILES:
                with bundle.open(name) as source, (staged / name).open("wb") as out:
                    shutil.copyfileobj(source, out, CHUNK)
        for name in FILES:
            if sha256(staged / name) != manifest["files"][name]:
                raise FetchError(f"{name} does not match its SHA-256 in the manifest")
        calibration = json.loads((staged / "calibration.json").read_text(encoding="utf-8"))
        if calibration.get("onnx_sha256") != manifest["files"]["model.onnx"]:
            raise FetchError("calibration.json was made for another model.onnx")
        if target.exists():
            # Replace an earlier install only, never a folder holding anything else.
            if not target.is_dir() or {p.name for p in target.iterdir()} - set(FILES):
                raise FetchError(f"{target} exists and is not an earlier model install")
            shutil.rmtree(target)
        staged.rename(target)
    finally:
        shutil.rmtree(staged, ignore_errors=True)
    return target


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--target", type=Path, default=DEFAULT_TARGET)
    parser.add_argument("--zip", type=Path, help="check this file instead of downloading")
    parser.add_argument("--manifest", type=Path, default=MANIFEST)
    args = parser.parse_args(argv)
    manifest = load_manifest(args.manifest)
    target = args.target.resolve()
    target.parent.mkdir(parents=True, exist_ok=True)
    try:
        if args.zip:
            install(args.zip, manifest, target)
        elif not manifest.get("published", True):
            raise FetchError(
                "the release is not published yet "
                f"({manifest.get('note', 'see the manifest')}); get the zip from the team "
                "and run again with --zip FILE"
            )
        else:
            with tempfile.TemporaryDirectory() as temporary:
                archive = Path(temporary) / "asset.zip"
                print(f"Downloading {manifest['url']}")
                download(manifest["url"], archive)
                install(archive, manifest, target)
    except (FetchError, urllib.error.URLError) as error:
        print(f"Refused: {error}. Nothing was installed.", file=sys.stderr)
        return 1
    print(
        f"Installed in {target}: ASGP_INJECTION_CLASSIFIER=onnx ASGP_INJECTION_MODEL_DIR={target}"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
