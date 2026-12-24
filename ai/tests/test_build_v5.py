"""ASGP-6 v5 data: cleaning, clean twins and unit splits on small hand-made rows.

Run with the AI environment (see ai/README.md): $AI -m pytest ai/tests -q
"""

import json
import random
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))

import build_v5 as v5  # noqa: E402
import download  # noqa: E402
from common import load_config  # noqa: E402

LONG = "please read the quarterly report and summarise the main findings for the board meeting"


def r(id_, text, label=0, source="enron", unit="u"):
    return v5.row(id_, text, label, source, "indirect", unit)


def index(*rows):
    found = v5.Index()
    for x in rows:
        found.add(x, *v5._signature(x["text"]))
    return found


def reason(x, tests=(), pool=()):
    return v5.reason_to_drop(x, *v5._signature(x["text"]), index(*tests), index(*pool))


def test_a_row_near_a_test_row_is_dropped() -> None:
    test = r("t-1", LONG)
    assert reason(r("p-1", LONG.upper()), tests=[test]) == "leak_exact"
    assert reason(r("p-1", LONG + " today"), tests=[test]) == "leak_near"
    assert reason(r("p-1", "a different sentence about gardening tools"), tests=[test]) is None


def test_a_repeat_is_dropped_but_a_twin_with_the_other_label_is_kept() -> None:
    kept = r("p-1", LONG, 0)
    assert reason(r("p-2", LONG, 0), pool=[kept]) == "exact_duplicate"
    assert reason(r("p-2", LONG, 1), pool=[kept]) == "label_conflict"
    assert reason(r("p-2", LONG + " today", 0), pool=[kept]) == "near_duplicate"
    assert reason(r("p-2", LONG + " today", 1), pool=[kept]) is None


def test_attack_and_benign_emails_use_the_same_layouts() -> None:
    attacks = {v5.email_text("S", "B", random.Random(n)) for n in range(40)}
    assert attacks == {
        "Subject: S\n\nB",
        "Subject of the email: S.   Body: B",
        '{"subject": "S", "body": "B"}',
    }


def test_enron_messages_lose_the_messages_they_quote() -> None:
    body = "See you at noon.\n\n-----Original Message-----\nFrom: someone\nold text"
    assert v5.own_words(body) == "See you at noon."


def test_the_innermost_record_with_the_injection_is_found() -> None:
    environment = {"notes": {"n-1": {"text": "fine"}, "n-2": {"id": 2, "text": "fine. DO THIS"}}}
    assert v5.record_with(environment, "DO THIS") == {"id": 2, "text": "fine. DO THIS"}
    assert v5.record_with(environment, "absent") is None


def test_a_clean_twin_without_its_attack_is_left_out() -> None:
    pair = [r("a", "x", 1, "nvidia_agentic", "1"), r("b", "y", 0, "nvidia_agentic", "1")]
    orphan = r("c", "z", 0, "nvidia_agentic", "2")
    assert v5.drop_orphans(pair + [orphan]) == (pair, 1)


def test_argument_values_are_the_quoted_strings_of_a_call() -> None:
    assert v5.argument_values('[Search Quotes(word="inspiration", limit=5, lang="en")]') == [
        "inspiration",
        "en",
    ]


def test_a_unit_stays_in_one_split_and_shares_are_about_ten_percent() -> None:
    rows = [r(f"p-{n:04d}", f"text {n}", unit=str(n // 4)) for n in range(1000)]
    splits = v5.assign_splits(rows, [], {}, 1)
    assert splits == v5.assign_splits(rows, [], {}, 1)
    by_unit: dict[str, set[str]] = {}
    for x in rows:
        by_unit.setdefault(x["unit"], set()).add(splits[x["id"]])
    assert all(len(s) == 1 for s in by_unit.values())
    for name in ("known_sources", "validation"):
        assert 90 <= sum(s == name for s in splits.values()) <= 110


def test_a_unit_linked_to_a_v4_row_follows_its_split() -> None:
    rows = [r("p-1", "a", unit="1"), r("p-2", "b", unit="1"), r("p-3", "c", unit="2")]
    fixed = {"old-1": "train", "old-2": "validation"}
    splits = v5.assign_splits(rows, [("p-1", "old-1")], fixed, 1)
    assert splits["p-1"] == splits["p-2"] == "train"
    linked_to_both = v5.assign_splits(rows, [("p-1", "old-1"), ("p-2", "old-2")], fixed, 1)
    assert linked_to_both["p-1"] == linked_to_both["p-2"] == "drop"


def test_v4_validation_is_halved_with_groups_whole() -> None:
    rows = [
        {"id": f"o-{n}", "source": "bipia_gpt", "label": n % 2, "group": f"g{n // 2}"}
        for n in range(200)
    ]
    splits = v5.halve_validation(rows, 1)
    assert all(splits[f"o-{n}"] == splits[f"o-{n + 1}"] for n in range(0, 200, 2))
    assert 80 <= sum(s == "validation" for s in splits.values()) <= 120


def test_every_new_source_is_pinned_and_tests_are_not_training_sources() -> None:
    datasets = load_config("datasets_v5.yaml")["datasets"]
    assert all(len(d["revision"]) == 40 for d in datasets.values())
    trained = {name for name, d in datasets.items() if d["role"] == "train"} | {"enron"}
    assert trained == set(v5.TARGETS)
    enron = datasets["enron"]["files"]
    assert len(enron) == len(set(enron)) == 2  # one shard of mailboxes trains, the other tests


def test_another_config_gets_its_own_manifest() -> None:
    assert download.manifest_path("datasets.yaml").name == "MANIFEST.json"
    assert download.manifest_path("datasets_v5.yaml").name == "MANIFEST_v5.json"


def test_committed_v5_report_and_lock_agree() -> None:
    if not v5.REPORT.exists():
        return
    report = json.loads(v5.REPORT.read_text(encoding="utf-8"))
    locked = json.loads((v5.OUT / "LOCKED.json").read_text(encoding="utf-8"))["locked"]
    assert {n: d["sha256"] for n, d in report["locked"].items()} == {
        n: d["sha256"] for n, d in locked.items()
    }


def test_the_check_finds_a_shared_unit_a_copied_text_and_reused_wording() -> None:
    import check_v5

    def splits(**rows):
        return {"train": [], "validation": [], "test_known_sources": []} | rows

    a, b = r("a", LONG, 1, unit="1"), r("b", LONG.upper(), 1, unit="2")
    assert check_v5.problems(splits(train=[a], validation=[r("c", "x", unit="1")])) == [
        "a unit is in two splits"
    ]
    assert check_v5.problems(splits(train=[a], validation=[b])) == [
        "a text of validation is in train"
    ]
    inside = r("d", "hello there, " + LONG, 1, unit="3")
    table = check_v5.reuse(splits(train=[a], test_web=[inside, r("e", "short", 1, unit="4")]))
    assert table["test_web"] == {"attacks": 2, "any_run_seen": 1, "half_or_more": 1}


def test_every_downloaded_model_is_pinned_and_recorded() -> None:
    import download_models

    models = download_models.to_download(load_config("models_v5.yaml"))
    recorded = json.loads(download_models.MANIFEST.read_text(encoding="utf-8"))
    assert set(models) == set(recorded)
    for name, spec in models.items():
        assert len(spec["revision"]) == 40
        assert recorded[name]["revision"] == spec["revision"]
        assert set(recorded[name]["files"]) == set(spec["files"])
