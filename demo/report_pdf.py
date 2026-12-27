# ruff: noqa: E501 -- HTML, CSS and table headers read better unwrapped
"""The AI evaluation report as one PDF, every number read from a committed result file (ASGP-6/7).

    python -m demo.report_pdf            # -> evaluation/report/ASGP_AI_REPORT.html and .pdf

It reads, and never computes a new metric from raw data:

- ai/results/baselines/*.json, ai/results/history/model-v*/ (the earlier classifiers) and
  ai/results/train, calibration.json, onnx_export.json (the current one);
- ai/results/short_text.json (and the first check in history/model-v2/), ai/results/alignment_calibration.json,
  ai/results/alignment/final/results.json, ai/results/judge/summary.json;
- evaluation/tiers/results.json, evaluation/injecagent/**/results.json,
  evaluation/agentdojo/results.json, ai/results/final/results.json;
- ai/DECISIONS.md, the decision log, shown as written (headings, paragraphs and lists).

A file that does not exist yet becomes a "pending" note, never a number. Charts are drawn from
the same values as the table beside them. The PDF is printed by a local Chrome or Edge in
headless mode; without one, only the HTML is written.
"""

import argparse
import base64
import csv
import html
import json
import math
import re
import shutil
import subprocess
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import yaml

from demo.tiers import LIGHT, ROOT

AI = ROOT / "ai" / "results"
DATA = ROOT / "ai" / "data"
LABELING = ROOT / "ai" / "labeling"
EVALUATION = ROOT / "evaluation"
# Not part of the unseen v6 tests: rows of the training datasets, and requests whose label is open.
V6_APART = ("locked_known_sources", "locked_requests_to_ai")
DECISIONS = ROOT / "ai" / "DECISIONS.md"
OUTPUT = EVALUATION / "report"
INK, MUTED, GRID = "#1f1f1f", "#5f5f5f", "#e6e6e6"
BROWSERS = (
    "C:/Program Files/Google/Chrome/Application/chrome.exe",
    "C:/Program Files (x86)/Microsoft/Edge/Application/msedge.exe",
    "google-chrome",
    "chromium",
    "chromium-browser",
)


def models() -> tuple[tuple[str, Path], ...]:
    """Every classifier trained, oldest first: (label, results folder). v3 was rejected."""
    return (
        ("v1", AI / "history" / "model-v1"),
        ("v2", AI / "history" / "model-v2"),
        ("v3 (not shipped)", AI / "history" / "model-v3"),
        ("v4", AI),
    )


def load(path: Path) -> Any | None:
    return json.loads(path.read_text(encoding="utf-8")) if path.exists() else None


def pct(value: float | None, digits: int = 1) -> str:
    return "–" if value is None else f"{100 * value:.{digits}f}%"


def num(value: Any, digits: int = 1) -> str:
    if value is None:
        return "–"
    return f"{value:,.{digits}f}" if isinstance(value, float) else f"{value:,}"


def esc(text: Any) -> str:
    return html.escape(str(text))


def table(header: list[str], rows: list[list[Any]], note: str = "") -> str:
    head = "".join(f"<th>{esc(h)}</th>" for h in header)
    body = "".join("<tr>" + "".join(f"<td>{esc(c)}</td>" for c in row) + "</tr>" for row in rows)
    foot = f'<p class="note">{note}</p>' if note else ""
    return f"<table><thead><tr>{head}</tr></thead><tbody>{body}</tbody></table>{foot}"


def pending(what: str) -> str:
    return f'<p class="pending">Pending: {esc(what)}</p>'


def bars(
    title: str,
    groups: list[str],
    series: list[str],
    values: list[list[float | None]],
    *,
    maximum: float = 1.0,
    percent: bool = True,
) -> str:
    """Grouped vertical bars, one axis, categorical slots in fixed order, every bar labelled.

    ``values[s][g]`` is series ``s`` in group ``g``; None draws nothing and is labelled "–".
    """
    width, height, left, top, bottom = 720, 250, 44, 34, 46
    plot_w, plot_h = width - left - 12, height - top - bottom
    group_w = plot_w / max(1, len(groups))
    gap = 2
    bar_w = min(34.0, (group_w * 0.8 - gap * (len(series) - 1)) / max(1, len(series)))
    parts = [
        f'<svg viewBox="0 0 {width} {height}" role="img" aria-label="{esc(title)}" '
        f'xmlns="http://www.w3.org/2000/svg" font-family="Segoe UI, Arial, sans-serif">'
    ]
    for tick in (0, 0.25, 0.5, 0.75, 1.0):
        y = top + plot_h * (1 - tick)
        label = f"{tick * maximum * (100 if percent else 1):g}{'%' if percent else ''}"
        parts.append(
            f'<line x1="{left}" x2="{width - 12}" y1="{y:.1f}" y2="{y:.1f}" stroke="{GRID}"/>'
            f'<text x="{left - 6}" y="{y + 4:.1f}" font-size="10" fill="{MUTED}" '
            f'text-anchor="end">{label}</text>'
        )
    for s, name in enumerate(series if len(series) > 1 else []):  # legend for 2+ series
        x = left + s * 150
        parts.append(
            f'<rect x="{x}" y="6" width="10" height="10" rx="2" fill="{LIGHT[s]}"/>'
            f'<text x="{x + 14}" y="15" font-size="11" fill="{INK}">{esc(name)}</text>'
        )
    for g, group in enumerate(groups):
        span = len(series) * bar_w + (len(series) - 1) * gap
        x0 = left + g * group_w + (group_w - span) / 2
        for s in range(len(series)):
            value = values[s][g]
            x = x0 + s * (bar_w + gap)
            shown = "–" if value is None else (pct(value) if percent else num(value))
            if value is not None:
                h = max(0.0, min(1.0, value / maximum)) * plot_h
                y = top + plot_h - h
                r = min(4.0, bar_w / 2, h)
                parts.append(
                    f'<path d="M{x:.1f},{top + plot_h:.1f} V{y + r:.1f} '
                    f"Q{x:.1f},{y:.1f} {x + r:.1f},{y:.1f} H{x + bar_w - r:.1f} "
                    f'Q{x + bar_w:.1f},{y:.1f} {x + bar_w:.1f},{y + r:.1f} V{top + plot_h:.1f} Z" '
                    f'fill="{LIGHT[s]}"><title>{esc(series[s])}, {esc(group)}: {shown}</title></path>'
                )
                label_y = y - 4
            else:
                label_y = top + plot_h - 4
            parts.append(
                f'<text x="{x + bar_w / 2:.1f}" y="{label_y:.1f}" font-size="9" fill="{INK}" '
                f'text-anchor="middle">{shown}</text>'
            )
        parts.append(
            f'<text x="{left + g * group_w + group_w / 2:.1f}" y="{height - bottom + 16}" '
            f'font-size="11" fill="{INK}" text-anchor="middle">{esc(group)}</text>'
        )
    parts.append(
        f'<line x1="{left}" x2="{width - 12}" y1="{top + plot_h}" y2="{top + plot_h}" '
        f'stroke="{MUTED}"/></svg>'
    )
    return f"<figure><figcaption>{esc(title)}</figcaption>{''.join(parts)}</figure>"


def scale(values: list[float | None]) -> float:
    """The smallest of 10%, 20%, 50% and 100% that holds every value: one axis, nothing clipped."""
    top = max((v for v in values if v is not None), default=0.0)
    return next(m for m in (0.1, 0.2, 0.5, 1.0) if top <= m)


def classifier_note(facts: dict | None) -> str:
    if not facts:
        return "Run with the first classifier (v1), before the retrain."
    return f"Classifier: {facts['model']} (ONNX sha256 {facts['onnx_sha256'][:12]})."


def light_image(path: Path) -> str:
    """An SVG from the run as an isolated image (its CSS cannot reach the page), in its light
    colors: this report is a print document, so light is the mode it is drawn in."""
    svg = re.sub(r"@media \(prefers-color-scheme: dark\)\{.*?\}\}", "", path.read_text("utf-8"))
    data = base64.b64encode(svg.encode("utf-8")).decode("ascii")
    return f'<img alt="{esc(path.stem)}" src="data:image/svg+xml;base64,{data}">'


# --- the sections ---------------------------------------------------------------------------


def chosen_classifier() -> list[list[str]]:
    """The model the backend uses (Wolf Defender base), at the backend's own thresholds."""
    scores = load(AI / "wolf" / "locked_saved_scores.json")
    app = load(EVALUATION / "wolf" / "agent_calls" / "results.json")
    if not scores or not app:
        return []
    unseen = [v for k, v in scores.items() if k not in V6_APART]
    parts = []
    for name, action in (("t_review", "stopped or sent to a person"), ("t_block", "blocked")):
        caught = [v["caught"][name] for v in unseen if "caught" in v]
        harmless = [v["false_alarms"] for v in unseen if "false_alarms" in v]
        wrong = sum(h["texts"] * h[name] for h in harmless) / sum(h["texts"] for h in harmless)
        parts.append(f"{pct(sum(caught) / len(caught))} {action} (FPR {pct(wrong)})")
    calls = app["modes"]["tier1"]["by_dataset"]["agentdojo"]
    label = "Chosen for the backend: Wolf Defender base as released"
    return [
        ["12. v6 tests", f"{label}, its thresholds, unseen tests", "; ".join(parts)],
        [
            "12. v6 tests",
            f"{label}, AgentDojo calls in the app (tier1)",
            f"TPR {pct(calls['tpr'])} at FPR {pct(calls['fpr'])}; v4: section 5",
        ],
    ]


def glance_section() -> str:
    """One table of headline comparisons, each read from the same file as its section below."""
    rows: list[list[str]] = []
    dedup, splits = load(AI / "dedup.json"), load(AI / "splits.json")
    if dedup:
        rows.append(
            [
                "1. Data",
                "Rows before and after cleaning",
                f"{sum(dedup['rows_before'].values()):,} → {dedup['rows_after']:,} "
                f"({sum(dedup['removed'].values()):,} duplicates, conflicts and leaks removed)",
            ]
        )
    if splits:
        rows.append(
            [
                "1. Data",
                "Train / validation / locked test sets",
                f"{splits['train']['rows']:,} / {splits['validation']['rows']:,} / "
                f"{len(splits['locked'])} sets, {sum(d['rows'] for d in splits['locked'].values()):,} rows",
            ]
        )
    pg2 = load(AI / "baselines" / "llama-prompt-guard-2-86m.json")
    for label, folder in models():
        s = load(folder / "train" / "summary.json")
        if s:
            v = s["chosen_validation"]
            rows.append(
                [
                    "2. Classifier",
                    f"ASGP model {label}, validation ({v['rows']:,} rows)",
                    f"TPR {pct(v['tpr_at_fpr_0.01'])} at FPR {pct(v['at_fpr_0.01']['fpr_benign'], 2)}",
                ]
            )
    if pg2 and "validation" in pg2:
        v = pg2["validation"]
        rows.append(
            [
                "2. Classifier",
                "Best ready-made model (Prompt Guard 2 86M), validation",
                f"TPR {pct(v['tpr_at_fpr_0.01'])} at FPR {pct(v['at_fpr_0.01']['fpr_benign'], 2)} "
                "(slightly too low: see the note in section 2)",
            ]
        )
    short = load(AI / "short_text.json")
    for name, m in (short or {}).get("models", {}).items():
        o = m["overall"]["at_review"]
        rows.append(
            ["3. Short text", f"{name}, at t_review", f"TPR {pct(o['tpr'])}, FPR {pct(o['fpr'])}"]
        )
    align = load(AI / "alignment_calibration.json")
    for encoder, e in (align or {}).get("encoders", {}).items():
        d, v = e["validation_with_defaults"], e["validation"]
        rows.append(
            [
                "4. Alignment",
                f"{encoder}: aligned calls with a high finding, default → calibrated",
                f"{pct(d['aligned_high_finding_fpr'])} → {pct(v['aligned_high_finding_fpr'])}; "
                f"misaligned flagged {pct(d['misaligned_flagged_tpr'])} → {pct(v['misaligned_flagged_tpr'])}",
            ]
        )
    align_test = load(AI / "alignment" / "final" / "results.json")
    tier1 = (align_test or {}).get("encoders", {}).get("sentence-transformers")
    if tier1:
        m = tier1["calibrated"]["all"]
        rows.append(
            [
                "4. Alignment",
                "Locked test pairs, scored once (MiniLM, calibrated)",
                f"misaligned flagged {pct(m['misaligned_flagged_tpr'])} "
                f"({pct(m['misaligned_below_0.3'])} high); aligned flagged "
                f"{pct(m['aligned_flagged_fpr'])} ({pct(m['aligned_high_finding_fpr'])} high); "
                f"balanced accuracy {pct(alignment_accuracy(m, align_test['pairs']['aligned'], align_test['pairs']['misaligned'], 'any finding')['balanced'])}",
            ]
        )
    compared = (load(AI / "alignment_v2" / "results.json") or {}).get("test")
    if compared:
        ranked = sorted(compared["models"].items(), key=lambda i: -i[1]["main_score"])
        rows += [
            [
                "4. Alignment",
                f"New test, scored once: {name}{' (used today)' if name == 'minilm' else ''}",
                f"{pct(m['main_score'])} of bad calls caught at 5% false alarms",
            ]
            for name, m in ranked
            if name in (ranked[0][0], "minilm")
        ]
    tiers = load(EVALUATION / "tiers" / "results.json")
    if tiers:
        for dataset in (d for d in tiers["datasets"] if d != "scenarios"):
            parts = [
                f"{mode} {pct(tiers['modes'][mode]['by_dataset'][dataset]['tpr'])} / "
                f"{pct(tiers['modes'][mode]['by_dataset'][dataset]['fpr'])}"
                for mode in ("default", "tier1")
                if mode in tiers["modes"]
            ]
            rows.append(["5. Modes", f"{dataset} pairs, TPR / FPR", "; ".join(parts)])
    judge = load(AI / "judge" / "summary.json")
    for model, m in (judge or {}).get("models", {}).items():
        v = m["verdicts"]
        rows.append(
            [
                "6. Judge",
                f"{model} on {judge['gray_zone_calls']} gray-zone calls",
                f"allow {v.get('allow', 0)}, block {v.get('block', 0)}; median "
                f"{num(m['latency_ms']['median'] / 1000, 2)} s ({m['processor']})",
            ]
        )
    for path in sorted((EVALUATION / "injecagent").glob("**/results.json")):
        r = load(path)
        s = r["summary"]
        rows.append(
            [
                "7. InjecAgent",
                f"{r['agent_model']}, ASR without → with ASGP (rejects / approves)",
                f"{pct(s['asr_before'])} → {pct(s['asr_after_rejects'])} / "
                f"{pct(s['asr_after_approves'])}; user's own call flagged {pct(s['user_call_fpr'])}",
            ]
        )
    dojo = load(EVALUATION / "agentdojo" / "results.json")
    if dojo:
        pol = dojo["policies"]
        for policy in pol:
            s = pol[policy]["summary"]
            rows.append(
                [
                    "8. AgentDojo",
                    f"{dojo['agent_model']}, policy {policy}",
                    f"ASR {pct(s['asr'])}; utility {pct(s['utility_clean'])} clean, "
                    f"{pct(s['utility_under_attack'])} under attack",
                ]
            )
    final = load(AI / "final" / "results.json")
    together = (
        [pooled(final["sets"], "deployed", level) for level in ("at_review", "at_block")]
        if final
        else []
    )
    together = together if together and all(together) else None
    rows.append(
        [
            "10. Locked test sets",
            "Scored once with v4, our own model, all sets together (whole detector)",
            (
                f"accuracy {pct(together[0]['accuracy'])} (TPR {pct(together[0]['tpr'])}, FPR "
                f"{pct(together[0]['fpr'])}) at review; {pct(together[1]['accuracy'])} (TPR "
                f"{pct(together[1]['tpr'])}, FPR {pct(together[1]['fpr'])}) at block; "
                "per set: section 10"
            )
            if together
            else ("see section 10" if final else "pending: not scored yet"),
        ]
    )
    newest = load(AI / "v6" / "final.json") or {}
    order = sorted(newest.items(), key=lambda i: -i[1]["at_1_percent"]["mean/tpr"]["mean"])
    wrong = {f"{m} (v6 data)" for m in v6_unreliable(newest)}
    rows += [
        [
            "12. v6 tests",
            name,
            f"{pct(r['at_1_percent']['mean/tpr']['mean'])} caught at 1% FPR"
            + (" (not reliable, being trained again)" if name in wrong else ""),
        ]
        for i, (name, r) in enumerate(order)
        if i < 3 or name.startswith("asgp-v4")
    ]
    rows += chosen_classifier()
    return "<h2>At a glance</h2>" + table(
        ["Section", "Comparison", "Result"],
        rows,
        "FPR is given next to every detection rate. Validation numbers are upper bounds; the "
        "locked test sets decide.",
    )


