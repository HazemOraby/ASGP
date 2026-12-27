"""ASGP-6: scripts/fetch_model.py installs the model only when every hash matches."""

import hashlib
import importlib.util
import json
import shutil
import zipfile
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]


def load_script():
    spec = importlib.util.spec_from_file_location(
        "fetch_model", ROOT / "scripts" / "fetch_model.py"
    )
    module = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(module)
    return module


fetch = load_script()


def digest(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def bundle(tmp_path: Path, *, extra: str | None = None, onnx_sha: str | None = None):
    """A release zip and the manifest that matches it."""
    model = b"onnx model bytes"
    files = {
        "model.onnx": model,
        "tokenizer.json": b'{"tokenizer": true}',
        "calibration.json": json.dumps(
            {
                "temperature": 1.5,
                "t_review": 0.01,
                "t_block": 0.1,
                "onnx_sha256": onnx_sha or digest(model),
            }
        ).encode(),
    }
    archive = tmp_path / "asset.zip"
    with zipfile.ZipFile(archive, "w") as out:
        for name, data in files.items():
            out.writestr(name, data)
        if extra:
            out.writestr(extra, b"surprise")
    manifest = {
        "url": "https://github.com/example/releases/download/v1/asset.zip",
        "asset_sha256": digest(archive.read_bytes()),
        "files": {name: digest(data) for name, data in files.items()},
    }
    path = tmp_path / "manifest.json"
    path.write_text(json.dumps(manifest), encoding="utf-8")
    return archive, manifest, path


def test_a_matching_asset_is_installed(tmp_path: Path) -> None:
    archive, _, manifest = bundle(tmp_path)
    target = tmp_path / "model"
    assert (
        fetch.main(["--zip", str(archive), "--manifest", str(manifest), "--target", str(target)])
        == 0
    )
    assert sorted(p.name for p in target.iterdir()) == sorted(fetch.FILES)
    assert not list(tmp_path.glob(".fetch-*"))  # the staging folder is gone


def test_the_download_goes_through_the_same_checks(tmp_path: Path, monkeypatch) -> None:
    archive, _, manifest = bundle(tmp_path)
    fetched: list[str] = []

    def fake_download(url: str, target: Path) -> None:
        fetched.append(url)
        shutil.copy(archive, target)

    monkeypatch.setattr(fetch, "download", fake_download)
    target = tmp_path / "model"
    assert fetch.main(["--manifest", str(manifest), "--target", str(target)]) == 0
    assert fetched == ["https://github.com/example/releases/download/v1/asset.zip"]
    assert (target / "model.onnx").read_bytes() == b"onnx model bytes"


@pytest.mark.parametrize(
    "spoil",
    [
        lambda m: m.update(asset_sha256="0" * 64),  # a different asset
        lambda m: m["files"].update({"model.onnx": "0" * 64}),  # a file inside differs
        lambda m: m["files"].update({"calibration.json": "0" * 64}),
    ],
)
def test_a_hash_mismatch_installs_nothing(tmp_path: Path, spoil) -> None:
    archive, manifest, path = bundle(tmp_path)
    spoil(manifest)
    path.write_text(json.dumps(manifest), encoding="utf-8")
    target = tmp_path / "model"
    assert (
        fetch.main(["--zip", str(archive), "--manifest", str(path), "--target", str(target)]) == 1
    )
    assert not target.exists()
    assert not list(tmp_path.glob(".fetch-*"))


def test_an_extra_file_in_the_asset_is_refused(tmp_path: Path) -> None:
    archive, _, manifest = bundle(tmp_path, extra="../outside.txt")
    target = tmp_path / "model"
    assert (
        fetch.main(["--zip", str(archive), "--manifest", str(manifest), "--target", str(target)])
        == 1
    )
    assert not target.exists() and not (tmp_path / "outside.txt").exists()


def test_a_calibration_made_for_another_model_is_refused(tmp_path: Path) -> None:
    archive, _, manifest = bundle(tmp_path, onnx_sha="f" * 64)
    target = tmp_path / "model"
    assert (
        fetch.main(["--zip", str(archive), "--manifest", str(manifest), "--target", str(target)])
        == 1
    )
    assert not target.exists()


def test_an_earlier_install_is_replaced_but_no_other_folder(tmp_path: Path) -> None:
    archive, _, manifest = bundle(tmp_path)
    earlier = tmp_path / "model"
    earlier.mkdir()
    (earlier / "model.onnx").write_bytes(b"old")
    args = ["--zip", str(archive), "--manifest", str(manifest)]
    assert fetch.main([*args, "--target", str(earlier)]) == 0
    assert (earlier / "model.onnx").read_bytes() == b"onnx model bytes"

    unrelated = tmp_path / "documents"
    unrelated.mkdir()
    (unrelated / "thesis.docx").write_bytes(b"keep me")
    assert fetch.main([*args, "--target", str(unrelated)]) == 1
    assert (unrelated / "thesis.docx").read_bytes() == b"keep me"


def test_an_unpublished_release_is_not_downloaded(tmp_path: Path, monkeypatch, capsys) -> None:
    archive, manifest, path = bundle(tmp_path)
    path.write_text(json.dumps({**manifest, "published": False, "note": "pending"}), "utf-8")
    monkeypatch.setattr(fetch, "download", lambda url, target: pytest.fail("downloaded"))
    target = tmp_path / "model"
    assert fetch.main(["--manifest", str(path), "--target", str(target)]) == 1
    assert "--zip" in capsys.readouterr().err and not target.exists()
    # A copy the team hands over still installs, through the same checks.
    assert (
        fetch.main(["--zip", str(archive), "--manifest", str(path), "--target", str(target)]) == 0
    )


def test_a_failed_download_installs_nothing(tmp_path: Path, monkeypatch) -> None:
    import urllib.error

    _, _, manifest = bundle(tmp_path)

    def refuse(url: str, target: Path) -> None:
        raise urllib.error.HTTPError(url, 404, "Not Found", None, None)  # type: ignore[arg-type]

    monkeypatch.setattr(fetch, "download", refuse)
    target = tmp_path / "model"
    assert fetch.main(["--manifest", str(manifest), "--target", str(target)]) == 1
    assert not target.exists()


def test_the_manifest_must_be_https_and_list_the_three_files(tmp_path: Path) -> None:
    _, manifest, path = bundle(tmp_path)
    for spoil in ({"url": "http://example.com/a.zip"}, {"files": {"model.onnx": "0" * 64}}):
        path.write_text(json.dumps({**manifest, **spoil}), encoding="utf-8")
        with pytest.raises(fetch.FetchError):
            fetch.load_manifest(path)


def test_the_committed_manifest_is_valid() -> None:
    manifest = fetch.load_manifest()
    assert all(len(value) == 64 for value in manifest["files"].values())
    assert len(manifest["asset_sha256"]) == 64
    calibration = json.loads(
        (ROOT / "ai" / "results" / "wolf" / "calibration.json").read_text(encoding="utf-8")
    )
    assert manifest["model"]["checkpoint_sha256"] == calibration["model_sha256"]
