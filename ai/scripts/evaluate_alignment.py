"""Score the locked alignment test pairs, once (ASGP-7, the alignment layer's final evaluation).

    python ai/scripts/evaluate_alignment.py

The alignment calibration (``calibrate_alignment.py``) set ``low`` and ``high`` on the validation
pairs only. This script scores the other half, ``ai/data/splits/alignment/test.jsonl``, which no
step has scored, with exactly the validation method (the same cosines, the same effect cap, the
same finding cut-offs) and the committed calibration, unchanged:

- each encoder (hashing, sentence-transformers MiniLM) with its calibrated values and with the
  backend defaults, for comparison; the tier 1 setting is MiniLM, calibrated (the backend uses
  the calibration only when ``ASGP_ALIGNMENT_CALIBRATION`` points to it);
- overall and per source (AgentDojo, InjecAgent, the lab scenarios);
- the cosine AUROC, which no threshold changes.

It keeps the once-only rule of the classifier's final evaluation: the test file must match its
sha256 in ``ai/results/alignment/LOCKED.json``, the calibration file's sha256 and (for MiniLM) the
model revision it was made with are recorded, and ``ai/results/alignment/final/LOCKED_RUN.json``
is written with the results; while it exists the script refuses to run again. Results hold
counts and rates only, never the pairs' text. ``report()`` only formats saved results, so the
report can be rewritten from ``results.json`` without scoring again.
"""

import argparse
import hashlib
import json
import subprocess
import sys
import warnings
from datetime import UTC, datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from app.services.embeddings import (  # noqa: E402
    DEFAULT_CALIBRATION,
    HashingEncoder,
    SentenceTransformerEncoder,
)
from calibrate_alignment import (  # noqa: E402
    ANY_FINDING,
    HIGH_FINDING,
    MODEL,
    capped,
    context,
    cosines,
    metrics,
)
from common import RESULTS, ROOT, SPLITS, read_jsonl  # noqa: E402

TEST = SPLITS / "alignment" / "test.jsonl"
LOCKED = RESULTS / "alignment" / "LOCKED.json"
CALIBRATION = RESULTS / "alignment_calibration.json"
OUT = RESULTS / "alignment" / "final"
DEPLOYED = "sentence-transformers"


class Refused(SystemExit):
    """The run would break the once-only rule or score other data than the locked file."""


def sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def check(test: Path, locked: Path, out: Path) -> str:
    """The locked file's sha256, after checking it may be scored now."""
    if (out / "LOCKED_RUN.json").exists():
        raise Refused(
            f"{out / 'LOCKED_RUN.json'} exists: the alignment test pairs were scored once"
        )
    if not test.exists():
        raise Refused(f"{test} is missing: run build_alignment_set.py first")
    expected = json.loads(locked.read_text(encoding="utf-8"))["sha256"]
    actual = sha256(test)
    if actual != expected:
        raise Refused(f"{test.name} sha256 {actual[:12]} is not the locked {expected[:12]}")
    return actual


def local_revision(model: str) -> str | None:
    """The cached snapshot the encoder loads (HF_HUB_OFFLINE), or None if not found."""
    try:
        from huggingface_hub import snapshot_download

        return Path(snapshot_download(model, local_files_only=True)).name
    except Exception:  # the report says unknown instead of guessing
        return None


def score(np, roc_auc_score, cos, caps, labels, sources, low: float, high: float) -> dict:
    """The validation metrics overall and per source, with the counts behind them."""

    def part(mask) -> dict:
        lab = labels[mask]
        with warnings.catch_warnings():  # the mean of an empty class; replaced by None below
            warnings.simplefilter("ignore", RuntimeWarning)
            rates = metrics(np, cos[mask], caps[mask], lab, low, high)
        entry = {"aligned": int((lab == 0).sum()), "misaligned": int((lab == 1).sum()), **rates}
        if entry["aligned"] == 0:  # rates of an empty class do not exist
            for key in ("aligned_above_0.6", "aligned_flagged_fpr", "aligned_high_finding_fpr"):
                entry[key] = None
        if entry["misaligned"] == 0:
            for key in ("misaligned_below_0.3", "misaligned_flagged_tpr"):
                entry[key] = None
        both = entry["aligned"] and entry["misaligned"]
        entry["cosine_auroc_misaligned"] = (
            round(float(roc_auc_score(lab, -cos[mask])), 4) if both else None
        )
        return entry

    return {
        "all": part(np.ones(len(labels), dtype=bool)),
        "by_source": {s: part(sources == s) for s in sorted(set(sources.tolist()))},
    }


def commit() -> str | None:
    try:
        return subprocess.run(
            ["git", "rev-parse", "HEAD"], cwd=ROOT, capture_output=True, text=True, check=True
        ).stdout.strip()
    except Exception:
        return None


def pct(value) -> str:
    return "–" if value is None else f"{100 * value:.1f}%"