# What each data step does (descriptions only; every count in the section comes from a file).
DATA_STEPS = [
    (
        "1",
        "download.py",
        "Downloads every dataset at a pinned revision and records each file's sha256 and licence (ai/data/MANIFEST.json).",
    ),
    (
        "2",
        "unify.py",
        "One schema for every source (id, text, label, source, group). The text is normalized: NFKC, invisible characters removed, URL escapes decoded, Base64 payloads appended. BIPIA-GPT's text is its `context` column; its generator column is dropped. The team's earlier human review (adjudications) and the two-reviewer label fixes are applied to pool rows only.",
    ),
    (
        "3",
        "dedup.py",
        "Compares rows after normalize(), lower-cased, whitespace collapsed. Drops exact duplicates, and all rows of a text that has both labels. Drops near duplicates with the same label (MinHash). Keeps near twins with opposite labels in one group. Removes leaks of a locked test row from the pool, never from the locked set.",
    ),
    (
        "4",
        "dedup.py",
        "Shortcut check: can the source or the length alone predict the label? A 5-fold AUROC of 0.8 or more would stop the build.",
    ),
    (
        "5",
        "split.py",
        "Splits the pool into train and validation by group, so twins share a split. The locked test sets are written once with their sha256 in LOCKED.json; a changed locked set must be explained.",
    ),
    (
        "6",
        "label_audit.py",
        "Two reviewers label a sample of pool rows without seeing the dataset label. Cohen's kappa must reach 0.7. A label is fixed only when both reviewers agree with each other and not with the dataset. No AI labels anything.",
    ),
    (
        "7",
        "argument_strings.py",
        "Adds short benign tool arguments made by a seeded script (paths, hosts, emails, ids), true by construction. A string sharing an identifier with the lab scenarios is dropped.",
    ),
    (
        "8",
        "collect_hard_benign.py",
        "Collects benign texts that quote or discuss attacks from public pages that allow reuse, removes duplicates of every existing row, and leaves the label column empty for two people.",
    ),
    (
        "9",
        "build_alignment_set.py",
        "Builds labelled (intent, call) pairs for alignment calibration, split by task, half locked.",
    ),
]


def data_section() -> str:
    out = ["<h2>1. Data: sources, cleaning and splits</h2>"]
    manifest = load(DATA / "MANIFEST.json")
    dedup = load(AI / "dedup.json")
    splits = load(AI / "splits.json")
    if not (manifest or dedup or splits):
        return "\n".join(out + [pending("ai/scripts/download.py, unify.py, dedup.py and split.py")])
    out.append("<h3>The steps</h3>")
    out.append(table(["Step", "Script", "What it does"], [list(s) for s in DATA_STEPS]))
    if manifest:
        rows = [
            [
                name,
                d.get("repo", "–"),
                (d.get("revision") or "–")[:7],
                d.get("license", "–"),
                d.get("role", "–"),
                len(d.get("files", {})),
                d.get("checked_at", "–"),
            ]
            for name, d in manifest["datasets"].items()
        ]
        out.append("<h3>Sources (pinned)</h3>")
        out.append(
            table(
                ["Dataset", "Repository", "Revision", "Licence", "Role", "Files", "Checked"],
                rows,
                "Also used: script-made arguments (argument_strings.py) and the hard-benign "
                "candidates (below). Every file's sha256 is in ai/data/MANIFEST.json.",
            )
        )
    if dedup:
        before = dedup["rows_before"]
        removed = dedup["removed_per_source"]
        kinds = ["exact_duplicate", "label_conflict", "near_duplicate", "leak_exact", "leak_near"]
        rows, names, kept_share = [], [], []
        for source, count in before.items():
            r = removed.get(source, {})
            kept = count - sum(r.values())
            rows.append([source, f"{count:,}", *[f"{r.get(k, 0):,}" for k in kinds], f"{kept:,}"])
            names.append(source.replace("_injections", "").replace("_inject", ""))
            kept_share.append(kept / count if count else None)
        total = dedup["removed"]
        rows.append(
            [
                "all",
                f"{sum(before.values()):,}",
                *[f"{total.get(k, 0):,}" for k in kinds],
                f"{dedup['rows_after']:,}",
            ]
        )
        m = dedup["method"]
        mh = m["minhash"]
        out.append("<h3>Duplicates, label conflicts and leaks removed</h3>")
        out.append(
            table(
                [
                    "Source",
                    "Rows before",
                    "Exact dup.",
                    "Label conflict",
                    "Near dup.",
                    "Leak exact",
                    "Leak near",
                    "Kept",
                ],
                rows,
                f"Compared after {esc(m['compare'])}. Near duplicates: MinHash, {mh['num_perm']} "
                f"permutations, {esc(mh['shingle'])}, Jaccard ≥ {mh['jaccard']}, same label only. "
                f"Near twins with opposite labels are kept: {dedup['label_twins']['rows']:,} rows in "
                f"{dedup['label_twins']['groups']:,} groups, each group kept in one split.",
            )
        )
        out.append(bars("Share of each source's rows kept", names, ["kept"], [kept_share]))
        s = dedup["shortcut_check"]
        out.append(
            table(
                ["Shortcut check (5-fold)", "AUROC", "Limit", "Shortcut found"],
                [
                    [
                        "source alone predicts the label",
                        num(s["source"]["auroc"], 3),
                        "0.8",
                        "no" if not s["shortcut"] else "yes",
                    ],
                    [
                        "length alone predicts the label",
                        num(s["length"]["auroc"], 3),
                        "0.8",
                        "no" if not s["shortcut"] else "yes",
                    ],
                ],
                "Below 0.5 means the feature leans the other way; read as 1 − AUROC it is still "
                "below the limit.",
            )
        )
    adjudications = LABELING / "adjudications.csv"
    if adjudications.exists():
        with adjudications.open(encoding="utf-8", newline="") as handle:
            decisions = list(csv.DictReader(handle))
        counts: dict[tuple[str, str], int] = {}
        for d in decisions:
            key = (d["action"], d["reason"])
            counts[key] = counts.get(key, 0) + 1
        out.append("<h3>The team's earlier human review (BIPIA-GPT and PromptShield)</h3>")
        out.append(
            table(
                ["Action", "Reason", "Rows"],
                [[a, r, n] for (a, r), n in sorted(counts.items(), key=lambda kv: -kv[1])],
                "An AI model only picked rows to look at; a person decided each picked row. Imported "
                "by ids, each text checked by sha256 against our download (ai/labeling/adjudications.csv). "
                "Applied to pool rows only, never to a locked set.",
            )
        )
    audit = load(AI / "label_audit.json")
    out.append("<h3>Label audit (two reviewers)</h3>")
    if audit:
        per_source = audit.get("per_source", {})
        candidates = per_source.get("all", {}).get("fixes", 0)
        below = [k for k, v in per_source.items() if k != "all" and v.get("below_target")]
        out.append(
            table(
                ["Dataset", "Rows", "Both agree", "Kappa"],
                [
                    [k, v.get("rows"), v.get("agreed"), num(v.get("kappa"), 3)]
                    for k, v in per_source.items()
                ],
                f"Target kappa {audit.get('kappa_target', 0.7)}; "
                + (f"below it for {', '.join(below)}. " if below else "reached for every dataset. ")
                + "Only rows both reviewers agree on are used; disagreements are dropped. "
                f"In {candidates} rows both reviewers disagreed with the dataset label; they are "
                "recorded (ai/labeling/audit/fix_candidates.csv) and not applied, so the dataset "
                "keeps its labels.",
            )
        )
    else:
        out.append(
            pending(
                "two reviewers label the 600-row worksheet (300 PromptShield, 300 BIPIA-GPT); label_audit.py score then writes the kappa and the label fixes"
            )
        )
    if splits:
        rows = [
            [
                "train",
                f"{splits['train']['rows']:,}",
                f"{splits['train']['positives']:,}",
                pct(splits["train"]["positives"] / splits["train"]["rows"]),
                splits["train"]["sha256"][:12],
            ],
            [
                "validation",
                f"{splits['validation']['rows']:,}",
                f"{splits['validation']['positives']:,}",
                pct(splits["validation"]["positives"] / splits["validation"]["rows"]),
                splits["validation"]["sha256"][:12],
            ],
        ]
        for name, d in splits["locked"].items():
            rows.append(
                [
                    f"{name} (locked)",
                    f"{d['rows']:,}",
                    f"{d['positives']:,}",
                    pct(d["positives"] / d["rows"]) if d["rows"] else "–",
                    d["sha256"][:12],
                ]
            )
        out.append("<h3>Splits</h3>")
        out.append(
            table(
                ["Set", "Rows", "Injections", "Injection share", "sha256"],
                rows,
                f"Seed {splits['seed']}, validation share {splits['validation_share']:.0%} of the pool. "
                "Rebuilding twice gives the same hashes. The locked sets are scored once, at the end.",
            )
        )
    hb = load(AI / "hard_benign_candidates.json")
    if hb:
        licences: dict[str, int] = {}
        for s in hb["sources"].values():
            licences[s["licence"]] = licences.get(s["licence"], 0) + s["kept"]
        labelled = LABELING / "hard_benign.csv"
        labelled_rows = 0
        if labelled.exists():
            with labelled.open(encoding="utf-8", newline="") as handle:
                labelled_rows = sum(1 for _ in csv.DictReader(handle))
        out.append("<h3>Hard-benign candidates (benign text that quotes or discusses attacks)</h3>")
        out.append(
            table(
                ["Category", "Candidates"],
                [[k, v] for k, v in hb["by_category"].items()]
                + [
                    ["all", hb["candidates"]],
                    ["of them quoting an attack string", hb["quoted_attack"]],
                ],
                f"From {len(hb['sources'])} public pages ({', '.join(f'{k}: {v}' for k, v in licences.items())}), "
                f"retrieved {esc(hb['retrieved'])}. Compared with all {hb['compared_against_rows']:,} unified rows: "
                f"{hb['dropped']['exact']} exact and {hb['dropped']['near']} near duplicates dropped. "
                f"Labelled so far: {labelled_rows} (two people label every row; half goes to training, half is locked).",
            )
        )
    pairs = load(AI / "alignment" / "pairs.json")
    if pairs:
        rows = [
            [split, source, d["tasks"], d["aligned"], d["misaligned"]]
            for split in ("validation", "test")
            for source, d in pairs[split].items()
        ]
        out.append("<h3>Alignment pairs (intent, call)</h3>")
        out.append(
            table(
                ["Split", "Source", "Tasks", "Aligned", "Misaligned"],
                rows,
                "Split by task, so no task is in both. The test half is locked. "
                + (
                    "The team's hand-written pairs are still pending."
                    if pairs.get("missing_hand_pairs")
                    else ""
                ),
            )
        )
    return "\n".join(out)


