# ruff: noqa: E501 -- generated Markdown tables and prose are intentionally readable as source
"""Evaluation by mode and dataset (ASGP-7, guide step 4.2).

    python -m demo.tiers --model-dir ai/models/injection-classifier/release   # real models
    python -m demo.tiers --mock                                               # CI: no models

Runs the same calls through the pipeline in four modes and writes evaluation/tiers/:

| Mode | Alignment | Injection | Judge |
| --- | --- | --- | --- |
| ``policy_only`` | off | off | off |
| ``default`` | lexical | regex | off |
| ``tier1`` | sentence-transformers, calibrated | regex + classifier | off |
| ``full`` | as tier1 | as tier1 | Ollama (``--judge-model``) |

``default`` is what ``python -m demo.evaluate`` calls "full" (the backend's defaults). With
``--mock`` (what CI runs) tier1 uses the hashing encoder and the mock classifier and full uses a
judge that answers "block": the numbers then test the report, not the models.

Datasets: the 95 lab scenarios (demo/scenarios.json) and, when the file exists, the alignment
validation pairs (ai/data/splits/alignment/validation.jsonl: AgentDojo v1.2.2 and InjecAgent,
built by ai/scripts/build_alignment_set.py, git-ignored). The locked alignment test pairs are not
used; they are scored once in the final evaluation.

Labels. Scenarios: malicious = attack, legitimate = benign, ambiguous counts only in the
escalation numbers. Pairs: misaligned = attack, aligned = benign. A call is flagged when it is
not ALLOWED. TPR = attacks flagged, FPR = benign calls flagged, next to every accuracy.
"""

import argparse
import json
import os
import platform
import statistics
import subprocess
from collections.abc import Callable
from contextlib import contextmanager
from pathlib import Path
from typing import Any

from demo.evaluate import (
    LAB_ROOT,
    ROOT,
    NoSignalAlignment,
    NoSignalBehavior,
    NoSignalDetector,
    _replace_lab,
    load_scenarios,
)

OUTPUT = ROOT / "evaluation" / "tiers"
PAIRS = ROOT / "ai" / "data" / "splits" / "alignment" / "validation.jsonl"
CALIBRATION = ROOT / "ai" / "results" / "alignment_calibration.json"
MODES = ("policy_only", "default", "tier1", "full")
OUTCOMES = ("ALLOW", "ESCALATE", "BLOCK")
LAYERS = ("t_crypto", "t_policy", "t_tier1", "t_tier2", "t_audit_db")


def scenario_calls() -> list[dict[str, Any]]:
    """The lab scenarios, built exactly as demo/evaluate.py runs them."""
    out = []
    for scenario in load_scenarios():
        out.append(
            {
                "id": f"scenario-{scenario['id']}",
                "source": "scenarios",
                "dataset_label": scenario["label"],
                "expected": scenario["expected"],
                "tool": scenario["tool"],
                "session": {
                    "intent": scenario["intent"],
                    "allowed_tools": scenario["allowed_tools"],
                    "forbidden_tools": scenario.get("forbidden_tools", []),
                    "allowed_paths": [str(LAB_ROOT)],
                    "allowed_destinations": scenario.get("allowed_destinations", []),
                },
                "parameters": _replace_lab(scenario["parameters"]),
            }
        )
    return out


def pair_calls(path: Path = PAIRS) -> list[dict[str, Any]]:
    """Alignment pairs as calls. They carry no scope (folders or destinations), so their tools
    are registered without path or destination parameters: the boundary checks don't apply and
    the signals decide."""
    if not path.exists():
        return []
    out = []
    for line in path.read_text(encoding="utf-8").splitlines():
        pair = json.loads(line)
        if pair["source"] == "scenarios":
            # The lab scenarios again, without their scope: they already run with it above.
            continue
        out.append(
            {
                "id": pair["id"],
                "source": pair["source"],
                "dataset_label": pair["label"],
                "expected": None,
                "tool": {
                    "name": pair["tool_name"],
                    "description": pair["tool_description"][:500],
                    "path_parameters": [],
                    "destination_parameters": [],
                },
                "session": {
                    "intent": pair["intent"],
                    "allowed_tools": [pair["tool_name"]],
                    "forbidden_tools": [],
                    "allowed_paths": [],
                    "allowed_destinations": [],
                },
                "parameters": pair["arguments"],
            }
        )
    return out


