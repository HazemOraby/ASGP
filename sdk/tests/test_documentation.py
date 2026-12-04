"""Keep the SDK reference in sync and run the examples linked from its guides."""

import re
import subprocess
import sys
from pathlib import Path

import asgp_sdk
import pytest

SDK = Path(__file__).resolve().parents[1]
EXAMPLES = sorted((SDK / "examples").glob("*.py"))


def test_api_reference_covers_all_exports() -> None:
    reference = (SDK / "docs" / "api-reference.md").read_text(encoding="utf-8")
    names = re.findall(r"^\| `(\w+)` \|", reference, re.MULTILINE)
    assert sorted(names) == sorted(asgp_sdk.__all__)


def test_every_example_is_linked_from_sdk_docs() -> None:
    docs = [SDK / "README.md", *sorted((SDK / "docs").glob("*.md"))]
    linked = {
        match
        for doc in docs
        for match in re.findall(r"examples/(\w+\.py)\)", doc.read_text(encoding="utf-8"))
    }
    assert linked == {example.name for example in EXAMPLES}


@pytest.mark.parametrize("example", EXAMPLES, ids=lambda path: path.stem)
def test_documented_example_runs(example: Path, tmp_path: Path) -> None:
    result = subprocess.run(
        [sys.executable, str(example)], cwd=tmp_path, capture_output=True, text=True, timeout=90
    )
    assert result.returncode == 0, result.stdout + result.stderr