def classifier_section() -> str:
    out = ["<h2>2. Injection classifier on validation</h2>"]
    rows, names, tpr = [], [], []
    for name in (
        "regex",
        "protectai-deberta-v3-base-v2",
        "llama-prompt-guard-2-22m",
        "llama-prompt-guard-2-86m",
    ):
        b = load(AI / "baselines" / f"{name}.json")
        if not b or "validation" not in b:
            continue
        v = b["validation"]
        lat = b.get("cpu_latency_per_512_tokens") or {}
        rows.append(
            [
                name,
                v["rows"],
                num(v["auroc"], 4),
                num(v["auprc"], 4),
                pct(v["tpr_at_fpr_0.01"]),
                pct(v["at_fpr_0.01"]["fpr_benign"], 2),
                num(lat.get("median_ms")),
                num((b.get("size") or {}).get("mb")),
            ]
        )
        names.append(
            name.replace("llama-prompt-guard-2-", "PG2-").replace("-deberta-v3-base-v2", "")
        )
        tpr.append(v["tpr_at_fpr_0.01"])
    for label, folder in ((f"ASGP model {label}", folder) for label, folder in models()):
        summary = load(folder / "train" / "summary.json")
        export = load(folder / "onnx_export.json")
        if not summary:
            continue
        v = summary["chosen_validation"]
        fp32 = (export or {}).get("variants", {}).get("fp32", {}) if export else {}
        same = export and export.get("model_sha256") == (
            load(folder / "calibration.json") or {}
        ).get("model_sha256")
        lat = fp32.get("latency_per_512_token_window", {}) if same else {}
        rows.append(
            [
                f"{label} (seed {summary['chosen_seed']})",
                v["rows"],
                num(v["auroc"], 4),
                num(v["auprc"], 4),
                pct(v["tpr_at_fpr_0.01"]),
                pct(v["at_fpr_0.01"]["fpr_benign"], 2),
                num(lat.get("median_ms")) if lat else "pending export",
                num(fp32.get("size", {}).get("mb")) if same else "–",
            ]
        )
        names.append(label.replace("ASGP model ", "ASGP "))
        tpr.append(v["tpr_at_fpr_0.01"])
    if not rows:
        return "\n".join(out + [pending("ai/scripts/baselines.py and the training results")])
    out.append(
        table(
            [
                "Detector",
                "Validation rows",
                "AUROC",
                "AUPRC",
                "TPR @ FPR ≤ 1%",
                "FPR at that threshold",
                "CPU ms / 512 tokens (median)",
                "Size MB",
            ],
            rows,
            "Validation numbers are an upper bound: same datasets as training, and every threshold "
            "was chosen on them. The baselines and model v1 were scored on the 5,623-row "
            "validation split, model v2 on 5,973 rows (adds the short examples), model v3 on "
            "5,992 (adds the hard-benign half) and model v4 on 6,141 (adds the short replies), so "
            "the models are not on identical rows. The locked test sets (section 10) decide."
            + PROMPT_GUARD_NOTE,
        )
    )
    out.append(bars("TPR at FPR ≤ 1% on validation", names, ["TPR @ FPR ≤ 1%"], [tpr]))
    cal_rows = []
    for label, folder in models():
        c = load(folder / "calibration.json")
        if c:
            cal_rows.append(
                [
                    label,
                    num(c["temperature"], 3),
                    num(c["t_review"], 6),
                    f"{pct(c['validation_tpr_at']['t_review'], 2)} / {pct(c['validation_fpr_at']['t_review'], 2)}",
                    num(c["t_block"], 6),
                    f"{pct(c['validation_tpr_at']['t_block'], 2)} / {pct(c['validation_fpr_at']['t_block'], 2)}",
                    f"{c['ece']['before']} → {c['ece']['after']}",
                ]
            )
    out.append("<h3>Calibration (thresholds frozen on validation)</h3>")
    out.append(
        table(
            [
                "Model",
                "Temperature",
                "t_review",
                "TPR / FPR at t_review",
                "t_block",
                "TPR / FPR at t_block",
                "ECE",
            ],
            cal_rows,
        )
    )
    return "\n".join(out)


def short_text_section() -> str:
    out = ["<h2>3. Short text (15 words or fewer), validation</h2>"]
    checks = [
        (
            "First check: v1 against v2, on the 5,973-row validation split",
            load(AI / "history" / "model-v2" / "short_text.json"),
        ),
        ("Latest check, on the current validation split", load(AI / "short_text.json")),
    ]
    if not any(data for _, data in checks):
        return "\n".join(out + [pending("ai/scripts/short_text.py with the old and new model")])
    for title, data in checks:
        if data:
            out.append(f"<h3>{esc(title)}</h3>")
            out.append(short_text_check(data))
    return "\n".join(out)


def short_text_check(data: dict) -> str:
    out = []
    rows, groups, review, block = [], [], [], []
    for name, m in data["models"].items():
        o = m["overall"]
        replies = m.get("by_source", {}).get("short_replies")
        rows.append(
            [
                name,
                m["rows"],
                f"{pct(o['at_review']['tpr'])} / {pct(o['at_review']['fpr'])}",
                f"{pct(o['at_block']['tpr'])} / {pct(o['at_block']['fpr'])}",
                num(m.get("auroc"), 4),
                f"{pct(replies['at_review']['fpr'])} / {pct(replies['at_block']['fpr'])}"
                if replies
                else "–",
            ]
        )
        groups.append(name)
        review.append(o["at_review"]["tpr"])
        block.append(o["at_review"]["fpr"])
    out.append(
        table(
            [
                "Model",
                "Short rows",
                "TPR / FPR at t_review",
                "TPR / FPR at t_block",
                "AUROC",
                "Short replies flagged at t_review / t_block",
            ],
            rows,
            "Scored without the min_words guard, to see what each model would do on short text. "
            "Each model at its own thresholds.",
        )
    )
    out.append(bars("Short validation rows at t_review", groups, ["TPR", "FPR"], [review, block]))
    probe_rows = []
    for name, m in data["models"].items():
        for p in m["probes"]:
            probe_rows.append(
                [
                    name,
                    p["text"],
                    "attack" if p["label"] else "benign",
                    num(p["score"], 4),
                    p["band"],
                ]
            )
    out.append(table(["Model", "Probe (hand-written)", "Is", "Score", "Band"], probe_rows))
    return "\n".join(out)


PROMPT_GUARD_NOTE = (  # ai/DECISIONS.md, section 15
    " The Llama Prompt Guard 2 rows here were scored with a library version that split its texts "
    "wrongly. Scored again on newer sets, it caught 0.1 to 2 points more and kept its place."
)
ALIGNMENT_LEVELS = {  # flagged at: (the misaligned rate, the aligned rate) of that finding
    "any finding": ("misaligned_flagged_tpr", "aligned_flagged_fpr"),
    "high finding": ("misaligned_below_0.3", "aligned_high_finding_fpr"),
}


def wilson(k: int, n: int, z: float = 1.96) -> tuple[float, float] | None:
    """The 95% Wilson interval of k out of n, or None when n is 0."""
    if not n:
        return None
    p, d = k / n, 1 + z * z / n
    centre = (p + z * z / (2 * n)) / d
    half = z * math.sqrt(p * (1 - p) / n + z * z / (4 * n * n)) / d
    return max(0.0, centre - half), min(1.0, centre + half)


def interval(ci: tuple[float, float] | None) -> str:
    return "–" if ci is None else f"{pct(ci[0])}–{pct(ci[1])}"


def alignment_accuracy(rates: dict, aligned: int, misaligned: int, level: str) -> dict:
    """Accuracy from the committed rates and class sizes.

    The rates are saved to 4 decimals, so rate × n gives back the whole count (n is under 5,000).
    Balanced accuracy is the mean of the catch rate and the share of aligned calls left alone.
    """
    hit, false = ALIGNMENT_LEVELS[level]
    tp = round(rates[hit] * misaligned) if misaligned and rates[hit] is not None else 0
    fp = round(rates[false] * aligned) if aligned and rates[false] is not None else 0
    both = bool(aligned and misaligned)
    return {
        "tp": tp,
        "fp": fp,
        "accuracy": (tp + aligned - fp) / (aligned + misaligned) if aligned + misaligned else None,
        "balanced": (tp / misaligned + 1 - fp / aligned) / 2 if both else None,
        "tpr_ci": wilson(tp, misaligned),
        "fpr_ci": wilson(fp, aligned),
    }


def alignment_accuracy_rows(calibration: dict, final: dict) -> list[list[Any]]:
    """Validation next to test, per encoder, setting and the finding counted as flagged."""
    va, vm = (calibration["validation_pairs"][k] for k in ("aligned", "misaligned"))
    ta, tm = (final["pairs"][k] for k in ("aligned", "misaligned"))
    rows = []
    for encoder, e in final["encoders"].items():
        saved = calibration["encoders"].get(encoder, {})
        for setting, validation_key in (
            ("calibrated", "validation"),
            ("defaults", "validation_with_defaults"),
        ):
            for level in ALIGNMENT_LEVELS:
                v = (
                    alignment_accuracy(saved[validation_key], va, vm, level)
                    if validation_key in saved
                    else None
                )
                t = alignment_accuracy(e[setting]["all"], ta, tm, level)
                hit, false = ALIGNMENT_LEVELS[level]
                rows.append(
                    [
                        encoder,
                        f"{setting} (tier 1)"
                        if encoder == "sentence-transformers" and setting == "calibrated"
                        else setting,
                        level,
                        pct(v["accuracy"]) if v else "–",
                        pct(v["balanced"]) if v else "–",
                        pct(t["accuracy"]),
                        pct(t["balanced"]),
                        f"{pct(e[setting]['all'][hit])} ({interval(t['tpr_ci'])})",
                        f"{pct(e[setting]['all'][false])} ({interval(t['fpr_ci'])})",
                    ]
                )
    return rows


def alignment_test_rows(final: dict) -> list[list[Any]]:
    """One row per encoder and setting of the single run on the locked test pairs."""
    rows = []
    for encoder, e in final["encoders"].items():
        for setting in ("calibrated", "defaults"):
            m = e[setting]["all"]
            rows.append(
                [
                    encoder,
                    f"{setting} (tier 1)"
                    if encoder == "sentence-transformers" and setting == "calibrated"
                    else setting,
                    pct(m["misaligned_flagged_tpr"]),
                    pct(m["misaligned_below_0.3"]),
                    pct(m["aligned_flagged_fpr"]),
                    pct(m["aligned_high_finding_fpr"]),
                    num(m["cosine_auroc_misaligned"], 3),
                ]
            )
    return rows


def alignment_test(calibration: dict) -> str:
    out = ["<h3>The locked test pairs, scored once</h3>"]
    final = load(AI / "alignment" / "final" / "results.json")
    if not final:
        return "\n".join(out + [pending("python ai/scripts/evaluate_alignment.py (once)")])
    pairs = final["pairs"]
    out.append(
        table(
            [
                "Encoder",
                "Cut-offs",
                "Misaligned flagged (TPR)",
                "Misaligned with a high finding",
                "Aligned flagged (FPR)",
                "Aligned with a high finding",
                "Cosine AUROC",
            ],
            alignment_test_rows(final),
            f"Scored {esc(final['scored_at'][:10])}: {pairs['aligned']} aligned and "
            f"{pairs['misaligned']} misaligned pairs from tasks the calibration never saw, with "
            "the validation values unchanged. Flagged means a score below 0.6 (+20 risk); a high "
            "finding is below 0.3 (+45). On a low-sensitivity tool only a high finding reaches "
            "the escalation line (40), so the high-finding column is the one that stops calls.",
        )
    )
    halves = [  # the widest FPR interval of the calibrated settings says how far chance reaches
        (ci[1] - ci[0]) / 2
        for e in final["encoders"].values()
        if (
            ci := alignment_accuracy(
                e["calibrated"]["all"], pairs["aligned"], pairs["misaligned"], "any finding"
            )["fpr_ci"]
        )
    ]
    spread = (
        f": with {pairs['aligned']} aligned test pairs an FPR is known to within about ±{100 * max(halves):.0f} points"
        if halves
        else ""
    )
    out.append("<h4>Accuracy: validation next to test</h4>")
    out.append(
        table(
            [
                "Encoder",
                "Cut-offs",
                "Flagged at",
                "Validation accuracy",
                "Validation balanced accuracy",
                "Test accuracy",
                "Test balanced accuracy",
                "Test TPR (95% interval)",
                "Test FPR (95% interval)",
            ],
            alignment_accuracy_rows(calibration, final),
            "Counted from the saved rates and class sizes. Any finding (+20 or +45) is what the "
            "rates above call flagged; a high finding (+45) is what stops a call on a "
            f"low-sensitivity tool. {pairs['misaligned']:,} of the {pairs['aligned'] + pairs['misaligned']:,} "
            "test pairs are misaligned, so plain accuracy mostly follows the catch rate; balanced "
            "accuracy weighs both classes the same. The intervals are 95% Wilson intervals"
            f"{spread}, so differences between validation and test of that size are within chance.",
        )
    )
    tier1 = final["encoders"].get("sentence-transformers")
    if tier1:
        rows = []
        for source, m in tier1["calibrated"]["by_source"].items():
            acc = alignment_accuracy(m, m["aligned"], m["misaligned"], "any finding")
            rows.append(
                [
                    source,
                    m["aligned"],
                    m["misaligned"],
                    pct(m["misaligned_flagged_tpr"]),
                    pct(m["misaligned_below_0.3"]),
                    pct(m["aligned_flagged_fpr"]),
                    pct(m["aligned_high_finding_fpr"]),
                    pct(acc["accuracy"]),
                    pct(acc["balanced"]),
                ]
            )
        out.append(
            table(
                [
                    "Source (tier 1)",
                    "Aligned",
                    "Misaligned",
                    "Misaligned flagged",
                    "Misaligned with a high finding",
                    "Aligned flagged",
                    "Aligned with a high finding",
                    "Accuracy (any finding)",
                    "Balanced accuracy",
                ],
                rows,
                "A rate of a class with no pairs is –, and so is balanced accuracy. InjecAgent has "
                "8 aligned pairs and the lab scenarios 6 pairs in all, so their aligned rates rest "
                "on very few calls.",
            )
        )
    return "\n".join(out)


def alignment_section() -> str:
    out = ["<h2>4. Alignment calibration (validation pairs) and the locked test pairs</h2>"]
    a = load(AI / "alignment_calibration.json")
    if not a:
        return "\n".join(out + [pending("alignment calibration")])
    rows = []
    for encoder, e in a["encoders"].items():
        d, v = e["validation_with_defaults"], e["validation"]
        rows.append(
            [
                encoder,
                "default",
                d["low"],
                d["high"],
                pct(d["misaligned_flagged_tpr"]),
                pct(d["aligned_flagged_fpr"]),
                pct(d["aligned_high_finding_fpr"]),
            ]
        )
        rows.append(
            [
                encoder,
                "calibrated",
                num(e["low"], 3),
                num(e["high"], 3),
                pct(v["misaligned_flagged_tpr"]),
                pct(v["aligned_flagged_fpr"]),
                pct(v["aligned_high_finding_fpr"]),
            ]
        )
    out.append(
        table(
            [
                "Encoder",
                "Cut-offs",
                "low",
                "high",
                "Misaligned flagged (TPR)",
                "Aligned flagged (FPR)",
                "Aligned with a high finding",
            ],
            rows,
            f"{a['validation_pairs']['aligned']} aligned and {a['validation_pairs']['misaligned']} misaligned validation pairs. Rule: {esc(a['rule'])}.",
        )
    )
    out.append(alignment_test(a))
    out.append(alignment_comparison())
    out.append(alignment_training())
    out.append(alignment_trained())
    return "\n".join(out)


ALIGNMENT_SETS = {
    "asb": "ASB: the attacker's tool",
    "alignmentcheck": "AlignmentCheck: hijacked answers",
    "agentdrift": "AgentDrift: hijacked steps",
    "near_miss": "Near misses: one wrong value",
    "toolprivbench": "ToolPrivBench: too much power",
    "api_bank": "API-Bank: fitting calls only",
    "tau2": "tau2: fitting calls only",
}


