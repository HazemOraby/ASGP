"""Build, check and smoke-test the asgp-sdk and asgp-gateway distributions (ASGP-31).

Used by CI and by the release workflow, and runnable locally::

    python scripts/packaging.py build            # sdists + wheels into dist/
    python scripts/packaging.py check            # twine check, py.typed, LICENSE, versions
    python scripts/packaging.py smoke            # install the wheels into clean venvs
    python scripts/packaging.py tag v0.1.0       # the tag must match both package versions
    python scripts/packaging.py notes 0.1.0      # the CHANGELOG section for a release

The repository keeps a single ``LICENSE`` at its root. Setuptools only packages files inside a
project directory, so ``build`` copies it into ``sdk/`` and ``gateway/`` for the build and
removes the copies afterwards (they are git-ignored).
"""

import argparse
import ast
import os
import re
import shutil
import subprocess
import sys
import tempfile
import venv
import zipfile
from email import message_from_bytes
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
PACKAGES = {"asgp-sdk": ("sdk", "asgp_sdk"), "asgp-gateway": ("gateway", "asgp_gateway")}


def package_version(name: str) -> str:
    """``__version__`` of a package, read from its source without importing it."""
    folder, module = PACKAGES[name]
    tree = ast.parse((ROOT / folder / module / "__init__.py").read_text(encoding="utf-8"))
    for node in tree.body:
        if (
            isinstance(node, ast.Assign)
            and any(isinstance(t, ast.Name) and t.id == "__version__" for t in node.targets)
            and isinstance(node.value, ast.Constant)
        ):
            return str(node.value.value)
    raise SystemExit(f"{module}/__init__.py has no literal __version__")


def wheel_name(name: str, dist: Path) -> Path:
    module = PACKAGES[name][1]
    matches = sorted(dist.glob(f"{module}-{package_version(name)}-*.whl"))
    if len(matches) != 1:
        raise SystemExit(f"Expected one {module} wheel in {dist}, found {len(matches)}")
    return matches[0]


def run(*command: str | Path, cwd: Path | None = None) -> None:
    print("+", " ".join(str(part) for part in command), flush=True)
    subprocess.run([str(part) for part in command], check=True, cwd=cwd)


def build(dist: Path) -> None:
    dist.mkdir(parents=True, exist_ok=True)
    for folder, _ in PACKAGES.values():
        copy = ROOT / folder / "LICENSE"
        created = not copy.exists()
        shutil.copyfile(ROOT / "LICENSE", copy)
        try:
            run(
                sys.executable, "-m", "build", "--sdist", "--wheel", "--outdir", dist, ROOT / folder
            )
        finally:
            if created:
                copy.unlink()


def check(dist: Path) -> None:
    files = sorted(dist.glob("*.whl")) + sorted(dist.glob("*.tar.gz"))
    run(sys.executable, "-m", "twine", "check", "--strict", *files)
    for name, (_, module) in PACKAGES.items():
        wheel = wheel_name(name, dist)
        with zipfile.ZipFile(wheel) as archive:
            names = archive.namelist()
            if name == "asgp-sdk":
                metadata_path = next(path for path in names if path.endswith(".dist-info/METADATA"))
                metadata = message_from_bytes(archive.read(metadata_path))
                readme = (ROOT / "sdk" / "README.md").read_text(encoding="utf-8")
                description = metadata.get_payload(decode=True).decode("utf-8")
                if metadata["Description-Content-Type"] != "text/markdown" or (
                    description.splitlines() != readme.splitlines()
                ):
                    raise SystemExit(f"{wheel.name} does not contain the SDK README as Markdown")
        required = {f"{module}/py.typed"}
        missing = [path for path in required if path not in names]
        if not any(path.endswith(".dist-info/licenses/LICENSE") for path in names):
            missing.append("dist-info/licenses/LICENSE")
        if missing:
            raise SystemExit(f"{wheel.name} is missing {', '.join(missing)}")
        print(f"ok {wheel.name}: py.typed and LICENSE present")


def _venv_python(directory: Path) -> Path:
    scripts = directory / ("Scripts" if os.name == "nt" else "bin")
    return scripts / ("python.exe" if os.name == "nt" else "python")


