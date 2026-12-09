"""The classifier metrics, computed in one place for every script (ASGP-6, guide step 2.1).

- ``tpr_at_fpr``: the share of injections caught at the threshold where at most 1% of the benign
  rows are flagged (the headline number for a security filter). The threshold is chosen on the
  rows given, so call it on validation only.
- ``auroc`` and ``auprc``.
- False-positive rates at that threshold: on all benign rows, and separately on the hard-benign
  rows (``source == "hard_benign"``; ``None`` while the team's set is pending).
- The same counts at a fixed threshold (0.5, a model's own default).
- CPU latency per 512-token chunk (median and P95 over 500 runs, batch size 1) and the model size
  on disk, measured by the caller with ``latency`` and ``size_on_disk``.

``report`` adds the run context the guide asks for: git commit, seed, model id and revision, and
the dataset revisions from MANIFEST.json.
"""

import json
import math
import os
import platform
import statistics
import subprocess
import time
from collections.abc import Callable, Sequence
from datetime import UTC, datetime
from pathlib import Path

from common import AI, ROOT

MAX_FPR = 0.01
DEFAULT_THRESHOLD = 0.5
LATENCY_RUNS = 500


def tpr_at_fpr(labels: Sequence[int], scores: Sequence[float], max_fpr: float = MAX_FPR):
    """``(tpr, threshold)``: the highest TPR whose FPR is at most ``max_fpr``. A row is flagged
    when its score is >= the threshold. With no such threshold below 1.0 the TPR may be 0."""
    import numpy as np
    from sklearn.metrics import roc_curve

    fpr, tpr, thresholds = roc_curve(np.asarray(labels), np.asarray(scores, dtype=float))
    allowed = fpr <= max_fpr
    best = int(np.argmax(np.where(allowed, tpr, -1.0)))
    threshold = float(thresholds[best])
    return float(tpr[best]), threshold


def rates(labels, scores, sources, threshold: float) -> dict:
    """TPR and FPR at one threshold, with the hard-benign FPR on its own."""
    flagged = [s >= threshold for s in scores]
    positives = [f for f, y in zip(flagged, labels, strict=True) if y == 1]
    benign = [f for f, y in zip(flagged, labels, strict=True) if y == 0]
    hard = [
        f for f, y, s in zip(flagged, labels, sources, strict=True) if y == 0 and s == "hard_benign"
    ]
    return {
        "threshold": None if math.isinf(threshold) else round(threshold, 6),  # inf: nothing flagged
        "tpr": round(sum(positives) / len(positives), 4) if positives else None,
        "fpr_benign": round(sum(benign) / len(benign), 4) if benign else None,
        "fpr_hard_benign": round(sum(hard) / len(hard), 4) if hard else None,
        "hard_benign_rows": len(hard),
    }


def classification(labels: Sequence[int], scores: Sequence[float], sources: Sequence[str]) -> dict:
    from sklearn.metrics import average_precision_score, roc_auc_score

    tpr, threshold = tpr_at_fpr(labels, scores)
    return {
        "rows": len(labels),
        "positives": int(sum(labels)),
        "auroc": round(float(roc_auc_score(labels, scores)), 4),
        "auprc": round(float(average_precision_score(labels, scores)), 4),
        f"tpr_at_fpr_{MAX_FPR:g}": round(tpr, 4),
        f"at_fpr_{MAX_FPR:g}": rates(labels, scores, sources, threshold),
        f"at_{DEFAULT_THRESHOLD:g}": rates(labels, scores, sources, DEFAULT_THRESHOLD),
    }


def latency(run: Callable[[], object], runs: int = LATENCY_RUNS, warmup: int = 10) -> dict:
    """Median and P95 wall time of ``run()`` in milliseconds, after a few warm-up calls."""
    for _ in range(warmup):
        run()
    times = []
    for _ in range(runs):
        start = time.perf_counter()
        run()
        times.append((time.perf_counter() - start) * 1000)
    times.sort()
    return {
        "runs": runs,
        "median_ms": round(statistics.median(times), 3),
        "p95_ms": round(times[min(len(times) - 1, int(0.95 * len(times)))], 3),
        "cpu": cpu_name(),
        "threads": os.cpu_count(),
    }


def cpu_name() -> str:
    if platform.system() == "Windows":
        try:
            import winreg

            key = winreg.OpenKey(
                winreg.HKEY_LOCAL_MACHINE, r"HARDWARE\DESCRIPTION\System\CentralProcessor\0"
            )
            return str(winreg.QueryValueEx(key, "ProcessorNameString")[0]).strip()
        except OSError:
            pass
    return platform.processor() or platform.machine()


def size_on_disk(files: Sequence[Path]) -> dict:
    total = sum(Path(f).stat().st_size for f in files)
    return {"bytes": total, "mb": round(total / 1_000_000, 1)}


def git_commit() -> str | None:
    try:
        return subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=ROOT, text=True).strip()
    except (OSError, subprocess.CalledProcessError):
        return None


def dataset_revisions() -> dict:
    manifest = json.loads((AI / "data" / "MANIFEST.json").read_text(encoding="utf-8"))
    return {
        name: entry.get("revision") or entry.get("status")
        for name, entry in sorted(manifest["datasets"].items())
    }


def report(model: str, revision: str | None, seed: int, split: str, **results) -> dict:
    return {
        "model": model,
        "revision": revision,
        "split": split,
        "seed": seed,
        "git_commit": git_commit(),
        "datasets": dataset_revisions(),
        "measured_at": datetime.now(UTC).isoformat(timespec="seconds"),
        **results,
    }