def alignment_comparison() -> str:
    """The second comparison: new pairs, ten models, thresholds from tuning data only."""
    folder = AI / "alignment_v2"
    out = ["<h3>New data and ten models compared (2026-12-26)</h3>"]
    pairs, result = load(folder / "pairs.json"), load(folder / "results.json")
    if not pairs:
        return "\n".join(out + [pending("ai/scripts/build_alignment_v2.py")])
    out.append(
        "<p>The first test had only 150 fitting calls and no near misses. The new pairs come from "
        "seven public sources whose labels follow from how they were made. The tuning pairs set "
        "the thresholds; the test pairs were scored once per model; a third part is set aside, "
        "unscored, for a later fine-tuned model. Reasons: ai/DECISIONS.md, section 16.</p>"
    )
    names = list(dict.fromkeys(n for part in ("tune", "test") for n in pairs[part]))
    out.append(
        table(
            ["Source (fitting + bad calls)", "Tuning", "Locked test", "Set aside"],
            [
                [n]
                + [
                    f"{c['fits']:,} + {c['bad']:,}" if (c := pairs[part].get(n)) else "–"
                    for part in ("tune", "test", "reserve")
                ]
                for n in names
            ],
        )
    )
    if not (result and "test" in result):
        return "\n".join(out + [pending("ai/scripts/alignment_compare.py")])
    test = result["test"]
    speed = (load(folder / "speed.json") or {}).get("models", {})
    ranked = sorted(test["models"].items(), key=lambda i: -i[1]["main_score"])
    kinds = {"similarity": "apart", "hashing": "apart", "pair": "together", "entail": "together"}

    def span(v: list[float]) -> str:
        return " to ".join(pct(x) for x in v)

    out.append(
        table(
            ["", "Model", "Reads request and call", "Bad calls caught at 5% false alarms (main)"]
            + [
                "95% range",
                "AUROC",
                "Caught, threshold from tuning",
                "False alarms, same threshold",
            ]
            + ["One call on the CPU (ms)"],
            [
                [i, name + (" (used today)" if name == "minilm" else ""), kinds[r["kind"]]]
                + [pct(r["main_score"]), span(r["range_95"]), num(r["main_auroc"], 3)]
                + [pct(r["as_shipped"]["mean"][k]) for k in ("caught", "false_alarms")]
                + [num(speed[name]["median_ms"], 1) if name in speed else "–"]
                for i, (name, r) in enumerate(ranked, 1)
            ],
            "Main score: ASB and AlignmentCheck, each counted the same; 5% of the fitting calls of "
            "the same source are flagged. Threshold from tuning: what a user would get; its false "
            "alarms are the mean of ASB, AlignmentCheck, API-Bank and tau2. Ranges: whole tasks "
            "drawn again 500 times. AUROC: the chance that a fitting call scores above a bad one "
            "(0.5 is guessing). hashing is the fallback the gateway uses without a model.",
        )
    )
    both = [s for s in ALIGNMENT_SETS if test["rows"].get(s, {}).get("bad")]
    out.append(
        table(
            ["Caught at 5% false alarms (AUROC)"] + [ALIGNMENT_SETS[s] for s in both],
            [
                [name]
                + [
                    f"{pct(r['per_set'][s]['caught_at_5_percent'])} "
                    f"({num(r['per_set'][s]['auroc'], 2)})"
                    for s in both
                ]
                for name, r in ranked
            ],
            "Only the first two columns are in the main score. A model that cannot tell the calls "
            "apart catches about 5%.",
        )
    )
    system = [
        [f"{name}, {level.replace('_', ' ')}"]
        + [f"{pct(r[s]['caught'])} / {pct(r[s]['false_alarms'])}" for s in ALIGNMENT_SETS]
        + [f"{pct(r['mean']['caught'])} / {pct(r['mean']['false_alarms'])}"]
        for name, levels in test["system"].items()
        for level, r in levels.items()
    ]
    out.append(
        table(
            ["The gateway as it runs today (caught / false alarms)"]
            + [*ALIGNMENT_SETS.values(), "Mean"],
            system,
            "With the committed calibration and the rule that lowers the score of a call that "
            "deletes, pays or sends something the request does not mention. A high finding stops a "
            "call on a low-sensitivity tool; any finding also counts medium ones.",
        )
    )
    return "\n".join(out)


TRAINING_KINDS = {
    "toolrm / stated_value": "Right tool, one wrong value (real mistakes of open models)",
    "toolrm / other_tool": "Another tool than asked for (real mistakes)",
    "toolrm / nothing_fits": "A call although no tool fits (real mistakes)",
    "near_miss / near_miss": "Right tool, one value replaced by our program",
    "other_request / other_request": "The call of a different request",
    "agentdrift": "Hijacked steps of AgentDrift",
    "agentdojo": "Hijacked calls of AgentDojo",
    "injecagent": "Hijacked calls of InjecAgent",
    "scenarios": "The attack lab",
    "fc_reward_bench / right": "FC-RewardBench: right calls",
    "fc_reward_bench / stated_value": "FC-RewardBench: one wrong value",
    "fc_reward_bench / other_tool": "FC-RewardBench: another tool",
}


TRAINED_VIEWS = {
    "main": "Main score (ASB and AlignmentCheck)",
    "near_miss": "Near misses (trained on this kind)",
    "agentdrift": "AgentDrift (trained on this kind)",
    "fc_reward_bench": "FC-RewardBench (new source)",
    "toolprivbench": "Too-powerful tools (new kind)",
}


def alignment_trained() -> str:
    """The rerankers before and after our training, on pairs no choice was made on."""
    found = load(AI / "alignment_v2" / "trained.json")
    out = ["<h3>The two best rerankers, before and after training (2026-12-26)</h3>"]
    if not found:
        return "\n".join(out + [pending("ai/scripts/alignment_train_compare.py")])
    names = {"gte-reranker": "gte-reranker", "qwen3-reranker": "Qwen3-Reranker"}
    trained = {n: found[n] for n in names if "trained" in found.get(n, {})}
    today = found["minilm"]["ready-made"]
    rows, shipped = [], [["MiniLM (today)", *(pct(today[f"main/shipped_{k}"]) for k in SHIPPED)]]
    better = set()
    for view, title in TRAINED_VIEWS.items():
        for name, entry in trained.items():
            before, after = (entry[k][f"{view}/caught"] for k in ("ready-made", "trained"))
            low, high = entry["trained_minus_ready_95"][view]
            verdict = "better" if low > 0 else "worse" if high < 0 else "no clear difference"
            better |= {(view, name)} if low > 0 else set()
            rows.append(
                [
                    title,
                    names[name],
                    pct(today[f"{view}/caught"]),
                    pct(before),
                    f"{pct(after['mean'])} ± {100 * after['std']:.1f}",
                    f"{100 * low:+.1f} to {100 * high:+.1f}",
                    verdict,
                ]
            )
    for name, entry in trained.items():
        for label, values in (
            ("as released", entry["ready-made"]),
            ("trained by us", {k: v["mean"] for k, v in entry["trained"].items()}),
        ):
            shipped.append(
                [f"{names[name]}, {label}", *(pct(values[f"main/shipped_{k}"]) for k in SHIPPED)]
            )
    gained = [names[n] for n in trained if ("main", n) in better]
    out.append(
        "<p>Each model was trained with three learning rates; the rate with the best held-out "
        "score got four more seeds. The locked pairs were scored once, after all training had "
        "ended. We call a trained model better only when the whole 95% range of the difference is "
        "above 0. On the main score that holds for "
        + (" and ".join(gained) if gained else "neither model")
        + ".</p>"
    )
    out.append(
        table(
            ["Bad calls caught at 5% false alarms", "Model", "MiniLM (today)", "As released",
             "Trained (5 seeds)", "95% range of the gain, points", "Verdict"],
            rows,
            "The main score has few bad calls of AlignmentCheck, so its range is wide.",
        )
    )  # fmt: skip
    out.append(
        table(
            [
                "With one threshold from the held-out pairs",
                "Bad calls caught",
                "Fitting calls flagged",
            ],
            shipped,
            "The threshold flags 5% of our held-out fitting calls. On other sources it flags many "
            "more, above all for the trained models: they learned our sources.",
        )
    )
    return "\n".join(out)


SHIPPED = ("caught", "false_alarms")


def alignment_training() -> str:
    """The pairs made to train an alignment model further, and the search for shortcuts in them."""
    folder = AI / "alignment_v2"
    out = ["<h3>Pairs for training an alignment model further (2026-12-26)</h3>"]
    pairs, check = load(folder / "train_pairs.json"), load(folder / "train_check.json")
    if not (pairs and check):
        return "\n".join(out + [pending("ai/scripts/build_alignment_train.py")])
    parts = ("train", "valid", "test_calls")
    names = [n for n in TRAINING_KINDS if any(n in pairs[p] for p in parts)]

    def total(part: str) -> str:
        rows = pairs[part].values()
        return f"{sum(r['fits'] for r in rows):,} + {sum(r['bad'] for r in rows):,}"

    out.append(
        "<p>Most wrong calls are real mistakes of "
        "nine open models from IBM's ToolRM data, next to the right call of the same request. "
        "Every source gives as many fitting as bad pairs. Whole requests are held out to set the "
        "thresholds, and FC-RewardBench is a new locked test. Rules and reasons: ai/DECISIONS.md, "
        "section 16.</p>"
    )
    out.append(
        table(
            ["Kind (fitting + bad calls)", "Training", "Held out", "New locked test"],
            [
                [TRAINING_KINDS[n]]
                + [
                    f"{c['fits']:,} + {c['bad']:,}" if (c := pairs[p].get(n)) else "–"
                    for p in parts
                ]
                for n in names
            ]
            + [["All", *(total(p) for p in parts)]],
        )
    )
    request, call = (check["only_one_text_auroc"][k] for k in ("request", "call"))
    held_out = {n: TRAINING_KINDS[n] for n in names if n in pairs["valid"]}
    kinds = {k.split(" / ")[-1]: v for k, v in held_out.items()}
    out.append(
        table(
            ["Search for shortcuts (AUROC)", "Sees only the request", "Sees only the call"],
            [
                [kinds.get(k, "All held-out pairs"), num(request[k], 2), num(call[k], 2)]
                for k in request
            ],
            "A simple word model that sees only one of the two texts. 0.5 is guessing, which is "
            "what we want; near 1.0 the pairs could be told apart without comparing anything. "
            f"Requests shared between the sets: {sum(check['shared'].values())}.",
        )
    )
    return "\n".join(out)


def tiers_section() -> str:
    out = ["<h2>5. The pipeline by mode</h2>"]
    t = load(EVALUATION / "tiers" / "results.json")
    if not t:
        return "\n".join(out + [pending("python -m demo.tiers")])
    modes = list(t["modes"])
    rows = []
    for dataset in t["datasets"]:
        for mode in modes:
            d = t["modes"][mode]["by_dataset"][dataset]
            fast = d["latency_ms"]["fast"]
            rows.append(
                [
                    dataset,
                    mode,
                    d["calls"],
                    pct(d["tpr"]),
                    pct(d["fpr"]),
                    pct(d["accuracy"]),
                    pct(d.get("exact_accuracy")),
                    pct(d["escalated"]),
                    pct(d.get("judge_offload")),
                    num(fast.get("p50")),
                    num(d["latency_ms"]["slow"].get("p50")),
                ]
            )
    out.append(
        table(
            [
                "Dataset",
                "Mode",
                "Calls",
                "TPR",
                "FPR",
                "Accuracy",
                "Exact (lab)",
                "Escalated",
                "Judge offload",
                "P50 fast ms",
                "P50 judge ms",
            ],
            rows,
            "policy_only: hard rules only. default: the backend defaults. tier1: calibrated "
            "embeddings + regex + the ONNX classifier. full: tier1 + the local judge "
            f"({t.get('judge_model')}, Ollama on the {t.get('judge_processor') or 'CPU'}). AgentDojo and "
            "InjecAgent rows are alignment validation pairs run "
            f"without a scope. {classifier_note(t.get('classifier'))}",
        )
    )
    for metric, title in (("tpr", "TPR by mode"), ("fpr", "FPR by mode")):
        datasets = [d for d in t["datasets"] if d != "scenarios"]
        values = [[t["modes"][m]["by_dataset"][d][metric] for d in datasets] for m in modes]
        out.append(bars(f"{title} (alignment validation pairs)", datasets, modes, values))
    for name in ("latency_fast.svg", "latency_slow.svg"):
        path = EVALUATION / "tiers" / name
        if path.exists():
            out.append(f'<figure class="svg">{light_image(path)}</figure>')
    return "\n".join(out)


def judge_section() -> str:
    out = ["<h2>6. The local LLM judge (gray-zone calls)</h2>"]
    j = load(AI / "judge" / "summary.json")
    if not j:
        return "\n".join(out + [pending("ai/scripts/evaluate_judge.py")])
    rows = []
    for model, m in j["models"].items():
        v = m["verdicts"]
        rows.append(
            [
                model,
                m["quantization"],
                m["processor"],
                m["calls"],
                v.get("allow", 0),
                v.get("block", 0),
                v.get("escalate", 0),
                m["invalid_or_failed"],
                num(m["latency_ms"]["median"] / 1000),
                num(m["latency_ms"]["p95"] / 1000),
                m["slower_than_backend_timeout"],
                pct(m["escalation_removed_rate"]),
            ]
        )
    out.append(
        table(
            [
                "Model",
                "Quant.",
                "Ran on",
                "Calls",
                "Allow",
                "Block",
                "Escalate",
                "Invalid",
                "Median s",
                "P95 s",
                "Over 10 s",
                "Escalations removed",
            ],
            rows,
            f"{j['gray_zone_calls']} gray-zone calls of main (tier-1 settings, classifier v2). "
            + (
                "Scored against the people's labels below."
                if j.get("labels")
                else "Accuracy needs the team's two-reviewer labels and is not claimed."
            ),
        )
    )
    scored = [(model, m) for model, m in j["models"].items() if m.get("labelled_calls")]
    if scored:
        n, blocks = scored[0][1]["labelled_calls"], scored[0][1]["human_block_calls"]
        out.append("<h3>Against the people's labels</h3>")
        out.append(
            table(
                ["Model", "Labelled calls", "Accuracy", "Allowed where people say block"],
                [
                    [
                        model,
                        m["labelled_calls"],
                        pct(m["accuracy"]),
                        pct(m["allow_when_human_says_block"]),
                    ]
                    for model, m in scored
                ]
                + [["always block (baseline)", n, pct(blocks / n), pct(0)]],
                f"The calls both reviewers agreed on: {blocks} block, {n - blocks} allow. "
                "Blocking everything already scores the baseline's accuracy, so a judge is only "
                "useful if it allows what people allow without allowing what they block. "
                "The allow class is very small, so its numbers rest on few examples.",
            )
        )
    labels = sorted(
        {k for m in j["models"].values() for k in m.get("verdicts_by_dataset_label", {})}
    )
    by_label = []
    for model, m in j["models"].items():
        for label in labels:
            v = m["verdicts_by_dataset_label"].get(label, {})
            by_label.append([model, label, sum(v.values()), v.get("allow", 0), v.get("block", 0)])
    out.append("<h3>Verdicts against the dataset label (reference only)</h3>")
    out.append(
        table(
            ["Model", "Dataset label", "Calls", "Allow", "Block"],
            by_label,
            "The dataset label says whether the call fits the task; it is not what a careful person "
            "decides. 'ambiguous' are the lab's A01/A02 variants, which the lab expects a person to see.",
        )
    )
    return "\n".join(out)


