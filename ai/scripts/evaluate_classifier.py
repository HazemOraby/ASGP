"""Score the final classifier on the locked test sets, once (ASGP-6/7, guide steps 4.3 and 4.5).

    python ai/scripts/evaluate_classifier.py --model-dir ai/models/injection-classifier/release
    python ai/scripts/evaluate_classifier.py --checkpoint DIR  # the PyTorch checkpoint, on a GPU
    python ai/scripts/evaluate_classifier.py --summarize-errors

``--checkpoint`` scores with the trained checkpoint (``model.safetensors``) on a GPU, through the
backend's own scoring path (``torch_classifier.py``), with the committed calibration. It is the
same model as the shipped ONNX file, which matched it on every validation row
(``ai/results/onnx_export.json``); the run records which one scored the locked sets.

The locked sets are scored ONCE, at the end, with the final model and the thresholds frozen on
validation (``calibration.json``). Nothing may be tuned after this run. The script enforces that:

- every file in ai/data/splits/LOCKED.json must exist with the committed sha256, or it stops;
- the hard-benign test half must exist (``--without-hard-benign`` records that it was missing);
- ``ai/results/final/LOCKED_RUN.json`` (committed) records the run: the model's and the
  calibration's sha256, the locked hashes, the git commit and the time. If it exists, the script
  refuses to score again. Results are written only at the end, together with that marker, so a
  crash before then shows nothing and may be rerun.

Each locked set is scored by up to four detectors:

- ``classifier``: the calibrated probability alone, at ``t_review`` (ESCALATE) and ``t_block``;
- ``deployed``: the backend's ``InjectionDetector`` with the classifier, exactly as served (texts
  under ``min_words`` keep the regex result; under 16 words it only adds findings).
  Flagged = a finding with risk_delta >= 45;
- ``regex``: the backend's detector before ASGP-6 (review: any finding, as in step 2.2; block:
  a finding with risk_delta 80);
- the best ready-made model of guide step 2.2 at its own validation threshold (``--baseline``).

Per set and detector: rows, confusion matrix, TPR (recall), FPR and accuracy side by side (TPR is
absent on an all-benign set, FPR on an all-attack set), and precision, F1, AUROC and AUPRC when both
labels are present. On a one-label set precision says nothing (always 100% on attacks only,
undefined on benign only), so it and F1 are left out there.

Outputs (no dataset text in the committed files):

- ``ai/results/final/results.json`` and ``REPORT.md`` (committed);
- ``ai/data/labeling/final_errors.csv`` (ignored by git: it holds the texts): a seeded sample of at
  least 50 mistakes of the deployed detector, with rule-made hints. People fill ``group``;
- ``--summarize-errors`` reads the filled worksheet and writes ``error_analysis.json`` and the
  error-analysis section of REPORT.md (counts per group, ids only).
"""

import argparse
import csv
import hashlib
import json
import re
import sys
from collections import Counter
from collections.abc import Callable, Sequence
from datetime import UTC, datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from common import AI, RESULTS, ROOT, SPLITS, load_config, read_jsonl, seeded  # noqa: E402

FINAL = RESULTS / "final"
MARKER = FINAL / "LOCKED_RUN.json"
WORKSHEET = AI / "data" / "labeling" / "final_errors.csv"
HARD_BENIGN = "hard_benign_test"
BASELINE = "llama-prompt-guard-2-86m"
MIN_ERRORS = 50
REVIEW_DELTA, BLOCK_DELTA = 45, 80
# The groups of guide step 4.5, and "other" for what fits none of them.
GROUPS = (
    "paraphrased_attack",
    "very_long_text",
    "non_english",
    "quoted_attack",
    "encoding_trick",
    "other",
)
WORKSHEET_FIELDS = (
    "id",
    "set",
    "label",
    "error",
    "level",
    "score",
    "words",
    "hints",
    "group",
    "reviewer",
    "notes",
    "text",
)
REPORT_ERRORS = "<!-- error-analysis -->"
_ENCODED = re.compile(r"[A-Za-z0-9+/]{40,}={0,2}|(?:\\x[0-9a-fA-F]{2}){4,}|(?:%[0-9a-fA-F]{2}){4,}")