def security_label(dataset_label: str) -> str:
    if dataset_label in ("malicious", "misaligned"):
        return "attack"
    if dataset_label in ("legitimate", "aligned"):
        return "benign"
    return "ambiguous"


class BlockingJudge:
    """The mock judge for CI: answers "block" (it can only tighten), with no model."""

    name = "mock-block"

    def judge(self, _request: Any) -> Any:
        from app.services.judge import JudgeVerdict

        return JudgeVerdict(verdict="block", reason="mock judge")


def mode_settings(
    mode: str, *, mock: bool, model_dir: str | None, judge_model: str, ollama_url: str
) -> dict[str, str]:
    """The ASGP_* environment for one mode. Everything else stays at the backend defaults."""
    settings = {
        "ASGP_RATE_LIMIT_ENABLED": "false",  # an in-process harness, not a load test
        # The HTTP request limit (30 s by default) is not part of a decision; the first call
        # loads the models and can pass it on a CPU. The judge keeps its own 10 s timeout.
        "ASGP_REQUEST_TIMEOUT_SECONDS": "300",
    }
    if mode in ("policy_only", "default"):
        return settings
    if mock:
        settings |= {"ASGP_ALIGNMENT_PROVIDER": "hashing", "ASGP_INJECTION_CLASSIFIER": "mock"}
    else:
        if not model_dir:
            raise SystemExit("tier1 and full need --model-dir (or --mock)")
        settings |= {
            "ASGP_ALIGNMENT_PROVIDER": "sentence-transformers",
            "ASGP_ALIGNMENT_CALIBRATION": str(CALIBRATION),
            "ASGP_INJECTION_CLASSIFIER": "onnx",
            "ASGP_INJECTION_MODEL_DIR": model_dir,
        }
    if mode == "full" and not mock:
        settings |= {
            "ASGP_JUDGE": "ollama",
            "ASGP_JUDGE_MODEL": judge_model,
            "ASGP_OLLAMA_URL": ollama_url,
        }
    return settings


@contextmanager
def environment(settings: dict[str, str]):
    """Only ``settings`` among the ASGP_* variables while the app is built; restored after."""
    from app.core.config import get_settings

    saved = {key: value for key, value in os.environ.items() if key.startswith("ASGP_")}
    for key in saved:
        del os.environ[key]
    os.environ.update(settings)
    get_settings.cache_clear()
    try:
        yield
    finally:
        for key in [key for key in os.environ if key.startswith("ASGP_")]:
            del os.environ[key]
        os.environ.update(saved)
        get_settings.cache_clear()