def smoke(dist: Path) -> None:
    """Install the wheels the documented way into clean virtualenvs, outside the checkout."""
    dist = dist.resolve()
    sdk, gateway = wheel_name("asgp-sdk", dist), wheel_name("asgp-gateway", dist)
    with tempfile.TemporaryDirectory(prefix="asgp-smoke-") as tmp:
        work = Path(tmp)
        # 1. The SDK on its own.
        venv.create(work / "sdk-env", with_pip=True)
        python = _venv_python(work / "sdk-env")
        run(python, "-m", "pip", "install", "--quiet", sdk)
        run(
            python,
            "-I",
            "-c",
            "import asgp_sdk, importlib.resources as r, sys; from pathlib import Path; "
            f"assert asgp_sdk.__version__ == {package_version('asgp-sdk')!r}; "
            "assert Path(asgp_sdk.__file__).resolve().is_relative_to(Path(sys.prefix).resolve()); "
            "assert r.files('asgp_sdk').joinpath('py.typed').is_file(); "
            "print('asgp_sdk', asgp_sdk.__version__)",
            cwd=work,
        )
        # Exercise the documented flow against a local backend installed from its own wheel.
        # The backend wheel is a test dependency, so keep it out of the release artifacts.
        run(
            python,
            "-m",
            "pip",
            "wheel",
            "--quiet",
            "--no-deps",
            "--wheel-dir",
            work,
            ROOT / "backend",
            cwd=work,
        )
        backend = next(work.glob("asgp_backend-*.whl"))
        run(python, "-m", "pip", "install", "--quiet", backend, cwd=work)
        quickstart = work / "quickstart.py"
        shutil.copyfile(ROOT / "sdk" / "examples" / "quickstart.py", quickstart)
        run(python, "-I", quickstart, cwd=work)

        # 2. The gateway without a checkout: both release wheels, nothing else from the repo.
        venv.create(work / "gateway-env", with_pip=True)
        python = _venv_python(work / "gateway-env")
        run(python, "-m", "pip", "install", "--quiet", sdk, gateway)
        run(
            python,
            "-c",
            "import asgp_gateway, asgp_sdk; "
            f"assert asgp_gateway.__version__ == {package_version('asgp-gateway')!r}; "
            "print('asgp_gateway', asgp_gateway.__version__)",
            cwd=work,
        )
        executable = python.parent / ("asgp-gateway.exe" if os.name == "nt" else "asgp-gateway")
        run(executable, "--help", cwd=work)


def check_tag(tag: str) -> None:
    versions = {name: package_version(name) for name in PACKAGES}
    wrong = {name: version for name, version in versions.items() if f"v{version}" != tag}
    if wrong:
        raise SystemExit(f"Tag {tag} does not match package versions {versions}")
    print(f"ok {tag} matches {versions}")


def release_notes(version: str, changelog: Path = ROOT / "CHANGELOG.md") -> str:
    """The body of ``## [version]`` in the changelog (without the heading)."""
    text = changelog.read_text(encoding="utf-8")
    match = re.search(
        rf"^## \[{re.escape(version)}\][^\n]*\n(.*?)(?=^## \[|\Z)", text, re.DOTALL | re.MULTILINE
    )
    if match is None or not match.group(1).strip():
        raise SystemExit(f"CHANGELOG.md has no entry for {version}")
    return match.group(1).strip() + "\n"


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    sub = parser.add_subparsers(dest="command", required=True)
    for command in ("build", "check", "smoke"):
        sub.add_parser(command).add_argument("--dist", type=Path, default=ROOT / "dist")
    sub.add_parser("tag").add_argument("tag")
    sub.add_parser("notes").add_argument("version")
    args = parser.parse_args(argv)
    if args.command == "build":
        build(args.dist)
    elif args.command == "check":
        check(args.dist)
    elif args.command == "smoke":
        smoke(args.dist)
    elif args.command == "tag":
        check_tag(args.tag)
    else:
        sys.stdout.write(release_notes(args.version))


if __name__ == "__main__":
    main()
