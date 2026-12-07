"""ASGP-31: package metadata, license, typing markers, single-sourced versions, release helpers.

Building and installing the wheels into clean virtualenvs is done by
``python scripts/packaging.py build|check|smoke`` (CI job ``packages``); these tests keep the
inputs of that pipeline correct.
"""

import importlib.util
import sys
import tomllib
from pathlib import Path

import asgp_gateway
import asgp_sdk
import pytest
from packaging.requirements import Requirement

ROOT = Path(__file__).resolve().parents[2]
PROJECTS = {"asgp-sdk": ROOT / "sdk", "asgp-gateway": ROOT / "gateway"}


def load_packaging_script():
    spec = importlib.util.spec_from_file_location("asgp_packaging", ROOT / "scripts/packaging.py")
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


packaging_script = load_packaging_script()


def project(name: str) -> dict:
    return tomllib.loads((PROJECTS[name] / "pyproject.toml").read_text(encoding="utf-8"))


@pytest.mark.parametrize("name", PROJECTS)
def test_metadata_is_complete(name: str) -> None:
    data = project(name)
    meta = data["project"]
    module = name.replace("-", "_")
    assert meta["name"] == name
    assert meta["license"] == "MIT"
    assert meta["authors"] == [{"name": "ASGP team"}]  # no personal data in package metadata
    assert (PROJECTS[name] / meta["readme"]).is_file()
    assert meta["keywords"] and {"Repository", "Changelog", "Releases"} <= set(meta["urls"])
    classifiers = set(meta["classifiers"])
    versions = {f"Programming Language :: Python :: 3.{minor}" for minor in (11, 12, 13, 14)}
    assert versions | {"Typing :: Typed"} <= classifiers
    assert not any(c.startswith("License ::") for c in classifiers)  # PEP 639: expression only
    assert meta["requires-python"] == ">=3.11"
    # the version lives only in the package's __init__.py
    assert "version" not in meta and meta["dynamic"] == ["version"]
    assert data["tool"]["setuptools"]["dynamic"]["version"] == {"attr": f"{module}.__version__"}
    assert data["tool"]["setuptools"]["package-data"] == {module: ["py.typed"]}
    assert (PROJECTS[name] / module / "py.typed").is_file()


def test_one_mit_license_at_the_root() -> None:
    text = (ROOT / "LICENSE").read_text(encoding="utf-8")
    assert text.startswith("MIT License") and "ASGP team" in text
    assert not (ROOT / "sdk/LICENSE").exists() and not (ROOT / "gateway/LICENSE").exists()


def test_versions_are_single_sourced_and_compatible() -> None:
    assert packaging_script.package_version("asgp-sdk") == asgp_sdk.__version__
    assert packaging_script.package_version("asgp-gateway") == asgp_gateway.__version__
    requirement = next(
        Requirement(dep)
        for dep in project("asgp-gateway")["project"]["dependencies"]
        if dep.startswith("asgp-sdk")
    )
    assert requirement.specifier.contains(asgp_sdk.__version__)


def test_release_tag_must_match_both_versions() -> None:
    packaging_script.check_tag(f"v{asgp_sdk.__version__}")
    with pytest.raises(SystemExit, match="does not match"):
        packaging_script.check_tag("v99.0.0")


def test_release_notes_come_from_the_changelog(tmp_path: Path) -> None:
    notes = packaging_script.release_notes(asgp_sdk.__version__)
    assert "### asgp-sdk" in notes and "### asgp-gateway" in notes

    changelog = tmp_path / "CHANGELOG.md"
    changelog.write_text("# Changelog\n\n## [1.1.0] - 2027-01-02\n\n- b\n\n## [1.0.0]\n\n- a\n")
    assert packaging_script.release_notes("1.1.0", changelog) == "- b\n"
    assert packaging_script.release_notes("1.0.0", changelog) == "- a\n"
    with pytest.raises(SystemExit, match="no entry"):
        packaging_script.release_notes("2.0.0", changelog)


def test_ci_covers_supported_pythons_and_the_wheel_smoke_test() -> None:
    ci = (ROOT / ".github/workflows/ci.yml").read_text(encoding="utf-8")
    release = (ROOT / ".github/workflows/release.yml").read_text(encoding="utf-8")
    # The release tests every supported Python; CI does on main (pull requests run the newest).
    assert 'python-version: ["3.11", "3.12", "3.13", "3.14"]' in release
    assert '\'["3.11", "3.12", "3.13", "3.14"]\'' in ci
    for workflow in (ci, release):
        for step in ("build", "check", "smoke"):
            assert f"python scripts/packaging.py {step}" in workflow
    assert "gh release create" in release and "packaging.py tag" in release