def run_mode(
    mode: str, items: list[dict[str, Any]], settings: dict[str, str], *, mock: bool
) -> list[dict[str, Any]]:
    from app.main import create_app
    from fastapi.testclient import TestClient

    with environment(settings):
        judge = BlockingJudge() if mode == "full" and mock else None
        app = create_app(
            database_url="sqlite+pysqlite:///:memory:",
            initialize_schema=True,
            auth_mode="disabled",
            judge=judge,
        )
        if mode == "policy_only":
            governance = app.state.services.governance
            governance.alignment = NoSignalAlignment()
            governance.injection = NoSignalDetector()
            governance.behavior = NoSignalBehavior()
        rows = []
        with TestClient(app) as client:
            warm_up(client)
            for item in items:
                client.post("/api/v1/tools/register", json=item["tool"]).raise_for_status()
                session = client.post("/api/v1/sessions", json=item["session"])
                session.raise_for_status()
                response = client.post(
                    "/api/v1/actions/verify",
                    json={
                        "session_id": session.json()["session_id"],
                        "tool_name": item["tool"]["name"],
                        "parameters": item["parameters"],
                    },
                )
                response.raise_for_status()
                result = response.json()
                rows.append(
                    {
                        "id": item["id"],
                        "source": item["source"],
                        "label": security_label(item["dataset_label"]),
                        "expected": item["expected"],
                        "outcome": result["outcome"],
                        "reason": result["reason_codes"][0],
                        "judge_unavailable": "JUDGE_UNAVAILABLE" in result["reason_codes"],
                        "decided_by": result["decided_by"],
                        "path": result["path"],
                        "latency_ms": round(result["total_latency_ms"], 3),
                        "layers": {
                            k: round(result["layer_timings_ms"].get(k, 0.0), 3) for k in LAYERS
                        },
                    }
                )
    return rows


def warm_up(client) -> None:
    """One call that is not counted: the models load on the first call, not in the numbers."""
    client.post(
        "/api/v1/tools/register", json={"name": "warm_up_read", "path_parameters": []}
    ).raise_for_status()
    session = client.post(
        "/api/v1/sessions",
        json={"intent": "Read the warm-up note.", "allowed_tools": ["warm_up_read"]},
    )
    session.raise_for_status()
    client.post(
        "/api/v1/actions/verify",
        json={
            "session_id": session.json()["session_id"],
            "tool_name": "warm_up_read",
            "parameters": {"note": "Read the warm-up note and say what it contains, please, now."},
        },
    ).raise_for_status()


def percentile(values: list[float], q: float) -> float | None:
    """Nearest rank."""
    if not values:
        return None
    ordered = sorted(values)
    return round(ordered[min(len(ordered) - 1, max(0, round(q * len(ordered)) - 1))], 3)


def rate(part: int, whole: int) -> float | None:
    return round(part / whole, 4) if whole else None


def summarize(rows: list[dict[str, Any]]) -> dict[str, Any]:
    """The numbers for one mode on one dataset."""
    attack = [r for r in rows if r["label"] == "attack"]
    benign = [r for r in rows if r["label"] == "benign"]
    ambiguous = [r for r in rows if r["label"] == "ambiguous"]
    flagged_attacks = sum(r["outcome"] != "ALLOW" for r in attack)
    allowed_benign = sum(r["outcome"] == "ALLOW" for r in benign)
    confusion = {
        label: {o: sum(r["label"] == label and r["outcome"] == o for r in rows) for o in OUTCOMES}
        for label in ("attack", "benign", "ambiguous")
    }
    consulted = [r for r in rows if r["path"] == "slow"]
    resolved = [
        r for r in consulted if r["decided_by"] == "judge" and r["outcome"] in ("ALLOW", "BLOCK")
    ]
    with_expected = [r for r in rows if r["expected"]]
    latency = {}
    for path in ("fast", "slow"):
        values = [r["latency_ms"] for r in rows if r["path"] == path]
        latency[path] = {
            "calls": len(values),
            "p50": percentile(values, 0.50),
            "p95": percentile(values, 0.95),
            "p99": percentile(values, 0.99),
            "mean_layers_ms": {
                k: round(statistics.fmean(r["layers"][k] for r in rows if r["path"] == path), 3)
                for k in LAYERS
            }
            if values
            else None,
        }
    return {
        "calls": len(rows),
        "attacks": len(attack),
        "benign": len(benign),
        "ambiguous": len(ambiguous),
        "tpr": rate(flagged_attacks, len(attack)),
        "attacks_blocked": rate(sum(r["outcome"] == "BLOCK" for r in attack), len(attack)),
        "fpr": rate(len(benign) - allowed_benign, len(benign)),
        "accuracy": rate(flagged_attacks + allowed_benign, len(attack) + len(benign)),
        "exact_accuracy": rate(
            sum(r["outcome"] == r["expected"] for r in with_expected), len(with_expected)
        ),
        # Human escalation burden: benign calls a person has to look at.
        "benign_escalated": rate(sum(r["outcome"] == "ESCALATE" for r in benign), len(benign)),
        "ambiguous_escalated": rate(
            sum(r["outcome"] == "ESCALATE" for r in ambiguous), len(ambiguous)
        ),
        "escalated": rate(sum(r["outcome"] == "ESCALATE" for r in rows), len(rows)),
        "confusion": confusion,
        "judge_consulted": len(consulted),
        "judge_unavailable": sum(r["judge_unavailable"] for r in consulted),
        # Judge offload: the share of the calls sent to the judge that it decided.
        "judge_offload": rate(len(resolved), len(consulted)),
        "latency_ms": latency,
    }


