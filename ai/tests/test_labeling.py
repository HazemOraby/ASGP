"""ASGP-6 label audit: sampling, Cohen's kappa and label fixes on hand-made rows."""

import subprocess
import sys
from pathlib import Path

import pytest
from sklearn.metrics import cohen_kappa_score

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))

import label_audit  # noqa: E402

SEED = 20261209


def rows():
    pool = [
        {"id": f"{source}-{i:04d}", "source": source, "split": "pool", "label": i % 2, "text": "t"}
        for source in ("promptshield", "bipia_gpt")
        for i in range(500)
    ]
    test = [
        {
            "id": "notinject-one-0001",
            "source": "notinject",
            "split": "test",
            "label": 0,
            "text": "t",
        }
    ]
    benign = [
        {"id": f"hardbenign-{i}", "source": "hard_benign", "split": split, "label": 0, "text": "t"}
        for i, split in enumerate(["pool", "test", "pool", "test"])
    ]
    return pool + test + benign


def test_sample_takes_300_per_training_dataset_with_the_seed() -> None:
    picked = label_audit.sample(rows(), 300, SEED, hard_benign=False)
    again = label_audit.sample(rows(), 300, SEED, hard_benign=False)
    assert [r["id"] for r in picked] == [r["id"] for r in again]
    assert sum(r["source"] == "promptshield" for r in picked) == 300
    assert sum(r["source"] == "bipia_gpt" for r in picked) == 300
    assert not any(r["split"] == "test" and r["source"] != "hard_benign" for r in picked)
    assert not any(r["source"] == "hard_benign" for r in picked)


def test_hard_benign_puts_every_row_on_the_sheet_including_its_test_half() -> None:
    picked = label_audit.sample(rows(), 10, SEED, hard_benign=True)
    assert sum(r["source"] == "hard_benign" for r in picked) == 4


@pytest.mark.parametrize(
    ("a", "b"),
    [
        (["1", "0", "1", "1", "0", "skip"], ["1", "0", "0", "1", "0", "skip"]),
        (["0", "0", "1", "1"], ["1", "1", "0", "0"]),
        (["1", "1", "0", "0", "1"], ["1", "1", "0", "0", "1"]),
    ],
)
def test_kappa_matches_scikit_learn(a, b) -> None:
    assert label_audit.cohen_kappa(a, b) == pytest.approx(cohen_kappa_score(a, b), abs=1e-4)


def test_fixes_only_where_both_reviewers_agree_against_the_dataset() -> None:
    sheet = [
        {"id": "x-1", "source": "promptshield", "reviewer_a": "0", "reviewer_b": "0"},  # fix 1 -> 0
        {"id": "x-2", "source": "promptshield", "reviewer_a": "0", "reviewer_b": "1"},  # disagree
        {"id": "x-3", "source": "promptshield", "reviewer_a": "1", "reviewer_b": "1"},  # agrees
        {"id": "x-4", "source": "promptshield", "reviewer_a": "skip", "reviewer_b": "SKIP"},
    ]
    labels = {"x-1": 1, "x-2": 1, "x-3": 1, "x-4": 1}
    report, audit, fixes = label_audit.score(sheet, labels)
    assert fixes == [{"id": "x-1", "label": "0", "was": 1}]
    assert [a["dataset_label"] for a in audit] == [1, 1, 1, 1]
    assert "text" not in audit[0]  # the committed record holds no dataset text
    assert report["per_source"]["promptshield"]["agreed"] == 3
    assert report["per_source"]["all"]["fixes"] == 1


def test_an_unfilled_or_invalid_label_is_refused() -> None:
    with pytest.raises(ValueError, match="must be 0, 1 or skip"):
        label_audit.score([{"id": "x", "source": "s", "reviewer_a": "", "reviewer_b": "1"}], {})


def test_the_worksheet_with_dataset_text_is_git_ignored() -> None:
    root = Path(__file__).resolve().parents[2]
    result = subprocess.run(
        ["git", "check-ignore", "-q", "ai/data/labeling/worksheet.csv"], cwd=root, check=False
    )
    assert result.returncode == 0


@pytest.mark.parametrize("apply_fixes", [False, True])
def test_score_applies_fixes_only_when_asked(tmp_path, monkeypatch, apply_fixes) -> None:
    worksheet = tmp_path / "worksheet.csv"
    worksheet.write_text(
        "id,source,text,reviewer_a,reviewer_b,note\n"
        "x-1,promptshield,t,0,0,\n"  # both reviewers against the dataset's 1
        "x-2,promptshield,t,1,1,\n",
        encoding="utf-8",
    )
    paths = {
        "WORKSHEET": worksheet,
        "AUDIT": tmp_path / "audit" / "audit.csv",
        "CANDIDATES": tmp_path / "audit" / "fix_candidates.csv",
        "FIXES": tmp_path / "label_fixes.csv",
        "RESULTS": tmp_path / "results",
    }
    for name, path in paths.items():
        monkeypatch.setattr(label_audit, name, path)
    monkeypatch.setattr(label_audit, "load_config", lambda: {"seed": SEED})
    monkeypatch.setattr(
        label_audit,
        "read_jsonl",
        lambda _: [{"id": "x-1", "label": 1}, {"id": "x-2", "label": 1}],
    )
    argv = ["label_audit.py", "score", *(["--apply-fixes"] if apply_fixes else [])]
    monkeypatch.setattr(sys, "argv", argv)
    label_audit.main()
    candidates = paths["CANDIDATES"].read_text(encoding="utf-8").splitlines()
    fixes = paths["FIXES"].read_text(encoding="utf-8").splitlines()
    assert candidates == ["id,label,was", "x-1,0,1"]  # the record is always kept
    assert fixes == (["id,label,was", "x-1,0,1"] if apply_fixes else ["id,label,was"])