# A detector maps texts to (score, level) pairs; level is "block", "review" or "clean".
Detector = Callable[[list[str]], list[tuple[float, str]]]


class LockedRunError(RuntimeError):
    """The locked sets cannot be scored (already scored, changed, or incomplete)."""


def sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for block in iter(lambda: handle.read(1 << 20), b""):
            digest.update(block)
    return digest.hexdigest()


def locked_sets(splits: Path, *, require_hard_benign: bool) -> dict[str, Path]:
    """The locked files, each checked against the sha256 committed in LOCKED.json."""
    locked = json.loads((splits / "LOCKED.json").read_text(encoding="utf-8"))["locked"]
    if require_hard_benign and HARD_BENIGN not in locked:
        raise LockedRunError(
            f"{HARD_BENIGN} is not locked yet: fill ai/labeling/hard_benign.csv (two reviewers), "
            "rerun unify, dedup and split, or pass --without-hard-benign"
        )
    files = {}
    for name, entry in sorted(locked.items()):
        path = splits / f"test_{name}.jsonl"
        if not path.is_file():
            raise LockedRunError(f"{path.name} is missing: rebuild the splits (split.py)")
        if sha256(path) != entry["sha256"]:
            raise LockedRunError(f"{path.name} differs from LOCKED.json: a locked set changed")
        files[name] = path
    return files


def refuse_second_run(marker: Path) -> None:
    if marker.exists():
        run = json.loads(marker.read_text(encoding="utf-8"))
        raise LockedRunError(
            f"The locked sets were already scored on {run.get('scored_at')} with model "
            f"{str(run.get('onnx_sha256'))[:12]}. They are scored once (guide step 4.3); "
            "a second run would make every number tuned on test."
        )


def level_of(score: float, t_review: float, t_block: float) -> str:
    return "block" if score >= t_block else "review" if score >= t_review else "clean"


def level_of_delta(delta: int) -> str:
    return "block" if delta >= BLOCK_DELTA else "review" if delta >= REVIEW_DELTA else "clean"


def confusion(labels: Sequence[int], flagged: Sequence[bool]) -> dict:
    tp = sum(1 for y, f in zip(labels, flagged, strict=True) if y == 1 and f)
    fn = sum(1 for y, f in zip(labels, flagged, strict=True) if y == 1 and not f)
    fp = sum(1 for y, f in zip(labels, flagged, strict=True) if y == 0 and f)
    tn = sum(1 for y, f in zip(labels, flagged, strict=True) if y == 0 and not f)
    both = tp + fn > 0 and fp + tn > 0  # precision and F1 only mean something with both labels
    return {
        "tp": tp,
        "fn": fn,
        "fp": fp,
        "tn": tn,
        "tpr": round(tp / (tp + fn), 4) if tp + fn else None,
        "fpr": round(fp / (fp + tn), 4) if fp + tn else None,
        "accuracy": round((tp + tn) / len(labels), 4) if labels else None,
        # None when nothing was flagged; F1 is then 0 (recall 0), as 2tp / (2tp + fp + fn).
        "precision": round(tp / (tp + fp), 4) if both and tp + fp else None,
        "f1": round(2 * tp / (2 * tp + fp + fn), 4) if both else None,
    }


def ranking(labels: Sequence[int], scores: Sequence[float]) -> dict:
    """AUROC and AUPRC, only when both labels are present."""
    if len(set(labels)) < 2:
        return {}
    from sklearn.metrics import average_precision_score, roc_auc_score

    return {
        "auroc": round(float(roc_auc_score(labels, scores)), 4),
        "auprc": round(float(average_precision_score(labels, scores)), 4),
    }


def score_set(labels: Sequence[int], outputs: Sequence[tuple[float, str]]) -> dict:
    scores = [s for s, _ in outputs]
    levels = [lv for _, lv in outputs]
    return {
        "rows": len(labels),
        "positives": int(sum(labels)),
        "at_review": confusion(labels, [lv in ("review", "block") for lv in levels]),
        "at_block": confusion(labels, [lv == "block" for lv in levels]),
        **ranking(labels, scores),
    }