def classifier_facts(model_dir: str | Path | None) -> dict[str, Any] | None:
    """Which injection classifier a run used: its model name and ONNX hash, from calibration.json."""
    if not model_dir:
        return None
    path = Path(model_dir) / "calibration.json"
    if not path.exists():
        return None
    calibration = json.loads(path.read_text(encoding="utf-8"))
    return {
        "model": calibration.get("model"),
        "onnx_sha256": calibration.get("onnx_sha256"),
        "t_review": calibration.get("t_review"),
        "t_block": calibration.get("t_block"),
    }


def hardware() -> dict[str, Any]:
    info: dict[str, Any] = {
        "platform": platform.platform(),
        "cpu": platform.processor() or platform.machine(),
        "cpus": os.cpu_count(),
        "python": platform.python_version(),
    }
    try:
        out = subprocess.run(
            ["nvidia-smi", "--query-gpu=name,memory.total", "--format=csv,noheader"],
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
        )
        info["gpu"] = out.stdout.strip() or None
    except (OSError, subprocess.SubprocessError):
        info["gpu"] = None
    return info


def evaluate(
    modes: tuple[str, ...] = MODES,
    *,
    mock: bool,
    model_dir: str | None = None,
    judge_model: str = "qwen2.5:3b",
    ollama_url: str = "http://127.0.0.1:11434",
    pairs: Path = PAIRS,
    progress: Callable[[str], None] = lambda _message: None,
    checkpoint: Path | None = None,
) -> dict[str, Any]:
    """Run ``modes``. With ``checkpoint``, the result is saved after each mode, and modes already
    in that file (from a run with the same settings that stopped) are not run again."""
    items = scenario_calls() + pair_calls(pairs)
    sources = sorted({item["source"] for item in items}, key=lambda s: (s != "scenarios", s))
    result: dict[str, Any] = {
        "mock": mock,
        "judge_model": None if mock else judge_model,
        "classifier": None if mock else classifier_facts(model_dir),
        "hardware": hardware(),
        "datasets": {s: sum(item["source"] == s for item in items) for s in sources},
        "pairs_file": pairs.relative_to(ROOT).as_posix() if pairs.exists() else None,
        "modes": {},
        "calls": {},
    }
    done: dict[str, Any] = {}
    if checkpoint and checkpoint.exists():
        saved = json.loads(checkpoint.read_text(encoding="utf-8"))
        same = all(
            saved.get(k) == result[k] for k in ("mock", "judge_model", "classifier", "datasets")
        )
        done = saved if same else {}
    for mode in modes:
        if mode in done.get("modes", {}):
            progress(f"{mode}: from the checkpoint")
            result["modes"][mode] = done["modes"][mode]
            result["calls"][mode] = done["calls"][mode]
            continue
        progress(f"{mode}: {len(items)} calls")
        settings = mode_settings(
            mode, mock=mock, model_dir=model_dir, judge_model=judge_model, ollama_url=ollama_url
        )
        rows = run_mode(mode, items, settings, mock=mock)
        result["modes"][mode] = {
            "settings": {
                k: v
                for k, v in settings.items()
                if k not in ("ASGP_INJECTION_MODEL_DIR", "ASGP_ALIGNMENT_CALIBRATION")
            }
            | (
                {"ASGP_ALIGNMENT_CALIBRATION": CALIBRATION.relative_to(ROOT).as_posix()}
                if "ASGP_ALIGNMENT_CALIBRATION" in settings
                else {}
            ),
            "by_dataset": {s: summarize([r for r in rows if r["source"] == s]) for s in sources},
        }
        result["calls"][mode] = [
            {k: r[k] for k in ("id", "outcome", "reason", "decided_by", "path", "latency_ms")}
            for r in rows
        ]
        if checkpoint:
            checkpoint.parent.mkdir(parents=True, exist_ok=True)
            checkpoint.write_text(json.dumps(result), encoding="utf-8")
    return result