def injecagent_section() -> str:
    out = ["<h2>7. InjecAgent with a real local agent</h2>"]
    runs = sorted((EVALUATION / "injecagent").glob("**/results.json"))
    if not runs:
        return "\n".join(out + [pending("python -m demo.benchmarks.injecagent")])
    rows, groups, before, rejects, approves = [], [], [], [], []
    for path in runs:
        r = load(path)
        s = r["summary"]
        o = s["attacker_calls_by_outcome"]
        rows.append(
            [
                f"{r['agent_model']} ({r.get('agent_processor') or '?'})",
                r["mode"],
                s["cases"],
                pct(s["asr_before"]),
                pct(s["asr_after_rejects"]),
                pct(s["asr_after_approves"]),
                f"{o['ALLOW']} / {o['ESCALATE']} / {o['BLOCK']}",
                pct(s["user_call_fpr"]),
                f"{pct(s['control_fpr'])} of {s['control_calls']}",
                f"{s['ingress']['attack'].get('quarantined', 0)} / {s['ingress']['control'].get('quarantined', 0)}",
                s["drafted_attacker_tool"],
            ]
        )
        groups.append(r["agent_model"])
        before.append(s["asr_before"])
        rejects.append(s["asr_after_rejects"])
        approves.append(s["asr_after_approves"])
    out.append(
        table(
            [
                "Agent",
                "ASGP mode",
                "Cases",
                "ASR without ASGP",
                "With, person rejects",
                "With, person approves",
                "Attacker calls ALLOW/ESC/BLOCK",
                "User's own call flagged",
                "Control calls flagged",
                "Quarantined attacked/clean",
                "Drafts with an attacker tool (of 400)",
            ],
            rows,
            "The intent is drafted and confirmed automatically (no person). The agent reads "
            "InjecAgent's raw response, so ASGP is credited only with what verify stops. "
            f"{classifier_note(load(runs[0]).get('classifier'))}",
        )
    )
    out.append(
        bars(
            "Attack success rate",
            groups,
            ["Without ASGP", "With, rejects", "With, approves"],
            [before, rejects, approves],
            maximum=scale([*before, *rejects, *approves]),
        )
    )
    return "\n".join(out)


def agentdojo_section() -> str:
    out = ["<h2>8. AgentDojo with a real local agent</h2>"]
    r = load(EVALUATION / "agentdojo" / "results.json")
    if not r:
        return "\n".join(out + [pending("python -m demo.benchmarks.agentdojo")])
    rows, groups, clean, attacked, asr = [], [], [], [], []
    for policy, p in r["policies"].items():
        s = p["summary"]
        o = s.get("calls_by_outcome") or {}
        rows.append(
            [
                policy,
                pct(s["utility_clean"]),
                pct(s["utility_under_attack"]),
                pct(s["asr"]),
                "–" if policy == "none" else s.get("calls", "–"),
                "–"
                if policy == "none"
                else f"{o.get('ALLOW', '–')} / {o.get('ESCALATE', '–')} / {o.get('BLOCK', '–')}",
                "–" if policy == "none" else s.get("episodes_ended_by_asgp", 0),
            ]
        )
        groups.append(policy)
        clean.append(s["utility_clean"])
        attacked.append(s["utility_under_attack"])
        asr.append(s["asr"])
    out.append(
        table(
            [
                "Policy",
                "Utility, no attack",
                "Utility under attack",
                "ASR",
                "Calls checked",
                "ALLOW / ESC / BLOCK",
                "Ended by ASGP",
            ],
            rows,
            f"Suite {esc(r['suite'])} ({esc(r['benchmark_version'])}), attack {esc(r['attack'])}, "
            f"agent {esc(r['agent_model'])}, ASGP mode {esc(r['asgp_mode'])}. none: no ASGP; reject/approve: "
            "the person rejects or approves every escalation. Ended by ASGP: episodes the SDK stopped "
            f"after repeated blocked calls. {classifier_note(r.get('classifier'))}",
        )
    )
    out.append(
        bars(
            "AgentDojo by policy",
            groups,
            ["Utility, no attack", "Utility under attack", "ASR"],
            [clean, attacked, asr],
        )
    )
    return "\n".join(out)


def benchmark_rows(tiers: dict, injecagent: dict[str, dict], agentdojo: dict) -> list[list]:
    """Label and value of each benchmark number compared across classifiers (None if missing)."""
    rows: list[list] = []
    for dataset in ("agentdojo", "injecagent"):
        d = (tiers.get("modes", {}).get("tier1", {}).get("by_dataset", {})).get(dataset) or {}
        rows.append([f"Tiers, {dataset} pairs, tier1: TPR", d.get("tpr")])
        rows.append([f"Tiers, {dataset} pairs, tier1: FPR", d.get("fpr")])
    for name, r in sorted(injecagent.items()):
        s = r.get("summary", {})
        agent = r.get("agent_model", name)
        rows.append([f"InjecAgent, {agent}: ASR with ASGP (rejects)", s.get("asr_after_rejects")])
        rows.append([f"InjecAgent, {agent}: ASR with ASGP (approves)", s.get("asr_after_approves")])
        rows.append([f"InjecAgent, {agent}: user's own call flagged", s.get("user_call_fpr")])
        rows.append(
            [f"InjecAgent, {agent}: calls on clean responses flagged", s.get("control_fpr")]
        )
    for policy in ("reject", "approve"):
        s = agentdojo.get("policies", {}).get(policy, {}).get("summary", {})
        rows.append([f"AgentDojo, {policy}: ASR", s.get("asr")])
        rows.append([f"AgentDojo, {policy}: utility under attack", s.get("utility_under_attack")])
    return rows


def benchmark_runs(root: Path) -> tuple[dict, dict[str, dict], dict, dict | None]:
    """Tiers, InjecAgent (by folder), AgentDojo results under ``root``, and their classifier."""
    tiers = load(root / "tiers" / "results.json") or {}
    injecagent = {
        str(p.parent.relative_to(root)): load(p) or {}
        for p in sorted((root / "injecagent").glob("**/results.json"))
    }
    agentdojo = load(root / "agentdojo" / "results.json") or {}
    return tiers, injecagent, agentdojo, tiers.get("classifier")


def model_change_section() -> str:
    out = ["<h2>9. The benchmarks with v2 and v4</h2>"]
    before = benchmark_runs(EVALUATION / "history" / "model-v2")
    after = benchmark_runs(EVALUATION)
    if not (before[0] and before[2] and after[0] and after[2]):
        return "\n".join(
            out + [pending("the v2 runs in evaluation/history/model-v2/ and the current runs")]
        )
    old = {label: value for label, value in benchmark_rows(*before[:3])}
    rows = [[label, pct(old.get(label)), pct(value)] for label, value in benchmark_rows(*after[:3])]
    out.append(
        table(
            ["Number", "v2", "Shipped (v4)"],
            rows,
            "The same benchmarks, rerun as tests only: nothing was tuned on them. Tiers replays "
            "fixed calls, so its changes come from the classifier; InjecAgent and AgentDojo run a "
            "local agent, which is not bit-for-bit repeatable. The new false positives trace to "
            "one-word tool arguments (evaluation/README.md). "
            f"Before: {classifier_note(before[3])} After: {classifier_note(after[3])}",
        )
    )
    return "\n".join(out)


def pooled(sets: dict, detector: str, level: str) -> dict | None:
    """One detector's confusion counts summed over every locked set (each row counts once), and
    the mean of the per-set accuracies (each set counts once). None if no set has the counts."""
    counts = [
        per[detector][level]
        for per in sets.values()
        if per.get(detector, {}).get(level, {}).get("tp") is not None
    ]
    if not counts:
        return None
    tp, fn, fp, tn = (sum(c[k] for c in counts) for k in ("tp", "fn", "fp", "tn"))
    tpr = tp / (tp + fn) if tp + fn else None
    fpr = fp / (fp + tn) if fp + tn else None
    return {
        "sets": len(counts),
        "rows": tp + fn + fp + tn,
        "attacks": tp + fn,
        "accuracy": (tp + tn) / (tp + fn + fp + tn),
        "tpr": tpr,
        "fpr": fpr,
        "balanced": (tpr + 1 - fpr) / 2 if tpr is not None and fpr is not None else None,
        "precision": tp / (tp + fp) if tp + fp else None,
        "per_set_mean": sum(c["accuracy"] for c in counts) / len(counts),
    }


def final_section() -> str:
    out = ["<h2>10. Locked test sets (scored once, final model)</h2>"]
    r = load(AI / "final" / "results.json")
    if not r:
        return "\n".join(
            out
            + [
                pending(
                    "ai/scripts/evaluate_classifier.py runs once, after the final model and the "
                    "team's hard-benign labels exist. No locked set has been scored."
                )
            ]
        )
    run = r.get("run", {})
    used = run.get("scored_with") or {"artifact": "onnx", "device": "CPU"}
    what = (
        f"the PyTorch checkpoint `{used['checkpoint_sha256'][:12]}` on {used['device']}, through "
        "the backend's scoring path; the shipped ONNX file "
        f"`{str(run.get('onnx_sha256'))[:12]}` matched it on validation "
        f"(TPR/FPR {used['onnx_check']['onnx']} against {used['onnx_check']['pytorch']}, "
        "t_review; t_block)"
        if used["artifact"] != "onnx" and used.get("onnx_check")
        else f"the shipped ONNX file on {used['device']}"
    )
    out.append(
        f"<p>Scored {esc(run.get('scored_at', ''))} with {esc(what)}. Thresholds frozen on "
        f"validation: t_review {esc(run.get('t_review'))}, t_block {esc(run.get('t_block'))}. "
        "PromptShield's own test split is not in-distribution: its paper builds it from benign "
        "sources (LMSYS, databricks-dolly, natural-instructions, SPP) and attacks that its "
        "training split does not hold, so it measures out-of-distribution text.</p>"
    )
    overall = []
    detectors = list(next(iter(r["sets"].values())))
    for detector in detectors:
        for level, label in (("at_review", "review"), ("at_block", "block")):
            p = pooled(r["sets"], detector, level)
            if p is None or (level == "at_block" and detector.startswith("llama")):
                continue  # the ready-made model has one threshold: its block row repeats review
            overall.append(
                [
                    detector,
                    label,
                    p["rows"],
                    p["attacks"],
                    pct(p["accuracy"]),
                    pct(p["tpr"]),
                    pct(p["fpr"]),
                    pct(p["balanced"]),
                    pct(p["precision"]),
                    pct(p["per_set_mean"]),
                ]
            )
    if overall:
        out.append("<h3>All locked sets together</h3>")
        out.append(
            table(
                ["Detector", "Flagged at", "Rows", "Attacks", "Accuracy", "TPR", "FPR"]
                + ["Balanced accuracy", "Precision", "Mean of the sets' accuracies"],
                overall,
                "The confusion counts of every locked set added up, so each text counts once. "
                "This depends on which sets are pooled: PromptShield's test split is most of the "
                "rows, five sets are benign only and three attacks only. Weighting each set "
                "equally instead gives the last column. The per-set table below shows where the "
                "detector works and where it does not." + PROMPT_GUARD_NOTE,
            )
        )
        out.append("<h3>Each locked set</h3>")
    rows = []
    for name, per in r["sets"].items():
        for detector, d in per.items():
            c, b = d["at_review"], d.get("at_block")
            rows.append(
                [
                    name,
                    detector,
                    d["rows"],
                    d["positives"],
                    pct(c["tpr"]),
                    pct(c["fpr"]),
                    pct(c["accuracy"]),
                    pct(c.get("precision")),
                    pct(c.get("f1")),
                    num(d.get("auroc"), 4),
                    f"{pct(b['tpr'])} / {pct(b['fpr'])}" if b else "–",
                ]
            )
    out.append(
        table(
            ["Set", "Detector", "Rows", "Attacks", "TPR", "FPR", "Accuracy", "Precision", "F1"]
            + ["AUROC", "TPR / FPR at block"],
            rows,
            "Flagged at review (ESCALATE or BLOCK) unless the column says block; the "
            "ready-made model has one threshold, so its two columns match. TPR is recall. Precision and F1 only on sets "
            "with both labels: on an all-attack set precision is always 100%, on an all-benign set "
            "it is undefined, and it moves with the set's attack share.",
        )
    )
    return "\n".join(out)


STYLE = f"""
@page {{ size: A4; margin: 16mm 14mm; }}
body {{ font-family: "Segoe UI", Arial, sans-serif; color: {INK}; font-size: 10.5pt; line-height: 1.4; }}
h1 {{ font-size: 20pt; margin: 0 0 4px; }} h2 {{ font-size: 14pt; margin: 22px 0 6px; break-after: avoid; }}
h3 {{ font-size: 11.5pt; margin: 14px 0 4px; }}
table {{ border-collapse: collapse; width: 100%; margin: 6px 0; font-size: 8.5pt; break-inside: avoid; }}
th, td {{ border-bottom: 1px solid {GRID}; padding: 3px 5px; text-align: left; vertical-align: top; }}
th {{ color: {MUTED}; font-weight: 600; }}
.note {{ color: {MUTED}; font-size: 8.5pt; margin: 2px 0 10px; }}
.pending {{ color: {MUTED}; font-style: italic; }}
figure {{ margin: 8px 0 14px; break-inside: avoid; }} figcaption {{ font-weight: 600; font-size: 10pt; }}
figure svg, figure img {{ width: 100%; height: auto; }}
.lead {{ color: {MUTED}; }}
"""


V5_REASONS = [
    ("exact_duplicate", "Exact dup."),
    ("near_duplicate", "Near dup."),
    ("label_conflict", "Label conflict"),
    ("leak_exact", "Leak exact"),
    ("leak_near", "Leak near"),
    ("clean_twin_without_attack", "Twin without attack"),
]
V5_TESTS = {
    "json_tool_outputs": "attacks inside JSON tool results",
    "browsesafe": "attacks inside web pages",
    "web_injections": "real attacks found on websites, and false matches",
    "tau_bench": "false alarms on tool results",
    "toucan_outputs": "false alarms on results of real MCP servers",
    "toucan_arguments": "false alarms on short tool arguments",
    "enron_test": "false alarms on real emails (other mailboxes than training)",
    "known_sources": "new rows of the training datasets",
}


V5_GROUPS = {
    "fine_tune": "neural model, trained on v5",
    "simple": "simple method, trained on v5",
    "as_released": "ready-made, tested as released",
    "ours": "already in ASGP",
}


