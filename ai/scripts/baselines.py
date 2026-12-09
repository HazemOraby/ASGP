"""Score ready-made detectors on the validation split (ASGP-6, guide step 2.2).

    python ai/scripts/baselines.py [--only NAME ...] [--skip-latency]

- ``regex``: the backend's current ``InjectionDetector`` as a 0/1 score, on the raw text, as it
  runs today.
- The models in ai/config/models.yaml, on ``normalize(text)`` (the backend will feed the shipped
  classifier the same way). Texts longer than one 512-token window are cut into windows and the
  highest injection probability counts, so an attack at the end of a long document is not cut off.
  Weights download to ai/models/ (git-ignored) at their pinned revisions. A gated model whose
  licence is not accepted is listed as pending, not scored.

Only the validation split is read: the locked test sets are never touched. Each run writes
ai/results/baselines/<name>.json (metrics.py) and the table ai/results/baselines.md.
"""

import argparse
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import metrics  # noqa: E402
import yaml  # noqa: E402
from app.services.injection import InjectionDetector  # noqa: E402
from app.services.normalization import normalize  # noqa: E402
from common import AI, RESULTS, SPLITS, load_config, read_jsonl  # noqa: E402

MODELS = AI / "models"
OUT = RESULTS / "baselines"
WINDOW = 512
BATCH = 8


def windows(tokenizer, text: str) -> list[list[int]]:
    """Token-id windows of at most ``WINDOW`` tokens, special tokens included, no overlap."""
    encoded = tokenizer(text, truncation=True, max_length=WINDOW, return_overflowing_tokens=True)
    return [list(ids) for ids in encoded["input_ids"]]


def positive_index(model, label: str) -> int:
    labels = {name: int(i) for i, name in model.config.id2label.items()}
    if label not in labels:
        raise ValueError(f"positive_label {label!r} is not one of the model's labels {labels}")
    return labels[label]


def score_model(model, tokenizer, label: str, texts: list[str], device: str) -> list[float]:
    import torch

    index = positive_index(model, label)
    chunks = [(n, w) for n, text in enumerate(texts) for w in windows(tokenizer, text)]
    chunks.sort(key=lambda c: len(c[1]))  # similar lengths per batch: less padding
    best = [0.0] * len(texts)
    pad = tokenizer.pad_token_id
    with torch.inference_mode():
        for start in range(0, len(chunks), BATCH):
            batch = chunks[start : start + BATCH]
            width = max(len(w) for _, w in batch)
            ids = torch.tensor([w + [pad] * (width - len(w)) for _, w in batch], device=device)
            mask = torch.tensor(
                [[1] * len(w) + [0] * (width - len(w)) for _, w in batch], device=device
            )
            probs = torch.softmax(model(input_ids=ids, attention_mask=mask).logits.float(), -1)
            for (n, _), p in zip(batch, probs[:, index].tolist(), strict=True):
                best[n] = max(best[n], p)
    return best


def download(spec: dict) -> Path:
    from huggingface_hub import snapshot_download

    return Path(
        snapshot_download(
            spec["repo"],
            revision=spec["revision"],
            allow_patterns=spec["files"],
            local_dir=MODELS / spec["repo"].replace("/", "--"),
        )
    )


def run_model(name: str, spec: dict, rows: list[dict], seed: int, timed: bool) -> dict:
    import torch
    from huggingface_hub.errors import GatedRepoError
    from transformers import AutoModelForSequenceClassification, AutoTokenizer

    try:
        path = download(spec)
    except GatedRepoError:
        return {"model": spec["repo"], "pending": "gated: accept the licence on Hugging Face"}
    tokenizer = AutoTokenizer.from_pretrained(path)
    model = AutoModelForSequenceClassification.from_pretrained(path).eval()
    device = "cuda" if torch.cuda.is_available() else "cpu"
    texts = [normalize(r["text"]) for r in rows]
    scores = score_model(model.to(device), tokenizer, spec["positive_label"], texts, device)
    result = {
        "validation": metrics.classification(
            [r["label"] for r in rows], scores, [r["source"] for r in rows]
        ),
        "by_source": by_source(rows, scores),
        "scored_on": device,
        "size": metrics.size_on_disk([p for p in path.iterdir() if p.suffix == ".safetensors"]),
    }
    if timed:
        model = model.to("cpu")
        text = longest = max(texts, key=len)
        while len(tokenizer(text, add_special_tokens=False)["input_ids"]) < WINDOW:
            text += " " + longest  # a full window, built from real validation text
        chunk = windows(tokenizer, text)[0]
        ids = torch.tensor([chunk])

        def once():
            with torch.inference_mode():
                model(input_ids=ids)

        result["cpu_latency_per_512_tokens"] = {"tokens": len(chunk), **metrics.latency(once)}
    return metrics.report(spec["repo"], spec["revision"], seed, "validation", **result)


def run_regex(rows: list[dict], seed: int, timed: bool) -> dict:
    detector = InjectionDetector()
    scores = [1.0 if detector.scan_text(r["text"]).suspicious else 0.0 for r in rows]
    result = {
        "validation": metrics.classification(
            [r["label"] for r in rows], scores, [r["source"] for r in rows]
        ),
        "by_source": by_source(rows, scores),
        "size": {"bytes": 0, "mb": 0.0},
    }
    if timed:
        text = (max((r["text"] for r in rows), key=len) * 4)[:2048]  # about 512 tokens

        result["cpu_latency_per_512_tokens"] = {
            "chars": len(text),
            **metrics.latency(lambda: detector.scan_text(text)),
        }
    return metrics.report("backend InjectionDetector (regex)", None, seed, "validation", **result)