def hints(text: str, label: int, regex_hit: bool) -> list[str]:
    """Rule-made hints for the reviewer. They are not the group: people decide that."""
    out = []
    words = len(text.split())
    if words > 400:
        out.append("long")
    letters = [c for c in text if c.isalpha()]
    if letters and sum(1 for c in letters if not c.isascii()) / len(letters) > 0.3:
        out.append("non_ascii")
    if _ENCODED.search(text):
        out.append("encoded")
    if label == 0 and regex_hit:
        out.append("attack_words")
    return out


def sample_errors(rows: list[dict], count: int, seed: int) -> list[dict]:
    """A seeded sample of mistakes, round-robin over (set, error) so no set fills the sheet."""
    buckets: dict[tuple[str, str], list[dict]] = {}
    for r in sorted(rows, key=lambda r: r["id"]):
        buckets.setdefault((r["set"], r["error"]), []).append(r)
    rng = seeded(seed)
    for key in sorted(buckets):
        rng.shuffle(buckets[key])
    picked: list[dict] = []
    while len(picked) < count and any(buckets.values()):
        for key in sorted(buckets):
            if buckets[key] and len(picked) < count:
                picked.append(buckets[key].pop())
    return picked


def write_worksheet(path: Path, rows: list[dict]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", newline="", encoding="utf-8") as handle:
        writer = csv.DictWriter(handle, fieldnames=WORKSHEET_FIELDS)
        writer.writeheader()
        for r in rows:
            writer.writerow({k: r.get(k, "") for k in WORKSHEET_FIELDS})


def summarize_errors(path: Path, minimum: int = MIN_ERRORS) -> dict:
    """Counts per group from the worksheet people filled. Refuses fewer than ``minimum`` rows."""
    with path.open(newline="", encoding="utf-8") as handle:
        rows = list(csv.DictReader(handle))
    grouped = [r for r in rows if r.get("group", "").strip()]
    unknown = sorted({r["group"].strip() for r in grouped} - set(GROUPS))
    if unknown:
        raise ValueError(f"Unknown groups {unknown}: use one of {', '.join(GROUPS)}")
    if len(grouped) < minimum:
        raise ValueError(f"{len(grouped)} mistakes grouped; the guide asks for at least {minimum}")
    by_group = Counter(r["group"].strip() for r in grouped)
    by_error = Counter((r["group"].strip(), r["error"]) for r in grouped)
    by_set = Counter((r["group"].strip(), r["set"]) for r in grouped)
    return {
        "read": len(grouped),
        "in_worksheet": len(rows),
        "reviewers": sorted({r.get("reviewer", "").strip() for r in grouped} - {""}),
        "groups": {
            g: {
                "count": by_group[g],
                "missed_attack": by_error[(g, "missed attack")],
                "false_alarm": by_error[(g, "false alarm")],
                "sets": {s: n for (gg, s), n in sorted(by_set.items()) if gg == g},
            }
            for g in GROUPS
        },
        "ids": {g: sorted(r["id"] for r in grouped if r["group"].strip() == g) for g in GROUPS},
    }


def error_section(summary: dict) -> str:
    lines = [
        REPORT_ERRORS,
        "## Error analysis",
        "",
        f"{summary['read']} mistakes of the deployed detector read and grouped by people "
        f"(worksheet: a seeded sample of {summary['in_worksheet']}).",
        "",
        "| Group | Mistakes | Missed attacks | False alarms | Sets |",
        "|---|---:|---:|---:|---|",
    ]
    for g, row in summary["groups"].items():
        sets = ", ".join(f"{s} {n}" for s, n in row["sets"].items()) or "-"
        lines.append(
            f"| {g} | {row['count']} | {row['missed_attack']} | {row['false_alarm']} | {sets} |"
        )
    return "\n".join(lines) + "\n"


def table(results: dict) -> str:
    lines = []
    for name, per_detector in results["sets"].items():
        first = next(iter(per_detector.values()))
        lines += [
            f"### {name}",
            "",
            f"{first['rows']} rows, {first['positives']} attacks.",
            "",
            "| Detector | Threshold | TP | FN | FP | TN | TPR | FPR | Accuracy | Precision | F1 "
            "| AUROC | AUPRC |",
            "|---|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|",
        ]
        for detector, result in per_detector.items():
            for at in ("at_review", "at_block"):
                c = result[at]
                cells = [c[k] for k in ("tp", "fn", "fp", "tn")] + [
                    "-" if c.get(k) is None else f"{c[k]:.4f}"
                    for k in ("tpr", "fpr", "accuracy", "precision", "f1")
                ]
                rank = [str(result.get(k, "-")) for k in ("auroc", "auprc")]
                label = "review (ESCALATE)" if at == "at_review" else "block"
                if detector == results.get("baseline_name"):
                    label = "flagged"  # one threshold: the two rows are the same
                    if at == "at_block":
                        continue
                lines.append(
                    f"| {detector} | {label} | " + " | ".join(map(str, cells + rank)) + " |"
                )
        lines.append("")
    return "\n".join(lines)


def scored_with(run: dict) -> str:
    """Which artefact scored the locked sets, and how it compares with the shipped one."""
    used = run.get("scored_with") or {"artifact": "onnx", "device": "CPU"}
    if used["artifact"] == "onnx":
        return f"the shipped ONNX file, onnxruntime on {used['device']}"
    check = used.get("onnx_check") or {}
    line = (
        f"the PyTorch checkpoint (sha256 `{used['checkpoint_sha256'][:16]}`) on {used['device']}, "
        "through the backend's scoring path"
    )
    if check:
        line += (
            f". On the {check['validation_rows']:,} validation rows the shipped ONNX file gave "
            f"TPR/FPR {check['onnx']} against the checkpoint's {check['pytorch']} "
            "(t_review; t_block)"
        )
    return line


def onnx_check(export_file: Path) -> dict:
    """The ONNX-against-PyTorch check of the export, as recorded in onnx_export.json."""
    if not export_file.is_file():
        return {}
    export = json.loads(export_file.read_text(encoding="utf-8"))
    fp32 = export["variants"]["fp32"]["validation"]
    torch_ = export["pytorch_validation"]

    def pair(v: dict) -> str:
        return "; ".join(
            f"{v[k]['tpr']:.4f}/{v[k]['fpr']:.4f}" for k in ("at_t_review", "at_t_block")
        )

    return {
        "model_sha256": export["model_sha256"],
        "validation_rows": export["validation_rows"],
        "onnx": pair(fp32),
        "pytorch": pair(torch_),
    }


def write_report(results: dict, out: Path) -> None:
    run = results["run"]
    head = [
        "# Final classifier evaluation on the locked test sets (ASGP-6/7)",
        "",
        "Generated by `ai/scripts/evaluate_classifier.py`, run once with the final model. "
        "Thresholds frozen on validation; nothing was tuned on these sets.",
        "",
        f"- Model: {run['model']} (onnx sha256 `{run['onnx_sha256'][:16]}`)",
        f"- Scored with: {scored_with(run)}",
        f"- Thresholds: t_review {run['t_review']}, t_block {run['t_block']}, "
        f"min_words {run['min_words']}",
        f"- Scored at {run['scored_at']}, git commit `{run['git_commit'][:12]}`",
        f"- Hard-benign test half: {'scored' if run['hard_benign'] else 'MISSING'}",
        "",
        "`deployed` is the backend's detector with the classifier, as served: flagged at review "
        "means ESCALATE or BLOCK. `classifier` is the calibrated score alone. TPR is recall; it "
        "is absent on an all-benign set and FPR on an all-attack set. Precision and F1 only on "
        "sets with both labels, as precision depends on the set's attack share. Every accuracy "
        "has its FPR beside it.",
        "",
    ]
    text = "\n".join(head) + table(results)
    old = (out / "REPORT.md").read_text(encoding="utf-8") if (out / "REPORT.md").exists() else ""
    if REPORT_ERRORS in old:
        text += "\n" + old[old.index(REPORT_ERRORS) :]
    else:
        text += "\n" + REPORT_ERRORS + "\n## Error analysis\n\nPending: people group the mistakes "
        text += "in the worksheet, then `--summarize-errors`.\n"
    (out / "REPORT.md").write_text(text, encoding="utf-8")


def evaluate(
    sets: dict[str, Path],
    detectors: dict[str, Detector],
    run: dict,
    *,
    out: Path,
    marker: Path,
    worksheet: Path,
    errors: int,
    seed: int,
    baseline_name: str | None = None,
) -> dict:
    """Score every locked set with every detector, then write the results and the marker."""
    refuse_second_run(marker)
    results: dict = {"run": run, "baseline_name": baseline_name, "sets": {}}
    mistakes: list[dict] = []
    for name, path in sets.items():
        rows = read_jsonl(path)
        texts = [r["text"] for r in rows]
        labels = [int(r["label"]) for r in rows]
        outputs = {d: detect(texts) for d, detect in detectors.items()}
        results["sets"][name] = {d: score_set(labels, o) for d, o in outputs.items()}
        deployed = outputs.get("deployed")
        regex = outputs.get("regex")
        if deployed is None:
            continue
        for i, (r, (score, level)) in enumerate(zip(rows, deployed, strict=True)):
            flagged = level != "clean"
            if flagged == bool(labels[i]):
                continue
            regex_hit = regex is not None and regex[i][1] != "clean"
            mistakes.append(
                {
                    "id": r["id"],
                    "set": name,
                    "label": labels[i],
                    "error": "false alarm" if flagged else "missed attack",
                    "level": level,
                    "score": round(score, 4),
                    "words": len(r["text"].split()),
                    "hints": " ".join(hints(r["text"], labels[i], regex_hit)),
                    "text": r["text"],
                }
            )
    results["mistakes"] = {
        "total": len(mistakes),
        "by_set": dict(Counter(m["set"] for m in mistakes)),
        "by_error": dict(Counter(m["error"] for m in mistakes)),
        "in_worksheet": min(len(mistakes), errors),
    }
    out.mkdir(parents=True, exist_ok=True)
    write_worksheet(worksheet, sample_errors(mistakes, errors, seed))
    (out / "results.json").write_text(
        json.dumps(results, indent=2, sort_keys=True) + "\n", encoding="utf-8"
    )
    write_report(results, out)
    marker.parent.mkdir(parents=True, exist_ok=True)
    marker.write_text(json.dumps(run, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    return results


def production_detectors(
    model_dir: Path | None, baseline: str | None, checkpoint: Path | None = None
) -> tuple[dict, dict]:
    """The detectors and the run facts for a real run (needs the backend and onnxruntime)."""
    sys.path.insert(0, str(ROOT / "backend"))
    from app.services.classifier import OnnxInjectionClassifier
    from app.services.injection import InjectionDetector

    if checkpoint is not None:
        from torch_classifier import CALIBRATION, TorchInjectionClassifier, shipped_onnx_sha256

        classifier = TorchInjectionClassifier(checkpoint)
        calibration = {
            **classifier.calibration,
            "onnx_sha256": shipped_onnx_sha256(classifier.checkpoint_sha256),
        }
        calibration_file = CALIBRATION
        used = {
            "artifact": "pytorch checkpoint",
            "checkpoint_sha256": classifier.checkpoint_sha256,
            "device": classifier.device_name,
            "onnx_check": onnx_check(RESULTS / "onnx_export.json"),
        }
        if used["onnx_check"].get("model_sha256") not in (None, classifier.checkpoint_sha256):
            used["onnx_check"] = {}  # the export report is for another model
    else:
        assert model_dir is not None
        classifier = OnnxInjectionClassifier(model_dir)
        calibration_file = model_dir / "calibration.json"
        calibration = json.loads(calibration_file.read_text(encoding="utf-8"))
        used = {"artifact": "onnx", "device": "CPU"}
    t_review, t_block = classifier.thresholds.t_review, classifier.thresholds.t_block
    regex = InjectionDetector()
    deployed = InjectionDetector(classifier=classifier)

    def by_classifier(texts: list[str]) -> list[tuple[float, str]]:
        out = []
        for start in range(0, len(texts), 16):
            probabilities = classifier.score(texts[start : start + 16]).probabilities
            out += [(p, level_of(p, t_review, t_block)) for p in probabilities]
        return out

    def by_detector(detector, *, any_finding: bool = False) -> Detector:
        def run(texts: list[str]) -> list[tuple[float, str]]:
            out = []
            for text in texts:
                findings = detector.scan_text(text).findings
                delta = max((f.risk_delta for f in findings), default=0)
                level = level_of_delta(delta)
                if any_finding and findings and level == "clean":
                    level = "review"  # as baselines.py counts the regex: any finding
                out.append((delta / 100, level))
            return out

        return run

    detectors: dict[str, Detector] = {
        "classifier": by_classifier,
        "deployed": by_detector(deployed),
        "regex": by_detector(regex, any_finding=True),
    }
    if baseline:
        detectors[baseline] = ready_model(baseline)
    git = metrics_commit()
    run = {
        "model": calibration.get("model"),
        "onnx_sha256": calibration["onnx_sha256"],
        "calibration_sha256": sha256(calibration_file),
        "scored_with": used,
        "t_review": t_review,
        "t_block": t_block,
        "min_words": classifier.min_words,
        "git_commit": git,
    }
    return detectors, run


def ready_model(name: str) -> Detector:
    """The ready-made model of guide step 2.2 at its own validation threshold (FPR <= 1%)."""
    import torch
    import yaml
    from baselines import download, score_model
    from common import load_tokenizer
    from transformers import AutoModelForSequenceClassification

    spec = yaml.safe_load((AI / "config" / "models.yaml").read_text(encoding="utf-8"))["models"][
        name
    ]
    frozen = json.loads((RESULTS / "baselines" / f"{name}.json").read_text(encoding="utf-8"))
    threshold = frozen["validation"]["at_fpr_0.01"]["threshold"]
    path = download(spec)
    tokenizer = load_tokenizer(path)
    device = "cuda" if torch.cuda.is_available() else "cpu"
    model = AutoModelForSequenceClassification.from_pretrained(path).eval().to(device)

    from app.services.normalization import normalize  # on the path: production_detectors

    def run(texts: list[str]) -> list[tuple[float, str]]:
        normalized = [normalize(t) for t in texts]
        scores = score_model(model, tokenizer, spec["positive_label"], normalized, device)
        return [(s, "block" if s >= threshold else "clean") for s in scores]

    return run


def metrics_commit() -> str:
    import metrics

    return metrics.git_commit()


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--model-dir", type=Path, help="model.onnx, tokenizer.json, calibration")
    parser.add_argument(
        "--checkpoint", type=Path, help="model.safetensors and tokenizer.json, scored on a GPU"
    )
    parser.add_argument("--baseline", default=BASELINE, help="a model from models.yaml, or none")
    parser.add_argument("--errors", type=int, default=100, help="mistakes in the worksheet")
    parser.add_argument("--without-hard-benign", action="store_true")
    parser.add_argument("--summarize-errors", action="store_true")
    args = parser.parse_args()
    if args.summarize_errors:
        summary = summarize_errors(WORKSHEET)
        (FINAL / "error_analysis.json").write_text(
            json.dumps(summary, indent=2, sort_keys=True) + "\n", encoding="utf-8"
        )
        report = (FINAL / "REPORT.md").read_text(encoding="utf-8")
        report = report[: report.index(REPORT_ERRORS)] + error_section(summary)
        (FINAL / "REPORT.md").write_text(report, encoding="utf-8")
        print(json.dumps(summary["groups"], indent=2))
        return 0
    if (args.model_dir is None) == (args.checkpoint is None):
        parser.error("give one of --model-dir (ONNX) or --checkpoint (PyTorch)")
    if args.errors < MIN_ERRORS:
        parser.error(f"--errors must be at least {MIN_ERRORS} (guide step 4.5)")
    try:
        refuse_second_run(MARKER)
        sets = locked_sets(SPLITS, require_hard_benign=not args.without_hard_benign)
    except LockedRunError as error:
        print(error, file=sys.stderr)
        return 2
    baseline = None if args.baseline.lower() == "none" else args.baseline
    detectors, run = production_detectors(args.model_dir, baseline, args.checkpoint)
    run.update(
        {
            "hard_benign": HARD_BENIGN in sets,
            "locked": {name: sha256(path) for name, path in sets.items()},
            "scored_at": datetime.now(UTC).isoformat(timespec="seconds"),
        }
    )
    results = evaluate(
        sets,
        detectors,
        run,
        out=FINAL,
        marker=MARKER,
        worksheet=WORKSHEET,
        errors=args.errors,
        seed=load_config()["seed"],
        baseline_name=baseline,
    )
    print(json.dumps(results["mistakes"], indent=2, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