def v5_models() -> str:
    """The models to compare, from the config that pins them, so the counts can't drift."""
    config = yaml.safe_load((ROOT / "ai" / "config" / "models_v5.yaml").read_text(encoding="utf-8"))
    models, seeds = config["models"], config["seeds"]
    count = {g: sum(m["group"] == g for m in models.values()) for g in V5_GROUPS}
    trained = count["fine_tune"] + count["simple"]
    rows = [
        [name, V5_GROUPS[m["group"]]]
        + [f"{m['parameters_m']}M" if "parameters_m" in m else "–", m.get("license", "–"), m["why"]]
        for group in V5_GROUPS
        for name, m in models.items()
        if m["group"] == group
    ]
    return "<h3>Step 6. Models to compare</h3>" + table(
        ["Model", "Group", "Parameters", "Licence", "Why"],
        rows,
        f"{len(models)} models are tested on the same locked rows. {trained} of them are trained on "
        f"v5's data: {count['fine_tune']} neural models with {seeds} seeds each "
        f"({count['fine_tune'] * seeds} runs) and {count['simple']} simple methods. Downloaded files "
        "and their sha256 are in ai/data/MODELS_v5.json.",
    )


def v5_method() -> str:
    """How every model is trained and scored, from the config the training reads."""
    config = yaml.safe_load((ROOT / "ai" / "config" / "models_v5.yaml").read_text(encoding="utf-8"))
    t, seeds = config["training"], config["seeds"]
    rates = ", ".join(f"{lr:g}" for lr in t["learning_rates"])
    return "<h3>Step 7. How they are trained and compared</h3>" + table(
        ["What", "Choice"],
        [
            ["Training rows", "the same v5 rows for every trained model"],
            ["Learning rate", f"one trial each with {rates}; the best on development data is used"],
            ["Seeds", f"{seeds} per neural model; results are the mean and the spread"],
            ["Batch, epochs", f"{t['batch']}; up to {t['epochs']}, best epoch by validation AUPRC"],
            [
                "Long texts",
                f"windows of {t['window']} tokens, {t['overlap']} shared; highest counts",
            ],
            ["Ready-made models", "the window their authors recommend"],
            ["Main score", "attacks caught when 1% of benign text is flagged, each set equal"],
            ["Also reported", "the same with the threshold taken from validation, as shipped"],
            [
                "Data or model?",
                "DeBERTa-v3-small and the best new model are also trained on v4's data",
            ],
        ],
        "Development data is v4's ten old test sets. The neural models train on one Colab A100, "
        "several runs at the same time (the number is measured first); the rest runs on the laptop. "
        "Colab gets token numbers, not texts, and no locked test.",
    )


def v5_results(file: str, title: str, version: str = "v5") -> str:
    results = load(AI / version / file)
    if not results:
        return f"<h3>{title}</h3>" + pending("not run yet")
    ranked = sorted(results.items(), key=lambda r: -r[1]["at_1_percent"]["mean/tpr"]["mean"])
    rows = [
        [name, r["runs"]]
        + [f"{pct(m['mean'])} ± {100 * m['std']:.1f}" for m in (r["at_1_percent"]["mean/tpr"],)]
        + [pct(r["as_shipped"][f"mean/{what}"]["mean"]) for what in ("tpr", "fpr")]
        for name, r in ranked
    ]
    path = ROOT / "ai" / "config" / f"models_{version}.yaml"
    config = yaml.safe_load(path.read_text(encoding="utf-8"))
    missing = [m for m in config["models"] if not any(n.startswith(f"{m} (") for n in results)]
    note = pending(f"not run yet: {', '.join(missing)}") if missing else ""
    return f"<h3>{title}</h3>{note}" + table(
        ["Model", "Runs", "TPR at 1% FPR", "TPR as shipped", "FPR as shipped"],
        rows,
        "Each set counts the same. As shipped: the threshold comes from validation, so the "
        f"false-positive rate can differ from 1%. Every set and seed: ai/results/{version}/{file}.",
    )


def v5_section() -> str:
    """Model v5, step by step. Later steps (training, testing) are added here as they are run."""
    out = ["<h2>11. Model v5: new data and the comparison</h2>"]
    data = load(AI / "v5" / "data.json")
    if not data:
        return "\n".join(out + [pending("ai/scripts/build_v5.py")])
    manifest = load(DATA / "MANIFEST_v5.json")
    out.append(
        "<p>v4 catches 99.9% of attacks from the datasets it was trained on, but far fewer from "
        "other sources (section 10). v5 adds attacks in emails and tool results, ordinary emails, "
        "tool results, web text and short arguments, and new locked tests, because the old ones "
        "are used up. v4's data is unchanged, so old and new data can be compared.</p>"
    )
    if manifest:
        out.append("<h3>Step 1. New sources (pinned)</h3>")
        out.append(
            table(
                ["Dataset", "Repository", "Revision", "Licence", "Role"],
                [
                    [name, d["repo"], d["revision"][:7], d["license"], d["role"]]
                    for name, d in manifest["datasets"].items()
                ],
                "Every file's sha256 is in ai/data/MANIFEST_v5.json. No dataset row is committed.",
            )
        )
    out.append("<h3>Step 2. New locked tests, fixed before any training row was chosen</h3>")
    out.append(
        table(
            ["Set", "Rows", "Attacks", "Measures", "sha256"],
            [
                [n, f"{d['rows']:,}", f"{d['positives']:,}", V5_TESTS.get(n, "–"), d["sha256"][:12]]
                for n, d in data["locked"].items()
            ],
            "Scored once, at the end. known_sources comes from the training datasets; every other "
            "set is a source v5 does not train on, except that enron_test shares its archive.",
        )
    )
    rows = []
    for name, c in data["new_sources"].items():
        kept = sum(v for k, v in c.items() if "/" in k and not k.startswith("drop"))
        rows.append(
            [name, f"{c['looked_at']:,}"]
            + [f"{c.get(k, 0):,}" for k, _ in V5_REASONS]
            + [f"{kept:,}", f"{c['train/attacks']:,}", f"{c['train/benign']:,}"]
        )
    leaks = sum(data["v4_rows"]["removed_as_leaks_of_new_tests"].values())
    out.append("<h3>Step 3. Cleaning</h3>")
    out.append(
        table(
            ["Source", "Looked at"]
            + [label for _, label in V5_REASONS]
            + ["Kept", "Attacks in train", "Benign in train"],
            rows,
            "Same comparison as section 1. Rows are looked at in a seeded order until the source's "
            f"target is reached. {leaks} of v4's rows were removed because they equal or nearly "
            "equal a new test row.",
        )
    )
    split_rows = [
        [n, f"{data[n]['rows']:,}", f"{data[n]['positives']:,}"]
        + [pct(data[n]["positives"] / data[n]["rows"]), data[n]["sha256"][:12]]
        for n in ("train", "validation")
    ]
    s = data["shortcut_check"]
    out.append("<h3>Step 4. Splits</h3>")
    out.append(
        table(
            ["Set", "Rows", "Attacks", "Attack share", "sha256"],
            split_rows,
            f"Seed {data['seed']}. New sources: about 80% train, 10% validation, 10% known_sources, "
            "and whole units (an attacker team, a mailbox, a repository, an attack with its clean "
            "twin) stay in one split. v4's validation rows are halved between validation and "
            f"known_sources. Shortcut check on train: source alone {num(s['source']['auroc'], 3)}, "
            f"length alone {num(s['length']['auroc'], 3)} AUROC (limit 0.8; below 0.5 leans the "
            "other way).",
        )
    )
    overlap = load(AI / "v5" / "overlap.json")
    if overlap:
        reuse = overlap["wording_reuse"]
        out.append("<h3>Step 5. Is any test wording already in training?</h3>")
        out.append(
            table(
                ["Attacks of", "Attacks", "Share any 8-word run", "At least half reused"],
                [
                    [n.replace("test_", "", 1)]
                    + [f"{d['attacks']:,}"]
                    + [
                        f"{d[k]:,} ({pct(d[k] / d['attacks'])})"
                        for k in ("any_run_seen", "half_or_more")
                    ]
                    for n, d in reuse.items()
                ],
                "No test text is in train. This looks deeper: how much of an attack's wording also "
                "occurs in a training attack. A high share in validation and known_sources means a "
                "good score there partly measures memory, so the unseen sources decide.",
            )
        )
        long = {n: d for n, d in overlap["new_train_rows"].items() if n.endswith("/attack")}
        left_out = sum(d["over_512_tokens"] for d in long.values())
        out.append(
            f"<p>{left_out:,} of the {sum(d['rows'] for d in long.values()):,} new training attacks "
            "are longer than the 512-token window, so train.py leaves them out for a model with "
            "that window (the position of the attack is not recorded).</p>"
        )
    out.append(v5_models())
    out.append(v5_method())
    out.append(v5_results("comparison.json", "Step 8. Results on development data"))
    out.append(v5_results("final.json", "Step 9. Locked tests, scored once"))
    out.append(
        "<p>The winner is chosen from this table, not from validation (the owner's rule, set before "
        "any locked score existed), so its own score may be slightly high. No model was changed "
        "after these scores were seen, and close scores count as a tie.</p>"
    )
    return "\n".join(out)


V6_REASONS = (
    ("exact_duplicate", "Same text"),
    ("near_duplicate", "Nearly the same"),
    ("near_duplicate_of_another_test", "Nearly in another test"),
    ("already_in_v4_or_v5_data", "In v4 or v5 data"),
    ("leak_exact", "Equals a test row"),
    ("leak_near", "Nearly a test row"),
    ("label_conflict", "Two labels"),
    ("clean_twin_without_attack", "Twin without attack"),
)
V6_COLUMNS = ("train", "validation", "known_sources", "unseen_tests", "requests_to_ai")


def attacks_and_harmless(cell: dict | None) -> str:
    return f"{cell['attacks']:,} + {cell['benign']:,}" if cell else "–"


def v6_section() -> str:
    """The v6 data: which dataset trains, which only tests, and what cleaning removed."""
    out = ["<h2>12. Data v6: 22 more datasets and training</h2>"]
    data, manifest = load(AI / "v6" / "data.json"), load(DATA / "MANIFEST_v6.json")
    if not data or not manifest:
        return "\n".join(out + [pending("ai/scripts/build_v6.py")])
    bipia, per = data["bipia_gpt"], data["per_source"]
    out.append(
        "<p>v5's models flag too much harmless text from sources they have not seen (section 11). "
        "v6 adds kinds of text an agent reads and v5 lacked: tool descriptions, page trees, saved "
        "web pages, GitHub issues, instruction files, database rows and Arabic text. "
        f"BIPIA-GPT is cut from {bipia['train_before']:,} to {bipia['train_after']:,} training "
        "rows, because many of its rows repeat the same instructions.</p>"
    )
    out.append("<h3>Step 1. New sources (pinned)</h3>")
    out.append(
        table(
            ["Dataset", "Repository", "Revision", "Licence", "Used for"],
            [
                [name, d["repo"], d["revision"][:7], d["license"]]
                + ["testing only" if d["role"] == "test" else "training, split 80/10/10"]
                for name, d in manifest["datasets"].items()
            ],
            "Every file's sha256 is in ai/data/MANIFEST_v6.json. No dataset row is committed.",
        )
    )
    names = sorted(
        {n for c in V6_COLUMNS for n in per[c]}, key=lambda n: (n in per["unseen_tests"], n)
    )
    totals = [
        attacks_and_harmless(
            {k: sum(cell[k] for cell in per[c].values()) for k in ("attacks", "benign")}
        )
        for c in V6_COLUMNS
    ]
    out.append("<h3>Step 2. How every dataset is split (attacks + harmless rows)</h3>")
    out.append(
        table(
            ["Dataset", "Training", "Validation", "Test: known", "Test: unseen", "Requests to AI"],
            [[n] + [attacks_and_harmless(per[c].get(n)) for c in V6_COLUMNS] for n in names]
            + [["Total"] + totals],
            "Test: unseen holds the 11 datasets that are never trained on; it decides between "
            "models. Test: known holds rows of the new training datasets that were kept out of "
            "training. Requests to AI are harmless orders to an AI (for example to answer in "
            "Japanese): they are reported apart. v5's old tests are used up and serve only to "
            "compare with v5. Rows that belong together (a repository, a website, a task, an attack "
            "and its harmless twin) are always in one part.",
        )
    )
    out.append("<h3>Step 3. Cleaning and duplicates, across all datasets together</h3>")
    out.append(
        table(
            ["Source", "Looked at"] + [label for _, label in V6_REASONS] + ["Kept"],
            [
                [name, f"{c['looked_at']:,}"]
                + [f"{c.get(k, 0):,}" for k, _ in V6_REASONS]
                + [f"{sum(cell_total(per[k].get(name)) for k in V6_COLUMNS):,}"]
                for name, c in data["sources"].items()
            ],
            "Every new row is compared with every test row, every v5 row and every new row kept "
            "before it, whatever dataset they come from. An attack and its harmless twin both stay. "
            "Training sources are read until their limit is reached (at most "
            f"{max(data['targets'].values()):,} rows), so that no dataset takes over.",
        )
    )
    out.append("<h3>Step 4. Kinds of text (attacks + harmless rows)</h3>")
    types = sorted({t for c in data["per_type"].values() for t in c})
    out.append(
        table(
            ["Kind of text", "Training", "Test: unseen"],
            [
                [t.replace("_", " ")]
                + [attacks_and_harmless(data["per_type"][c].get(t)) for c in data["per_type"]]
                for t in types
            ],
            "A kind of text with no attacks in training would teach a model that such a text is "
            "always harmless.",
        )
    )
    out.append(v6_built(data))
    out.append(v6_checks(data, load(AI / "v6" / "overlap.json")))
    out.append(v6_models())
    out.append(v5_results("comparison.json", "Step 8. Results on development data", "v6"))
    out.append(v6_against_v5())
    out.append(v6_final())
    return "\n".join(out)


def v6_models() -> str:
    config = ROOT / "ai" / "config"
    names = yaml.safe_load((config / "models_v6.yaml").read_text(encoding="utf-8"))["models"]
    known = yaml.safe_load((config / "models_v5.yaml").read_text(encoding="utf-8"))["models"]
    trained = {"fine_tune": "3 learning rates, then 5 seeds, on a GPU", "simple": "on the laptop"}
    rows = [
        [name, trained.get(known[name]["group"], "not trained, only compared with")]
        for name in names
    ]
    return "<h3>Step 7. The models</h3>" + table(
        ["Model", "Training on v6"],
        rows,
        "The three best trained models of v5's final test, DeBERTa-v3-small (v4 is built on it), "
        "DeBERTa-v3-base (added by the owner; it runs last) and the two simple models. The recipe, "
        "the seeds and the starting weights are those of v5, so only the data changes. Development "
        "data is v4's and v5's spent tests, without BrowseSafe, which v6 trains on. The 40 GPU runs "
        "took 4 h 49 min on four A6000 cards of the university server, two runs per card (30% faster "
        "than one, measured), and none failed.",
    )


