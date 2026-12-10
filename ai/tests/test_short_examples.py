"""ASGP-6 short examples: the script-made benign arguments and the two short-attack datasets."""

import json
import sys
from pathlib import Path

import yaml

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))

import argument_strings  # noqa: E402

AI = Path(__file__).resolve().parents[1]


def test_arguments_are_repeatable_distinct_and_short() -> None:
    first = argument_strings.generate(500, seed=7)
    assert first == argument_strings.generate(500, seed=7)
    assert first != argument_strings.generate(500, seed=8)
    texts = [text.lower() for _, text in first]
    assert len(set(texts)) == len(texts)
    assert max(len(text.split()) for text in texts) <= 8
    assert {kind for kind, _ in first} == {kind for kind, _, _ in argument_strings.MAKERS}


def test_arguments_never_share_an_identifier_with_the_lab() -> None:
    lab = argument_strings.lab_identifiers()
    assert "review.internal" in lab  # the host the first model called an attack
    assert all(
        not any(token in text.lower() for token in lab)
        for _, text in argument_strings.generate(3000, seed=1, exclude=lab)
    )


def test_lab_identifiers_read_nested_strings(tmp_path: Path) -> None:
    path = tmp_path / "scenarios.json"
    path.write_text(
        json.dumps([{"parameters": {"to": "Bob@Example.test", "path": "__LAB__/inbox/a.txt"}}]),
        encoding="utf-8",
    )
    assert argument_strings.lab_identifiers(path) == {"bob@example.test", "inbox/a.txt"}


def test_the_new_datasets_are_pinned_and_locked() -> None:
    config = yaml.safe_load((AI / "config" / "datasets.yaml").read_text(encoding="utf-8"))
    sets = config["datasets"]
    for name in ("deepset_injections", "gandalf"):
        assert len(sets[name]["revision"]) == 40
        assert sets[name]["license"] in ("Apache-2.0", "MIT")
    assert sets["arguments"]["source"] == "generated"
    locked = json.loads((AI / "data" / "splits" / "LOCKED.json").read_text(encoding="utf-8"))
    for name in ("deepset_test", "gandalf_test", "arguments_test"):
        assert locked["locked"][name]["rows"] > 0