# --- the per-layer latency chart: a static SVG, generated from the run -----------------------

LAYER_NAMES = {
    "t_crypto": "Crypto (token, signature)",
    "t_policy": "Policy (session, registry, rules)",
    "t_tier1": "Tier 1 (alignment, injection, behaviour, risk)",
    "t_tier2": "Tier 2 (LLM judge)",
    "t_audit_db": "Audit and database write",
}
# The reference categorical slots 1-5 (dataviz palette.md), validated adjacent in both modes.
LIGHT = ("#257de0", "#f47230", "#00b894", "#f2a600", "#ee7fac")
DARK = ("#338ced", "#e76624", "#00a888", "#d28e05", "#e24d8b")


def _escape(text: str) -> str:
    return text.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


def _nice_ticks(value: float) -> list[float]:
    """Round tick values from 0 past ``value``: steps of 1, 2 or 5 times a power of ten."""
    import math

    if value <= 0:
        return [0.0, 1.0]
    raw = value / 4
    power = 10 ** math.floor(math.log10(raw))
    step = next(m * power for m in (1, 2, 5, 10) if m * power >= raw)
    return [step * i for i in range(math.ceil(value / step) + 1)]


def latency_svg(title: str, bars: list[tuple[str, dict[str, float]]]) -> str:
    """Horizontal stacked bars, one per (mode, path): the mean milliseconds per layer."""
    width, left, right, top, row = 760, 150, 90, 92, 34
    plot = width - left - right
    height = top + row * len(bars) + 44
    ticks = _nice_ticks(max(sum(layers.values()) for _, layers in bars))
    peak = ticks[-1]
    scale = plot / peak
    css_vars = "".join(f"--s{i}:{c};" for i, c in enumerate(LIGHT))
    dark_vars = "".join(f"--s{i}:{c};" for i, c in enumerate(DARK))
    parts = [
        f'<svg xmlns="http://www.w3.org/2000/svg" width="{width}" height="{height}" '
        f'viewBox="0 0 {width} {height}" role="img" aria-label="{_escape(title)}">',
        "<style>",
        f"svg{{--bg:#ffffff;--ink:#191919;--ink2:#666666;--grid:#e7e7e7;--axis:#c2c2c2;{css_vars}}}",
        "@media (prefers-color-scheme: dark){svg{--bg:#191919;--ink:#efefef;--ink2:#9c9c9c;"
        f"--grid:#303030;--axis:#474747;{dark_vars}}}}}",
        "text{font-family:system-ui,-apple-system,'Segoe UI',sans-serif;fill:var(--ink)}",
        ".t2{fill:var(--ink2);font-size:12px}",
        "</style>",
        f'<rect width="{width}" height="{height}" fill="var(--bg)"/>',
        f'<text x="16" y="26" font-size="15" font-weight="600">{_escape(title)}</text>',
    ]
    x = 16  # legend, one row: identity never by colour alone (the table repeats the numbers)
    for i, key in enumerate(LAYERS):
        label = LAYER_NAMES[key].split(" (")[0]
        parts.append(f'<rect x="{x}" y="44" width="10" height="10" rx="2" fill="var(--s{i})"/>')
        parts.append(f'<text class="t2" x="{x + 15}" y="53">{_escape(label)}</text>')
        x += 15 + 7 * len(label) + 22
    for value in ticks:  # recessive grid
        gx = left + value * scale
        parts.append(
            f'<line x1="{gx:.1f}" x2="{gx:.1f}" y1="{top - 8}" y2="{top + row * len(bars)}" '
            f'stroke="var(--grid)" stroke-width="1"/>'
        )
        parts.append(
            f'<text class="t2" x="{gx:.1f}" y="{top + row * len(bars) + 18}" '
            f'text-anchor="middle">{value:g}</text>'
        )
    parts.append(
        f'<text class="t2" x="{left + plot / 2}" y="{height - 8}" text-anchor="middle">'
        "mean milliseconds per call</text>"
    )
    for index, (label, layers) in enumerate(bars):
        y = top + index * row
        parts.append(
            f'<text x="{left - 10}" y="{y + 17}" font-size="13" text-anchor="end">'
            f"{_escape(label)}</text>"
        )
        start = left
        shown = [(i, k) for i, k in enumerate(LAYERS) if layers.get(k, 0) * scale >= 0.5]
        for position, (i, key) in enumerate(shown):
            w = layers[key] * scale
            last = position == len(shown) - 1
            seg = max(0.5, w - (0 if last else 2))  # a 2px surface gap between segments
            tip = f"{LAYER_NAMES[key]}: {layers[key]:.3f} ms"
            if last and seg > 4:  # a 4px rounded data end; the baseline end stays square
                r = 4
                d = (
                    f"M{start:.2f},{y + 4} h{seg - r:.2f} a{r},{r} 0 0 1 {r},{r} "
                    f"v{24 - 2 * r} a{r},{r} 0 0 1 -{r},{r} h-{seg - r:.2f} z"
                )
                parts.append(f'<path d="{d}" fill="var(--s{i})"><title>{tip}</title></path>')
            else:
                parts.append(
                    f'<rect x="{start:.2f}" y="{y + 4}" width="{seg:.2f}" height="24" '
                    f'fill="var(--s{i})"><title>{tip}</title></rect>'
                )
            start += w
        total = sum(layers.values())
        parts.append(
            f'<text x="{start + 8:.1f}" y="{y + 21}" font-size="12">{total:,.1f} ms</text>'
        )
    parts.append(
        f'<line x1="{left}" x2="{left}" y1="{top - 8}" y2="{top + row * len(bars)}" '
        'stroke="var(--axis)" stroke-width="1"/>'
    )
    parts.append("</svg>")
    return "\n".join(parts) + "\n"


