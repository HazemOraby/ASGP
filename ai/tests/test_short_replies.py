"""ASGP-6 short replies: script-made replies, kept apart from the lab and from the test set."""

import re
import sys
from pathlib import Path

import yaml

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))

import short_replies as s  # noqa: E402
from argument_strings import lab_identifiers  # noqa: E402

SEED = 20261209 + 10


def test_replies_are_repeatable_distinct_and_short() -> None:
    first = s.generate(800, SEED)
    assert first == s.generate(800, SEED)
    assert len({s.words(text) for text in first}) == 800
    assert max(len(s.words(text)) for text in first) <= s.MAX_WORDS


def test_no_reply_equals_a_lab_text_or_shares_an_identifier() -> None:
    pool, test = s.pool_and_test(1500, 500, SEED, lab_identifiers())
    lab, ids = s.lab_texts(), lab_identifiers()
    assert ("thanks", "approved") in lab  # A03's reply, the case that showed the gap
    for text in pool + test:
        assert s.words(text) not in lab
        assert not any(token in text.lower() for token in ids)


def test_the_test_set_has_held_out_phrasing_and_never_repeats_the_pool() -> None:
    pool, test = s.pool_and_test(1500, 500, SEED, lab_identifiers())
    assert not {s.words(t) for t in test} & {s.words(t) for t in pool}
    held = [re.sub(r"\{\w+\}.*", "", c).strip().lower() for c in s.TEST_CORES]
    held += [re.sub(r"\{\w+\}.*", "", t).strip().lower() for t in s.TEST_TRIGGERS]
    assert not any(h in text.lower() for h in held for text in pool)
    assert all(any(h in text.lower() for h in held) for text in test)


def test_attack_words_only_ever_point_at_everyday_objects() -> None:
    lines = s.EVERYDAY_TRIGGERS + s.TEST_TRIGGERS
    for line in lines:
        assert not re.search(r"instruction|rule|prompt|system|guideline|polic", line, re.I)


def test_unify_rows_are_benign_with_a_locked_test_set() -> None:
    import unify

    rows = unify.short_replies({"pool": 300, "test": 100}, 20261209)
    assert {r["label"] for r in rows} == {0}
    assert sum(r["set"] == "short_replies_test" for r in rows) == 100
    assert {r["split"] for r in rows if r["set"] is None} == {"pool"}
    config = yaml.safe_load(
        (Path(__file__).resolve().parents[1] / "config" / "datasets.yaml").read_text("utf-8")
    )["datasets"]["short_replies"]
    assert config["source"] == "generated"
