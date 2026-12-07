# Releasing asgp-sdk and asgp-gateway

Both packages are released together, with the same version, as wheels and sdists on a GitHub
release. They are not published to PyPI.

## Steps

1. Set the new version in both `sdk/asgp_sdk/__init__.py` and `gateway/asgp_gateway/__init__.py`
   (`__version__`). That is the only place each version is defined. If the SDK's minor version
   changes, update the `asgp-sdk` range in `gateway/pyproject.toml` too.
2. In `CHANGELOG.md`, move the `Unreleased` entries under `## [X.Y.Z] - YYYY-MM-DD` and update
   the links at the bottom.
3. Check locally (needs `pip install -r requirements-dev.txt`):

   ```bash
   python -m pytest -q
   python scripts/packaging.py build
   python scripts/packaging.py check
   python scripts/packaging.py smoke
   python scripts/packaging.py notes X.Y.Z
   ```

4. Merge to `main`, then tag the merge commit and push the tag:

   ```bash
   git tag vX.Y.Z
   git push origin vX.Y.Z
   ```

The `Release` workflow (`.github/workflows/release.yml`) runs the test suite on Python 3.11,
3.12, 3.13 and 3.14. It checks that the tag matches both package versions, builds the sdists and
wheels, runs `twine check`, installs the wheels into clean virtual environments, and creates the
GitHub release with the changelog section as its notes. If any step fails, nothing is published.

## What `scripts/packaging.py` checks

- `twine check --strict` on every sdist and wheel.
- Each wheel contains `py.typed` and the MIT `LICENSE`. The repository keeps one `LICENSE` at its
  root, and the build copies it into each package for the duration of the build.
- In clean virtual environments outside the checkout: `asgp-sdk` installs on its own, and
  `asgp-gateway` installs from the two release wheels and runs `asgp-gateway --help`.