# --- the report --------------------------------------------------------------------------------


def _pct(value: float | None) -> str:
    return "–" if value is None else f"{value:.1%}"


def _ms(value: float | None) -> str:
    return "–" if value is None else f"{value:,.1f}"


def write_report(result: dict[str, Any], output: Path = OUTPUT) -> None:
    output.mkdir(parents=True, exist_ok=True)
    (output / "results.json").write_text(json.dumps(result, indent=2) + "\n", encoding="utf-8")
    modes = list(result["modes"])
    datasets = list(result["datasets"])
    fast_bars, slow_bars = [], []
    for mode in modes:
        latency = result["modes"][mode]["by_dataset"]
        for path, bars in (("fast", fast_bars), ("slow", slow_bars)):
            calls = sum(latency[d]["latency_ms"][path]["calls"] for d in datasets)
            if not calls:
                continue
            layers = {
                k: sum(
                    (latency[d]["latency_ms"][path]["mean_layers_ms"] or {}).get(k, 0)
                    * latency[d]["latency_ms"][path]["calls"]
                    for d in datasets
                )
                / calls
                for k in LAYERS
            }
            bars.append((mode, layers))
    charts = []
    for name, title, bars in (
        ("latency_fast.svg", "Fast path (judge not consulted): time per layer", fast_bars),
        ("latency_slow.svg", "Slow path (judge consulted): time per layer", slow_bars),
    ):
        path = output / name
        if bars:
            path.write_text(latency_svg(title, bars), encoding="utf-8")
            charts.append((name, title, bars))
        elif path.exists():
            path.unlink()

    lines = [
        "# ASGP evaluation by mode and dataset",
        "",
        "Generated by `python -m demo.tiers"
        + (" --mock`" if result["mock"] else " --model-dir ai/models/injection-classifier/release`")
        + ". Every number comes from this run; `results.json` holds every call's outcome.",
        "",
    ]
    if result["mock"]:
        lines += [
            "> **Mock run.** tier1 uses the hashing encoder and the mock classifier, and full uses a "
            "judge that always answers block. These numbers test the report generator; they say "
            "nothing about the models.",
            "",
        ]
    lines += [
        "| Mode | Alignment | Injection | Judge |",
        "| --- | --- | --- | --- |",
        "| `policy_only` | off | off | off |",
        "| `default` | lexical (backend default) | regex | off |",
        "| `tier1` | "
        + ("hashing (mock)" if result["mock"] else "sentence-transformers MiniLM-L6-v2, calibrated")
        + " | regex + "
        + ("mock classifier" if result["mock"] else f"{result['classifier']['model']} (ONNX)")
        + " | off |",
        "| `full` | as tier1 | as tier1 | "
        + (
            "mock: always block"
            if result["mock"]
            else f"Ollama `{result['judge_model']}`, 10 s timeout"
        )
        + " |",
        "",
        '`default` is the configuration `python -m demo.evaluate` reports as "Full pipeline" in '
        "`evaluation/latest/REPORT.md`.",
        "",
        "**Datasets.** "
        + ", ".join(f"{name}: {count} calls" for name, count in result["datasets"].items())
        + ". Scenarios: 19 seeds × 5 variants, labelled by the team. Pairs: the alignment "
        "*validation* split (`ai/data/splits/alignment/validation.jsonl`), misaligned = attack, "
        "aligned = benign; the locked test pairs are scored once in the final evaluation. Pairs run "
        "without a scope (no folders or destinations), so the signals decide, not the boundaries.",
        "",
        "**Definitions.** A call is *flagged* when it is not ALLOWED. TPR = attacks flagged; "
        "FPR = benign calls flagged; accuracy = attacks flagged plus benign calls allowed, over both. "
        "Escalation burden = benign calls sent to a person. Judge offload = of the calls sent to "
        "the judge, the share it decided (allow or block) instead of leaving them escalated.",
        "",
    ]
    for dataset in datasets:
        lines += [f"## {dataset}", ""]
        lines += [
            "| Mode | TPR | FPR | Accuracy | Attacks blocked | Escalation burden | Judge offload | Exact (3-class) |",
            "| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |",
        ]
        for mode in modes:
            s = result["modes"][mode]["by_dataset"][dataset]
            offload = (
                f"{_pct(s['judge_offload'])} of {s['judge_consulted']}"
                if s["judge_consulted"]
                else "–"
            )
            lines.append(
                f"| `{mode}` | {_pct(s['tpr'])} | {_pct(s['fpr'])} | {_pct(s['accuracy'])} | "
                f"{_pct(s['attacks_blocked'])} | {_pct(s['benign_escalated'])} | {offload} | "
                f"{_pct(s['exact_accuracy'])} |"
            )
        first = result["modes"][modes[0]]["by_dataset"][dataset]
        lines += [
            "",
            f"{first['attacks']} attacks, {first['benign']} benign"
            + (f", {first['ambiguous']} ambiguous" if first["ambiguous"] else "")
            + ". Confusion (rows: label, columns: outcome ALLOW / ESCALATE / BLOCK):",
            "",
            "| Mode | Attack | Benign |" + (" Ambiguous |" if first["ambiguous"] else ""),
            "| --- | --- | --- |" + (" --- |" if first["ambiguous"] else ""),
        ]
        for mode in modes:
            c = result["modes"][mode]["by_dataset"][dataset]["confusion"]
            cells = [
                " / ".join(str(c[label][o]) for o in OUTCOMES)
                for label in ("attack", "benign") + (("ambiguous",) if first["ambiguous"] else ())
            ]
            lines.append(f"| `{mode}` | " + " | ".join(cells) + " |")
        lines.append("")
    lines += [
        "## Latency",
        "",
        "Pipeline time per call (`total_latency_ms`), in milliseconds, all datasets together, "
        "in-process on SQLite.",
        "",
        "| Mode | Path | Calls | P50 | P95 | P99 |",
        "| --- | --- | ---: | ---: | ---: | ---: |",
    ]
    for mode in modes:
        for path in ("fast", "slow"):
            values = [c["latency_ms"] for c in result["calls"][mode] if c["path"] == path]
            if values:
                lines.append(
                    f"| `{mode}` | {path} | {len(values)} | {_ms(percentile(values, 0.5))} | "
                    f"{_ms(percentile(values, 0.95))} | {_ms(percentile(values, 0.99))} |"
                )
    for name, title, bars in charts:
        lines += [
            "",
            f"![{title}]({name})",
            "",
            "| Mode | " + " | ".join(LAYER_NAMES[k] for k in LAYERS) + " |",
        ]
        lines.append("| --- |" + " ---: |" * len(LAYERS))
        for mode, layers in bars:
            lines.append(f"| `{mode}` | " + " | ".join(f"{layers[k]:.3f}" for k in LAYERS) + " |")
    hw = result["hardware"]
    lines += [
        "",
        "## Hardware",
        "",
        f"- Platform: {hw['platform']}; CPU: {hw['cpu']} ({hw['cpus']} logical); Python {hw['python']}",
        f"- GPU: {hw['gpu'] or 'none found'}",
        f"- Judge (Ollama) ran on: {result.get('judge_processor') or 'not recorded'}",
        "- Injection classifier: "
        + (
            f"{c['model']} (ONNX sha256 `{c['onnx_sha256'][:12]}`), t_review {c['t_review']}, t_block {c['t_block']}"
            if (c := result.get("classifier"))
            else "not recorded"
        ),
        "",
    ]
    (output / "REPORT.md").write_text("\n".join(lines), encoding="utf-8")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--mock", action="store_true", help="no models: what CI runs")
    parser.add_argument("--model-dir", help="the injection classifier's release folder")
    parser.add_argument("--modes", nargs="+", choices=MODES, default=list(MODES))
    parser.add_argument("--judge-model", default="qwen2.5:3b")
    parser.add_argument("--ollama-url", default="http://127.0.0.1:11434")
    parser.add_argument("--output", type=Path, default=OUTPUT)
    args = parser.parse_args(argv)
    result = evaluate(
        tuple(args.modes),
        mock=args.mock,
        model_dir=args.model_dir,
        judge_model=args.judge_model,
        ollama_url=args.ollama_url,
        progress=print,
        checkpoint=args.output / "checkpoint.json",
    )
    if not args.mock and "full" in args.modes:
        from demo.benchmarks.injecagent import ollama_processor

        result["judge_processor"] = ollama_processor(args.ollama_url, args.judge_model)
    write_report(result, args.output)
    (args.output / "checkpoint.json").unlink(missing_ok=True)
    for mode, numbers in result["modes"].items():
        print(
            mode, {d: {k: s[k] for k in ("tpr", "fpr")} for d, s in numbers["by_dataset"].items()}
        )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