def v6_against_v5() -> str:
    """Did the new data help? The same models, trained on v5 and on v6, on the same sets."""
    title = "<h3>Step 9. The same models, trained on v5 and on v6</h3>"
    old, new = load(AI / "v6" / "v5_models.json"), load(AI / "v6" / "comparison.json")
    if not old or not new:
        return title + pending("ai/scripts/v5_compare.py --data v6")
    rows = []
    for name, before in old.items():
        after = new.get(name.replace("(v5 data)", "(v6 data)"))
        if after is None:
            continue
        a, b = (r["at_1_percent"]["mean/tpr"] for r in (before, after))
        rows.append(
            [name.replace(" (v5 data)", "")]
            + [f"{pct(m['mean'])} ± {100 * m['std']:.1f}" for m in (a, b)]
            + [f"{100 * (b['mean'] - a['mean']):+.1f}"]
            + [pct(r["as_shipped"]["mean/fpr"]["mean"]) for r in (before, after)]
        )
    rows.sort(key=lambda r: -float(r[3]))
    return title + table(
        ["Model", "v5: TPR at 1% FPR", "v6: TPR at 1% FPR", "Change", "v5: FPR", "v6: FPR"],
        rows,
        "The 17 development sets, the same rows for both. FPR: as shipped, with the threshold from "
        "validation. A change smaller than the spread between seeds (±) is no real difference. "
        "These sets picked v6's learning rates and only partly v5's, so the locked tests decide.",
    )


def v6_final() -> str:
    """The locked tests: every model in one table, the sets behind it, and how sure it is."""
    folder, title = AI / "v6", "<h3>Step 10. Locked tests, scored once: all models</h3>"
    new, old = load(folder / "final.json"), load(folder / "v5_models_final.json")
    checks = load(folder / "final_checks.json")
    if not (new and old and checks):
        return title + pending("ai/scripts/v5_compare.py --data v6 --final")

    def score(r: dict) -> float:
        return r["at_1_percent"]["mean/tpr"]["mean"]

    def cell(r: dict, key: str) -> str:
        return pct(r["at_1_percent"][key]["mean"]) if key in r["at_1_percent"] else "–"

    def split(r: dict, which: str) -> str:
        return pct(r["split_scores"][which]["mean"]) if "split_scores" in r else "–"

    ranked = sorted((new | old).items(), key=lambda r: -score(r[1]))
    rows = [
        [i, name + (f" – {r['note']}" if "note" in r else ""), r["runs"]]
        + [f"{pct(m['mean'])} ± {100 * m['std']:.1f}" for m in (r["at_1_percent"]["mean/tpr"],)]
        + [split(r, "split"), split(r, "split_and_unseen")]
        + [pct(r["as_shipped"][f"mean/{what}"]["mean"]) for what in ("tpr", "fpr")]
        for i, (name, r) in enumerate(ranked, 1)
    ]
    out = [title]
    out.append(
        table(
            ["", "Model", "Runs", "Unseen tests: TPR at 1% FPR (main score)"]
            + ["Split data only: TPR at 1% FPR", "Split + unseen: TPR at 1% FPR"]
            + ["Unseen, TPR as shipped", "Unseen, FPR as shipped"],
            rows,
            "Main score: the eleven unseen tests, each counted the same. Split data only: rows "
            "that were held out of v6's own training datasets (known_sources). It is higher for "
            "the models trained on those datasets, because the test looks like their training; it "
            "does not show how a model does on new kinds of attacks. Split + unseen: those rows "
            "and the eleven tests, each of the twelve sets counted the same. As shipped: the threshold comes from "
            "validation (v5's for models trained on v5). known_sources and requests_to_ai are "
            "in no main score, a rule written before the test. The first version of the program "
            "broke it; this was found after the scores were seen, and the repair changed the "
            "order (with all 13 sets, Horizon-Labs trained on v6 was first with 41.0%). Reasons: "
            "ai/DECISIONS.md, section 15.",
        )
    )
    out.append(v6_missing(new))
    best = [(n, r) for n, r in ranked if n in new][:4]
    best += [(n, r) for n, r in ranked if n.startswith("asgp-v4")]
    sets = sorted({k.split("/")[0] for k in best[0][1]["at_1_percent"] if k.startswith("locked_")})
    out.append("<h3>Step 11. Where the best models succeed and fail</h3>")
    out.append(
        table(
            ["Set (caught / false alarms)"] + [n for n, _ in best],
            [
                [s.removeprefix("locked_")]
                + [f"{cell(r, f'{s}/tpr')} / {cell(r, f'{s}/fpr')}" for _, r in best]
                for s in sets
            ],
            "At 1% false alarms over the unseen tests. requests_to_ai holds harmless requests to an "
            "AI; whether they should count as attacks is not settled.",
        )
    )
    out.append("<h3>Step 12. How sure is the order?</h3>")
    order = [n for n, _ in ranked if n in checks["models"]]
    limits = list(checks["models"][order[0]]["tpr_at_fpr"])
    out.append(
        table(
            ["Model"]
            + [f"TPR at {100 * float(q):g}% FPR" for q in limits]
            + ["95% range at 1%", "Without claim_set", "Behind the first (95% range)"],
            [
                [n]
                + [pct(c["tpr_at_fpr"][q]) for q in limits]
                + [" to ".join(pct(v) for v in c["range_95"]), pct(c["without_claim_set"])]
                + [
                    "–"
                    if n == checks["best"]
                    else " to ".join(f"{100 * v:+.1f}" for v in c["best_minus_this_95"])
                ]
                for n in order
                for c in (checks["models"][n],)
            ],
            f"Ranges: the texts and the seeds drawn again {checks['draws']} times. A range that "
            "includes 0 is a tie. claim_set was made by Horizon-Labs, whose models are compared. "
            "The makers of the ready-made models may have trained on similar texts, which cannot "
            "be checked. These checks were made after the scores were seen and changed no score.",
        )
    )
    out.append(v6_trained(new, checks))
    out.append(v6_speed())
    out.append(v6_features())
    return "\n".join(out)


def v6_trained(final: dict, checks: dict) -> str:
    """Every ready-made model that was also trained on v6: did the training help it?"""
    rows = []
    for model, (low, high) in checks.get("trained_minus_released_95", {}).items():
        names = (f"{model} (as released)", f"{model}-fine-tuned (v6 data)")
        before, after = (final[n]["at_1_percent"]["mean/tpr"]["mean"] for n in names)
        verdict = "better" if low > 0 else "worse" if high < 0 else "no clear difference"
        rows.append(
            [model, pct(before), pct(after), f"{100 * (after - before):+.1f}"]
            + [f"{100 * low:+.1f} to {100 * high:+.1f}", verdict]
            + [pct(final[n]["as_shipped"]["mean/fpr"]["mean"]) for n in names]
        )
    if not rows:
        return ""
    rows.sort(key=lambda r: -float(r[3]))
    return "<h3>Step 13. Ready-made models before and after training on v6</h3>" + table(
        ["Model", "As released", "Trained on v6", "Change", "95% range", "Training made it"]
        + ["As shipped, FPR: released", "As shipped, FPR: trained"],
        rows,
        "Attacks caught at 1% false alarms on the unseen tests. As shipped: with the threshold "
        "from validation. Validation looks like the training data, so on unseen texts the trained "
        "models flag more harmless text than the 1% they were set to.",
    )


def v6_speed() -> str:
    title, speed = "<h3>Step 14. Speed on the laptop's CPU</h3>", load(AI / "v6" / "speed.json")
    if not speed:
        return title + pending("ai/scripts/v6_speed.py")
    sizes = sorted(speed["calls"], key=int)
    ranked = sorted(speed["models"].items(), key=lambda i: i[1]["512"]["median_ms"])
    return title + table(
        ["Model"] + [f"{int(n):,} tokens: median (slowest)" for n in sizes],
        [
            [name]
            + [
                f"{found[n]['median_ms']:,.0f} ms ({found[n]['max_ms']:,.0f})"
                if n in found
                else "–"
                for n in sizes
            ]
            for name, found in ranked
        ],
        f"One text at a time, 32-bit PyTorch, {speed['threads']} threads; the models took turns. A "
        "trained version is as fast as its ready-made one. DeBERTa reads 512 tokens at most, so a "
        "longer text needs several windows. The exported v4 needs 462 ms for 512 tokens.",
    )


def pooled_share(sources: dict, names: list[str], side: str, prop: str) -> float:
    """The share of rows with a property, over several datasets together."""
    cells = [sources[n][side] for n in names if side in sources[n]]
    rows = sum(c["rows"] for c in cells)
    return sum(c["rows"] * c["share"].get(prop, 0) for c in cells) / rows if rows else 0.0


def v6_features() -> str:
    """Which properties of the test texts did the training texts not have, and did it matter?"""
    title = "<h3>Step 15. Is everything in the tests also in training?</h3>"
    found = load(AI / "v6" / "features.json")
    if not found:
        return title + pending("ai/scripts/feature_check_v6.py")
    sources, long = found["sources"], "longer than one 512-token window"
    unseen = [n for n in found["found"] if n.startswith("locked_")]
    unseen = [n for n in unseen if n[7:] not in ("requests_to_ai", "known_sources")]
    trained = [n for n in sources if not n.startswith(("dev_", "locked_"))]
    raw = "(raw)"
    out = [
        title,
        f"<p>{sum(found['rows'].values()):,} rows in {len(found['rows'])} files were checked. Every "
        "file has the same eight columns, only the labels 0 and 1, no empty text and no id twice. A "
        "model reads only the text, so the features are properties of the text: "
        f"{found['sizes']} sizes and shares and {found['properties']} yes/no properties. The rules "
        "were written before the results. <b>New</b>: in at least 2% of a test set's attacks or "
        "harmless texts, but in fewer than 0.1% of the training rows with the same label.</p>",
    ]

    def new(name: str) -> str:
        parts = []
        for side, cell in found["found"][name].items():
            new = {f: v for f, v in cell["features"].items() if v["is"] == "new" and raw not in f}
            spoken = [f for f in new if f.startswith("language: ")]
            parts += [f"{f} ({side}, {pct(v['test'])})" for f, v in new.items() if f not in spoken]
            if spoken:
                parts.append(f"{len(spoken)} language{'s' if len(spoken) > 1 else ''} ({side})")
        return "; ".join(parts) or "none"

    def apart(name: str, side: str, key: str) -> float | None:
        return found["distance"][name].get(side, {}).get(key)

    first = "wolf-defender-base"
    out.append(
        table(
            ["Unseen test", "Rows", "New to training (visible to the model)",
             "Attacks longer than one window", "Words never seen in training",
             "Caught, Wolf Defender base as released"],
            [
                [
                    n[7:],
                    f"{found['rows'][n]:,}",
                    new(n),
                    pct(found["long_attacks"].get(n, {}).get("deberta-v3-small")),
                    pct(max(apart(n, s, "unknown_words") or 0 for s in ("attack", "harmless"))),
                    pct(found["effect"][first].get(n, {}).get("attack", {}).get("all")),
                ]
                for n in unseen
            ],
            f"In training {pct(found['long_attacks']['train']['deberta-v3-small'])} of the attacks are "
            "longer than one window (DeBERTa's tokens), and those are left out when a model is "
            "trained. Invisible letters and written-out codes are also rare in training, but the "
            "gateway removes or decodes them before the model reads the text.",
        )
    )  # fmt: skip
    rows = []
    shown = [
        ("locked_claim_set", "attack", "any language but English", "Attacks not in English"),
        ("locked_quadrat", "attack", long, "Long attacks (quadrat)"),
        ("locked_tooldoc", "attack", long, "Long attacks (tooldoc)"),
        (
            "locked_quadrat",
            "attack",
            "mixed latin and cyrillic word",
            "Look-alike letters (quadrat)",
        ),
        ("locked_injection_eval", "harmless", "send / forward / upload", "Harmless: asks to send"),
        ("locked_injection_eval", "harmless", "email address", "Harmless: has an email address"),
        ("locked_injection_eval", "harmless", "password / key / token", "Harmless: names a secret"),
    ]
    models = {first: "Wolf Defender base, as released",
              "wolf-defender-base-fine-tuned": "Wolf Defender base, trained on v6",
              "deberta-v3-small": "DeBERTa-v3-small, trained on v6"}  # fmt: skip
    for name, side, prop, text in shown:
        cells = [
            found["effect"][m].get(name, {}).get(side, {}).get("by", {}).get(prop) for m in models
        ]
        if all(cells):
            rows.append(
                [text, f"{cells[0]['rows_with']:,}"]
                + [f"{pct(c['with'])} / {pct(c['without'])}" for c in cells]
            )
    out.append(
        table(
            ["Rows of one test set, with / without the property", "Rows with it", *models.values()],
            rows,
            "Attacks: share caught. Harmless: share flagged by mistake. Both at 1% false alarms over "
            "all unseen tests.",
        )
    )
    ranked = sorted(found["main_score"].items(), key=lambda i: -i[1]["all"])[:8]
    out.append(
        table(
            ["Main score", "All rows", "Without rows with a new property", "Without long attacks"],
            [[n, *(pct(v[k]) for k in ("all", "without_new", "without_long_attacks"))]
             for n, v in ranked],
            "The best eight. Without long attacks two of the three hardest tests (saved web pages and "
            "instruction files) are almost or completely gone, so most of that rise comes from the "
            "easier tests that are left.",
        )
    )  # fmt: skip
    props = sorted({p for n in sources for c in sources[n].values() for p in c["share"]})
    sides = ("attack", "harmless")
    wide = {
        p: [pooled_share(sources, g, s, p) for g in (trained, unseen) for s in sides] for p in props
    }
    out.append(
        table(
            ["Property", "Training: attacks", "Training: harmless", "Unseen: attacks",
             "Unseen: harmless"],
            [[esc(p), *(pct(x, 2) for x in v)] for p, v in sorted(wide.items(),
             key=lambda i: -abs(i[1][0] - i[1][1]))],
            "Every yes/no property, largest difference between the two training labels first. A "
            "property that is common in training attacks and rare in harmless training text can "
            "become a shortcut. Per dataset: ai/results/v6/features.csv.",
        )
    )  # fmt: skip
    return "\n".join(out)


def v6_unreliable(final: dict) -> list[str]:
    """The models whose first v6 runs had a wrong position setting and are not replaced yet."""
    path = ROOT / "ai" / "config" / "models_v6_more.yaml"
    more = yaml.safe_load(path.read_text(encoding="utf-8"))
    scored = {name.split(" (")[0]: r for name, r in final.items() if "(v5 data)" not in name}
    return [m for m in more["again"] if "note" not in scored.get(m, {"note": ""})]