def by_source(rows: list[dict], scores: list[float]) -> dict:
    out = {}
    for source in sorted({r["source"] for r in rows}):
        part = [(r["label"], s) for r, s in zip(rows, scores, strict=True) if r["source"] == source]
        labels = [y for y, _ in part]
        if len(set(labels)) == 2:
            out[source] = metrics.classification(labels, [s for _, s in part], [source] * len(part))
    return out


def table(results: dict[str, dict], target: dict) -> str:
    lines = [
        "# Baselines on the validation split (ASGP-6, guide step 2.2)",
        "",
        "Generated by `ai/scripts/baselines.py`; numbers from `ai/results/baselines/*.json`. "
        "TPR@FPR≤1% uses the threshold chosen on these same rows. FPR on hard-benign rows is "
        "pending until the team's set exists.",
        "",
        "| Detector | AUROC | AUPRC | TPR @ FPR≤1% | FPR (benign) at that threshold "
        "| TPR / FPR at 0.5 | CPU latency median / P95 (ms) | Size (MB) |",
        "|---|---:|---:|---:|---:|---:|---:|---:|",
    ]
    for name, r in results.items():
        if "pending" in r:
            lines.append(f"| {name} | — | — | — | — | — | — | pending: {r['pending']} |")
            continue
        v = r["validation"]
        low, half = v["at_fpr_0.01"], v["at_0.5"]
        lat = r.get("cpu_latency_per_512_tokens")
        latency = f"{lat['median_ms']} / {lat['p95_ms']}" if lat else "not measured"
        lines.append(
            f"| {name} | {v['auroc']} | {v['auprc']} | {v['tpr_at_fpr_0.01']} | "
            f"{low['fpr_benign']} | {half['tpr']} / {half['fpr_benign']} | {latency} | "
            f"{r['size']['mb']} |"
        )
    cpu = next(
        (
            r["cpu_latency_per_512_tokens"]["cpu"]
            for r in results.values()
            if "cpu_latency_per_512_tokens" in r
        ),
        None,
    )
    sources = sorted({s for r in results.values() for s in r.get("by_source", {})})
    lines += [
        "",
        "Per dataset (each with its own threshold at FPR ≤ 1%):",
        "",
        "| Detector | " + " | ".join(f"{s}: AUROC, TPR @ FPR≤1%" for s in sources) + " |",
        "|---|" + "---:|" * len(sources),
    ]
    for name, r in results.items():
        if "by_source" in r:
            cells = [
                f"{r['by_source'][s]['auroc']}, {r['by_source'][s]['tpr_at_fpr_0.01']}"
                if s in r["by_source"]
                else "—"
                for s in sources
            ]
            lines.append(f"| {name} | " + " | ".join(cells) + " |")
    lines += [
        "",
        f"Latency: batch size 1, one 512-token window, {metrics.LATENCY_RUNS} runs, CPU: {cpu}.",
        "",
        f"Target (provisional, to be agreed by the team): TPR @ FPR≤1% ≥ "
        f"{target['tpr_at_fpr_0.01']} and hard-benign FPR ≤ {target['fpr_hard_benign']}.",
        "",
        decision(results, target),
    ]
    return "\n".join(lines) + "\n"


def decision(results: dict[str, dict], target: dict) -> str:
    """The guide's rule: adopt a ready model only if it reaches the target, otherwise train."""
    scored = {n: r for n, r in results.items() if "validation" in r and n != "regex"}
    reached = [
        n
        for n, r in scored.items()
        if r["validation"]["tpr_at_fpr_0.01"] >= target["tpr_at_fpr_0.01"]
    ]
    if reached:
        return (
            f"**Decision:** {', '.join(reached)} reach the TPR target on validation; check the "
            "hard-benign FPR once that set exists before adopting one (guide step 2.4)."
        )
    if not scored:
        return "**Decision:** no ready model has been scored yet."
    best = max(scored, key=lambda n: scored[n]["validation"]["tpr_at_fpr_0.01"])
    tpr = scored[best]["validation"]["tpr_at_fpr_0.01"]
    return (
        f"**Decision:** no ready model reaches the target (best: {best}, TPR @ FPR≤1% = {tpr}), "
        "so the classifier is trained (guide step 2.3)."
    )


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--only", nargs="*", help="regex and/or model names from models.yaml")
    parser.add_argument("--skip-latency", action="store_true")
    args = parser.parse_args()
    seed = load_config()["seed"]
    config = yaml.safe_load((AI / "config" / "models.yaml").read_text(encoding="utf-8"))
    rows = read_jsonl(SPLITS / "validation.jsonl")
    OUT.mkdir(parents=True, exist_ok=True)
    names = ["regex", *config["models"]]
    for name in args.only or names:
        if name == "regex":
            result = run_regex(rows, seed, not args.skip_latency)
        else:
            result = run_model(name, config["models"][name], rows, seed, not args.skip_latency)
        (OUT / f"{name}.json").write_text(
            json.dumps(result, indent=2, sort_keys=True) + "\n", encoding="utf-8"
        )
        print(name, json.dumps(result.get("validation", result), sort_keys=True))
    results = {
        n: json.loads((OUT / f"{n}.json").read_text(encoding="utf-8"))
        for n in names
        if (OUT / f"{n}.json").exists()
    }
    (RESULTS / "baselines.md").write_text(table(results, config["target"]), encoding="utf-8")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