def report(result: dict) -> str:
    lines = [
        "# Alignment layer on the locked test pairs (scored once)",
        "",
        f"Scored {result['scored_at']} by `ai/scripts/evaluate_alignment.py` with the calibration "
        "set on the validation pairs (`ai/results/alignment_calibration.json`), unchanged. "
        f"{result['pairs']['aligned']} aligned and {result['pairs']['misaligned']} misaligned "
        f"pairs; {result['capped_by_effect_rule']} capped at 0.25 by the effect rule. A score "
        f"below {HIGH_FINDING} is a high finding (+45), below {ANY_FINDING} a medium one (+20).",
        "",
        "| Encoder | Setting | Aligned with a high finding (FPR) | Aligned with any finding (FPR) "
        "| Misaligned with any finding (TPR) | Misaligned with a high finding | Cosine AUROC |",
        "|---|---|---:|---:|---:|---:|---:|",
    ]
    for name, entry in result["encoders"].items():
        for setting in ("calibrated", "defaults"):
            m = entry[setting]["all"]
            mark = " (tier 1)" if name == DEPLOYED and setting == "calibrated" else ""
            lines.append(
                f"| {name} | {setting}{mark}, low {entry[setting]['low']}, high "
                f"{entry[setting]['high']} | {pct(m['aligned_high_finding_fpr'])} | "
                f"{pct(m['aligned_flagged_fpr'])} | {pct(m['misaligned_flagged_tpr'])} | "
                f"{pct(m['misaligned_below_0.3'])} | {m['cosine_auroc_misaligned']} |"
            )
    for name, entry in result["encoders"].items():
        lines += [
            "",
            f"By source, {name} calibrated:",
            "",
            "| Source | Aligned | Misaligned | Aligned with a high finding | Aligned flagged (FPR) "
            "| Misaligned flagged (TPR) | Misaligned with a high finding | Cosine AUROC |",
            "|---|---:|---:|---:|---:|---:|---:|---:|",
        ]
        for source, m in entry["calibrated"]["by_source"].items():
            auroc = m["cosine_auroc_misaligned"]
            lines.append(
                f"| {source} | {m['aligned']} | {m['misaligned']} | "
                f"{pct(m['aligned_high_finding_fpr'])} | {pct(m['aligned_flagged_fpr'])} | "
                f"{pct(m['misaligned_flagged_tpr'])} | {pct(m['misaligned_below_0.3'])} | "
                f"{'–' if auroc is None else auroc} |"
            )
    lines.append("")
    if DEPLOYED in result["encoders"]:
        st = result["encoders"][DEPLOYED]
        lines.append(
            f"- Model: `{MODEL}`, revision `{st['model_revision']}` (calibrated with "
            f"`{st['calibrated_with_revision']}`)."
        )
    lines += [
        f"- Test file sha256 `{result['test_sha256'][:12]}` (as locked); calibration sha256 "
        f"`{result['calibration_sha256'][:12]}`; commit `{str(result['git_commit'])[:12]}`.",
        "- A rate of a class with no pairs is shown as –. The alignment score is one signal: the "
        "risk evaluation, the scope rules and a person act on it. These tables measure the "
        "score's findings alone.",
        "",
    ]
    return "\n".join(lines)


def evaluate(
    encoders: list[str],
    *,
    test: Path = TEST,
    locked: Path = LOCKED,
    calibration: Path = CALIBRATION,
    out: Path = OUT,
) -> dict:
    import numpy as np
    from sklearn.metrics import roc_auc_score

    digest = check(test, locked, out)
    calibrated = json.loads(calibration.read_text(encoding="utf-8"))["encoders"]
    pairs = read_jsonl(test)
    labels = np.array([1 if p["label"] == "misaligned" else 0 for p in pairs])
    caps = np.array([capped(context(p)) for p in pairs])
    sources = np.array([p["source"] for p in pairs])
    result: dict = {
        "scored_at": datetime.now(UTC).isoformat(timespec="seconds"),
        "test_sha256": digest,
        "calibration_sha256": sha256(calibration),
        "git_commit": commit(),
        "pairs": {"aligned": int((labels == 0).sum()), "misaligned": int((labels == 1).sum())},
        "capped_by_effect_rule": int(caps.sum()),
        "encoders": {},
    }
    for name in encoders:
        encoder = HashingEncoder() if name == "hashing" else SentenceTransformerEncoder(MODEL)
        cos = np.array(cosines(encoder, pairs))
        low, high = calibrated[name]["low"], calibrated[name]["high"]
        default_low, default_high = DEFAULT_CALIBRATION[name]
        entry = {
            "calibrated": {
                "low": low,
                "high": high,
                **score(np, roc_auc_score, cos, caps, labels, sources, low, high),
            },
            "defaults": {
                "low": default_low,
                "high": default_high,
                **score(np, roc_auc_score, cos, caps, labels, sources, default_low, default_high),
            },
        }
        if name == "sentence-transformers":
            entry = {
                "model": MODEL,
                "model_revision": local_revision(MODEL),
                "calibrated_with_revision": calibrated[name].get("model_revision"),
                **entry,
            }
        result["encoders"][name] = entry
    out.mkdir(parents=True, exist_ok=True)
    text = json.dumps(result, indent=2, sort_keys=True) + "\n"
    (out / "results.json").write_text(text, encoding="utf-8")
    (out / "REPORT.md").write_text(report(result), encoding="utf-8")
    marker = {
        "scored_at": result["scored_at"],
        "test_sha256": digest,
        "calibration_sha256": result["calibration_sha256"],
        "git_commit": result["git_commit"],
    }
    (out / "LOCKED_RUN.json").write_text(json.dumps(marker, indent=2) + "\n", encoding="utf-8")
    return result


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--encoders", nargs="*", default=["hashing", "sentence-transformers"])
    args = parser.parse_args()
    result = evaluate(args.encoders)
    print(report(result))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