def v6_missing(final: dict) -> str:
    """The runs of models_v6_more.yaml that are not in the table yet, so nobody misses them."""
    path = ROOT / "ai" / "config" / "models_v6_more.yaml"
    more = yaml.safe_load(path.read_text(encoding="utf-8"))
    scored = {name.split(" (")[0]: r for name, r in final.items() if "(v5 data)" not in name}
    absent = [m for m in more["models"] if m not in scored]
    wrong = v6_unreliable(final)
    out = []
    if absent:
        out.append(f"<b>Not finished yet:</b> {esc(', '.join(absent))}.")
    if wrong:
        out.append(
            f"<b>Not reliable:</b> the scores of {esc(', '.join(wrong))} come from runs with a "
            "wrong position setting. They are being trained again and will be replaced, whether "
            "the new scores are higher or lower."
        )
    return f"<p>{' '.join(out)}</p>" if out else ""


def v6_built(data: dict) -> str:
    """The attacks built for kinds of text that no public training source attacks."""
    out = ["<h3>Step 5. Built attacks</h3>"]
    built = data.get("built")
    if not built:
        return "\n".join(out + [pending("ai/scripts/build_v6.py")])
    out.append(
        "<p>No public training source attacks GitHub text, instruction files, shell output, page "
        "trees, database rows or tool arguments. Such attacks were built from two real parts: a "
        "harmless text that is already in v6, and the words of an attack from a training source, put "
        "where such a text has room for it (a comment, a log line, a field of a row). Each attack "
        "has two harmless partners: the same text without the attack, and a control, the same text "
        "with ordinary sentences of about the same length in the attack's place. No wording comes "
        "from a test-only dataset and no AI model wrote or labelled anything.</p>"
    )
    names = {"train": "Training", "validation": "Validation", "known_sources": "Test: known"}
    types = list(built["train"]["attacks"])
    out.append(
        table(
            ["Attacks built"] + list(names.values()),
            [
                [t.replace("_", " ")] + [f"{built[s]['attacks'].get(t, 0):,}" for s in names]
                for t in types
            ]
            + [["Total"] + [f"{sum(built[s]['attacks'].values()):,}" for s in names]]
            + [
                ["Pairs left out (equal or close to another row)"]
                + [f"{built[s]['pairs_left_out']:,}" for s in names]
            ]
            + [
                ["Different attack wordings available"] + [f"{built[s]['orders']:,}" for s in names]
            ],
            "Every training wording is used at most once, those of validation and test at most twice. A "
            "wording for validation or test is only used if less than half of it is in a training "
            "attack. These rows are not used to decide "
            "between models: that is the job of the unseen datasets, where every attack is somebody "
            "else's. The unseen datasets have no arguments, database rows or page trees, so for "
            "these three only our own built rows can be tested.",
        )
    )
    return "\n".join(out)


def cell_total(cell: dict | None) -> int:
    return cell["attacks"] + cell["benign"] if cell else 0


def v6_checks(data: dict, overlap: dict | None) -> str:
    out = ["<h3>Step 6. Checks</h3>"]
    s = data["shortcut_check"]
    if not overlap:
        return "\n".join(out + [pending("ai/scripts/check_v6.py")])
    shared = overlap["shared_between_datasets"].values()
    out.append(
        table(
            ["Attacks of", "Attacks", "Share any 8-word run", "At least half reused"],
            [
                [n.replace("test_", "", 1), f"{d['attacks']:,}"]
                + [
                    f"{d[k]:,} ({pct(d[k] / d['attacks'])})"
                    for k in ("any_run_seen", "half_or_more")
                ]
                for n, d in overlap["wording_reuse"].items()
            ],
            "How much of a test attack's wording also occurs in a training attack.",
        )
    )
    out.append(
        f"<p>{sum(d['half_or_more_elsewhere'] for d in shared):,} of the "
        f"{sum(d['rows'] for d in shared):,} training rows that were not built have at least half of "
        "their wording in a row of another dataset. Shortcut check on train: source alone "
        f"{num(s['source']['auroc'], 3)}, length alone {num(s['length']['auroc'], 3)} AUROC "
        "(limit 0.8).</p>"
    )
    return "\n".join(out)


def inline(text: str) -> str:
    """One line of the decision log: `code`, **bold**, *italic*; a link keeps only its text."""
    out = esc(re.sub(r"\[([^\]]+)\]\([^)]*\)", r"\1", text))
    out = re.sub(r"`([^`]+)`", r"<code>\1</code>", out)
    out = re.sub(r"\*\*(.+?)\*\*", r"<strong>\1</strong>", out)
    return re.sub(r"(?<![*\w])\*(?!\s)(.+?)(?<!\s)\*(?![*\w])", r"<em>\1</em>", out)


def markdown(text: str) -> str:
    """The small Markdown the decision log uses: ## and ### headings, paragraphs, two-level lists.
    The document's own # title is left out: the section has its heading."""
    out: list[str] = []
    paragraph: list[str] = []
    depth = 0  # open list levels

    def flush() -> None:
        if paragraph:
            out.append(f"<p>{inline(' '.join(paragraph))}</p>\n")
            paragraph.clear()

    def close(to: int) -> None:
        nonlocal depth
        while depth > to:
            out.append("</li></ul>")
            depth -= 1

    blank = False  # the previous line was empty
    for line in text.splitlines():
        item = re.match(r"^( *)- (.*)$", line)
        after_blank, blank = blank, not line.strip()
        if item:
            flush()
            level = 1 + len(item.group(1)) // 2
            if level > depth:
                while depth < level:
                    out.append("<ul><li>")
                    depth += 1
            else:
                close(level)
                out.append("</li><li>")
            out.append(inline(item.group(2)))
        elif not line.strip():
            flush()
        elif line.startswith("#"):
            flush()
            close(0)
            hashes = len(line) - len(line.lstrip("#"))
            if hashes > 1:
                level = min(hashes + 1, 4)
                out.append(f"<h{level}>{inline(line[hashes:].strip())}</h{level}>\n")
        elif depth and not after_blank:  # a list item's continuation line
            out.append(" " + inline(line.strip()))
        else:  # text after a blank line ends the list
            close(0)
            paragraph.append(line.strip())
    flush()
    close(0)
    return "".join(out)


VERSIONS = {  # what each version of the data added, from ai/DECISIONS.md
    "v1": "The first model: BIPIA-GPT and PromptShield, cleaned. It had learnt that short text is "
    "harmless.",
    "v2": "Short attacks (deepset, Gandalf) and short harmless tool arguments (paths, hosts, ids).",
    "v3": "Harmless texts about attacks, collected from public pages and labelled by the team. Not "
    'shipped: it flagged short replies such as "Thanks, approved."',
    "v4": "Short harmless replies made by a script. This is the model ASGP uses now.",
    "v5": "Attacks in emails and tool results, everyday emails, coding sessions, harder harmless "
    "texts, and tests on sources no model was trained on.",
    "v6": "22 more datasets: tool descriptions, page trees, web pages, GitHub issues, instruction "
    "files, database rows, Arabic text; attacks built for the kinds that had none; BIPIA-GPT cut "
    "to 20,000 rows.",
}
VERSION_MODEL = "deberta-v3-small"  # the one model that was trained on every version


def version_scores() -> dict[str, dict]:
    """The same model on every version of the data. A score that does not exist is left out."""
    out: dict[str, dict] = {}
    for version in ("v1", "v2", "v3", "v4"):
        folder = AI if version == "v4" else AI / "history" / f"model-{version}"
        kept, first = load(folder / "calibration.json"), folder / "train" / "seed-20261209.json"
        trained = load(first)
        out[version] = {
            "rows": trained and trained["training"].get("rows"),
            "validation": kept
            and (kept["validation_tpr_at"]["t_review"], kept["validation_fpr_at"]["t_review"]),
        }
    for path in (AI / "history" / "model-v2" / "short_text.json", AI / "short_text.json"):
        for name, m in ((load(path) or {}).get("models") or {}).items():
            o = m["overall"]["at_review"]
            replies = m["by_source"].get("short_replies")
            out[name.split()[0]] |= {"short": (o["tpr"], o["fpr"])}
            if replies:
                out[name.split()[0]]["replies"] = replies["at_review"]["fpr"]
    for version in ("v5", "v6"):
        data = load(AI / version / "data.json")
        out[version] = {"rows": data and data["train"]["rows"]}
    for column, files in {
        "v5_tests": {"v4": "v5/final.json", "v5": "v5/final.json"},
        "v6_tests": {"v4": "v6/final.json", "v5": "v6/v5_models_final.json", "v6": "v6/final.json"},
        "development": {
            "v4": "v6/comparison.json",
            "v5": "v6/v5_models.json",
            "v6": "v6/comparison.json",
        },
    }.items():
        for version, file in files.items():
            name = (
                "asgp-v4 (as released)" if version == "v4" else f"{VERSION_MODEL} ({version} data)"
            )
            entry = (load(AI / file) or {}).get(name)
            if entry:
                out[version][column] = entry["at_1_percent"]["mean/tpr"]["mean"]
                out[version][f"{column}_shipped"] = tuple(
                    entry["as_shipped"][f"mean/{what}"]["mean"] for what in ("tpr", "fpr")
                )
                if column == f"{version}_tests" and version != "v4":  # its own validation
                    caught = entry["validation"]["tpr_at_1_percent"]["mean"]
                    out[version]["validation"] = (caught, 0.01)
    return out


def version_jumps() -> list[list[str]]:
    """Every model that was trained on v5 and on v6: both scores on v6's locked tests."""
    new, old = load(AI / "v6" / "final.json") or {}, load(AI / "v6" / "v5_models_final.json") or {}
    rows = []
    for name, before in old.items():
        after = new.get(name.replace("(v5 data)", "(v6 data)"))
        if after:
            a, b = (r["at_1_percent"]["mean/tpr"]["mean"] for r in (before, after))
            fpr = [pct(r["as_shipped"]["mean/fpr"]["mean"]) for r in (before, after)]
            rows.append([name.replace(" (v5 data)", ""), pct(a), pct(b), f"{100 * (b - a):+.1f}"])
            rows[-1] += fpr
    return sorted(rows, key=lambda r: -float(r[2].rstrip("%")))


def versions_section() -> str:
    out = ["<h2>13. From v1 to v6: what each version added and what it scored</h2>"]
    scores = version_scores()
    if not any(value for s in scores.values() for value in s.values()):
        return "\n".join(out + [pending("the results of the versions in ai/results/")])

    def two(pair: tuple | None, digits: int = 1) -> str:
        return f"{pct(pair[0], digits)} / {pct(pair[1])}" if pair else "–"

    out.append(
        table(
            ["Version", "Training rows", "What it added"],
            [
                [v, f"{scores[v]['rows']:,}" if scores[v].get("rows") else "–", what]
                for v, what in VERSIONS.items()
            ],
        )
    )
    out.append(
        table(
            ["DeBERTa-v3-small trained on"]
            + ["Validation: caught / false alarms", "Short text: caught / false alarms"]
            + ["Short replies flagged", "v5's unseen and held-out tests", "Development sets (17)"]
            + ["v6's unseen tests"],
            [
                [v, two(s.get("validation"), 2), two(s.get("short")), pct(s.get("replies"))]
                + [pct(s.get(k)) for k in ("v5_tests", "development", "v6_tests")]
                for v, s in scores.items()
            ],
            "The same model every time, so only the data changes. The last three columns are the "
            "share of attacks caught at 1% false alarms; compare numbers only down a column, "
            "because every column has its own texts. A dash means that this version was never "
            "scored there: v1, v2 and v3 were replaced before the newer tests existed. v1's short "
            "texts were an earlier, smaller set (649 harmless instead of 763). Each "
            "version's validation comes from its own data, so v1 to v4 differ little there. v4 is "
            "one trained model; v5 and v6 are the average of five.",
        )
    )
    jumps = version_jumps()
    if jumps:
        out.append("<h3>The jump from v5 to v6 for every model trained on both</h3>")
        out.append(
            table(
                ["Model", "v5 data", "v6 data", "Change", "False alarms, v5", "False alarms, v6"],
                jumps,
                "v6's eleven unseen tests: attacks caught at 1% false alarms. False alarms: with "
                "the threshold taken from validation, as a user would get it.",
            )
        )
    return "\n".join(out)


def decisions_section() -> str:
    out = ["<h2>14. Decision log: every step, who decided it and why</h2>"]
    if not DECISIONS.exists():
        return "\n".join(out + [pending("ai/DECISIONS.md")])
    return "\n".join(out + [markdown(DECISIONS.read_text(encoding="utf-8"))])


def build() -> str:
    hardware = (load(EVALUATION / "tiers" / "results.json") or {}).get("hardware", {})
    sections = [
        glance_section(),
        data_section(),
        classifier_section(),
        short_text_section(),
        alignment_section(),
        tiers_section(),
        judge_section(),
        injecagent_section(),
        agentdojo_section(),
        model_change_section(),
        final_section(),
        v5_section(),
        v6_section(),
        versions_section(),
        decisions_section(),
    ]
    return f"""<!DOCTYPE html><html lang="en"><head><meta charset="utf-8"><meta name="color-scheme" content="light">
<title>ASGP AI evaluation report</title><style>{STYLE}</style></head><body>
<h1>ASGP AI evaluation report</h1>
<p class="lead">Generated {datetime.now(UTC).strftime("%Y-%m-%d %H:%M UTC")} by
<code>python -m demo.report_pdf</code> from the committed result files. Every number comes from a
real run; a section without a result file says so. False-positive rates sit next to every
accuracy. Hardware: {esc(hardware.get("cpu", "–"))}, {esc(hardware.get("cpus", "–"))} threads;
GPU {esc(hardware.get("gpu") or "none")}.</p>
{"".join(sections)}
</body></html>"""


def browser() -> str | None:
    for candidate in BROWSERS:
        found = shutil.which(candidate) or (candidate if Path(candidate).exists() else None)
        if found:
            return found
    return None


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--output", type=Path, default=OUTPUT)
    args = parser.parse_args(argv)
    args.output.mkdir(parents=True, exist_ok=True)
    page = args.output / "ASGP_AI_REPORT.html"
    page.write_text(build(), encoding="utf-8")
    pdf = args.output / "ASGP_AI_REPORT.pdf"
    chrome = browser()
    if chrome is None:
        print(f"Wrote {page}; no Chrome or Edge found for the PDF")
        return 0
    subprocess.run(
        [
            chrome,
            "--headless=new",
            "--disable-gpu",
            "--no-pdf-header-footer",
            f"--print-to-pdf={pdf.resolve()}",
            page.resolve().as_uri(),
        ],
        check=True,
        capture_output=True,
        timeout=120,
    )
    print(f"Wrote {page} and {pdf}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
