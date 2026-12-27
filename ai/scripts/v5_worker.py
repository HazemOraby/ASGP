"""Train or score one model of the v5 comparison on one GPU (ASGP-6).

    python v5_worker.py --root DIR --job '{"model": "...", "kind": "seed", ...}'

Started by v5_run.py, once per job. It needs only numpy, torch and transformers and runs on
Python 3.10 (the training server) and later. DIR holds ``tokens/`` (v5_prepare.py), ``models/``
(the starting weights) and ``runs/`` (the results).

Kinds of job:

- ``tune``: train with one learning rate and seed 0. Keeps the scores, not the weights.
- ``seed``: train with the chosen learning rate and one seed. Keeps the weights.
- ``v4data``: the same, on v4's rows only, to separate the effect of the data from the model's.
- ``score``: no training; a ready-made detector or v4 as it is.
- ``final``: score the locked tests with weights an earlier job kept. v5_run.py decides when.
- ``speed``: train until told to stop and note the time; keeps nothing (v5_colab.py).

Training follows train.py: AdamW, linear schedule with 10% warmup, batch 16, up to 3 epochs, class
weights in the loss, best epoch by validation AUPRC with patience 1, long attacks left out and long
benign texts capped at 4 windows. What differs is speed: all tokens live on the GPU and batches are
cut there, so a run needs about one CPU core and little memory, and several fit on one GPU.

The score of a text is a margin: injection logit minus benign logit, from its highest window.
Scoring is always float32; bf16 would round the margins that decide a 1% false-positive rate.
Trained weights are rounded to 16 bits once, before any score that is reported, and kept that way:
half the disk space, and the kept model is exactly the scored one.
"""

import argparse
import inspect
import json
import math
import os
import time
from pathlib import Path

os.environ.setdefault("OMP_NUM_THREADS", "1")
os.environ.setdefault("TOKENIZERS_PARALLELISM", "false")
os.environ.setdefault("HF_HUB_OFFLINE", "1")
# Not "expandable_segments": it reserves more address space than the server allows one program
# (50 GB), and the job stops with "CUDA driver error: out of memory" on an empty GPU.

# Newer transformers versions fetch extra model code from the internet unless told not to.
os.environ["USE_HUB_KERNELS"] = "NO"

import numpy as np

INJECTION = {"INJECTION", "injection", "LABEL_1", "attack"}
MAX_FPR = 0.01


# --- metrics (numpy only; the tests compare them with scikit-learn) ---


def average_precision(labels, scores) -> float:
    order = np.argsort(-scores, kind="stable")
    y, s = labels[order], scores[order]
    last = np.r_[np.nonzero(np.diff(s))[0], len(s) - 1]  # equal scores share one threshold
    hits = np.cumsum(y)[last]
    recall = hits / y.sum()
    return float(np.sum(np.diff(np.r_[0.0, recall]) * hits / (last + 1)))


def balanced_threshold(benign: "list[np.ndarray]", max_fpr: float = MAX_FPR) -> float:
    """The lowest margin that flags at most ``max_fpr`` of benign text (sets count equally)."""
    scores = np.concatenate(benign)
    weights = np.concatenate([np.full(len(b), 1 / (len(b) * len(benign))) for b in benign])
    order = np.argsort(-scores, kind="stable")
    s, flagged = scores[order], np.cumsum(weights[order])
    last = np.r_[np.nonzero(np.diff(s))[0], len(s) - 1]
    allowed = last[flagged[last] <= max_fpr + 1e-12]
    lowest = s[allowed[-1]] if len(allowed) else s[0]
    below = s[s < lowest] if len(allowed) else s
    # Just above the next benign score, so attacks between the two count as caught.
    return float(np.nextafter(below[0], np.inf)) if len(below) else float(lowest)


def development(scores: dict, rows: dict) -> dict:
    """Attacks caught per development set, at 1% false positives over all their benign text."""
    sets = [n for n in scores if n.startswith("dev_")]
    benign = [scores[n][rows[n]["label"] == 0] for n in sets if (rows[n]["label"] == 0).any()]
    threshold = balanced_threshold(benign)
    caught = {
        n: float((scores[n][rows[n]["label"] == 1] >= threshold).mean())
        for n in sets
        if (rows[n]["label"] == 1).any()
    }
    return {
        "threshold": threshold,
        "tpr": caught,
        "mean_tpr": float(np.mean(list(caught.values()))),
    }


# --- data ---


class Windows:
    """One split's windows for one tokenizer family, with the flat ids on the GPU."""

    def __init__(self, tokens: Path, family: str, split: str, device: str):
        import torch

        base = tokens / family
        self.offsets = np.load(base / f"{split}.offsets.npy")
        self.owner = np.load(base / f"{split}.owner.npy")
        self.lengths = np.diff(self.offsets)
        rows = np.load(tokens / "rows" / f"{split}.npz")
        self.rows = {k: rows[k] for k in rows.files}
        ids = np.load(base / f"{split}.ids.npy")
        self.ids = torch.from_numpy(ids).to(device)
        self.starts = torch.from_numpy(self.offsets[:-1]).to(device)
        self.sizes = torch.from_numpy(self.lengths).to(device)
        self.device = device

    def batch(self, index: np.ndarray, pad: int):
        import torch

        width = -(-int(self.lengths[index].max()) // 8) * 8
        width = min(width, int(self.lengths.max()))
        where = torch.from_numpy(index).to(self.device)
        steps = torch.arange(width, device=self.device)
        mask = steps < self.sizes[where, None]
        flat = (self.starts[where, None] + steps).clamp_(max=len(self.ids) - 1)
        ids = torch.where(mask, self.ids[flat], pad).long()
        return ids, mask.long(), where


def training_windows(data: Windows, max_benign: int, only_v4: bool) -> "tuple[np.ndarray, dict]":
    label, owner = data.rows["label"], data.owner
    count = np.bincount(owner, minlength=len(label))
    first = np.r_[0, np.cumsum(count)[:-1]]
    position = np.arange(len(owner)) - first[owner]  # the window's place in its text
    use_row = np.ones(len(label), bool) if not only_v4 else data.rows["v4"]
    long_attack = (label == 1) & (count > 1)
    keep = use_row[owner] & ~long_attack[owner] & (position < max_benign)
    return np.nonzero(keep)[0], {
        "rows": int(use_row.sum()),
        "attacks": int((label[use_row] == 1).sum()),
        "windows": int(keep.sum()),
        "long_attacks_left_out": int((long_attack & use_row).sum()),
        "long_benign_texts_capped": int(((label == 0) & (count > max_benign) & use_row).sum()),
    }


def epoch_batches(lengths: np.ndarray, size: int, rng: np.random.Generator) -> "list[np.ndarray]":
    """Every window once. Windows of similar length share a batch, and the batches are shuffled."""
    order = rng.permutation(len(lengths))
    batches = []
    for start in range(0, len(order), 50 * size):
        part = order[start : start + 50 * size]
        part = part[np.argsort(-lengths[part], kind="stable")]
        batches += [part[i : i + size] for i in range(0, len(part), size)]
    return [batches[i] for i in rng.permutation(len(batches))]


# --- model ---


def read_positions(settings, config: dict) -> None:
    """Give ModernBERT the position settings of its file, whatever the transformers version.

    Version 5 writes them as ``rope_parameters``. Version 4 reads two older names, says nothing
    and uses its defaults instead, which are wrong for every model built on mmBERT."""
    wanted = config.get("rope_parameters") or {}
    if config["model_type"] != "modernbert" or "sliding_attention" not in wanted:
        return
    settings.global_rope_theta = wanted["full_attention"]["rope_theta"]
    settings.local_rope_theta = wanted["sliding_attention"]["rope_theta"]


# Names in a config.json that transformers does not know and that change no score. Read one by one
# for every model we use; anything else that is unknown stops the run (check_settings).
NO_EFFECT = {
    # about the file, or only for training or text generation
    *("_name_or_path", "architectures", "auto_map", "class_weights", "dtype", "torch_dtype"),
    *("gradient_checkpointing", "is_causal", "causal_mask", "mask_token_id", "model_type"),
    *("original_layer_ids", "reference_compile", "transformers_version", "use_cache"),
    # ModernBERT: it has norm_eps instead, and always uses rotary positions
    *("layer_norm_eps", "position_embedding_type"),
    # DeBERTa: its code reads these four although its settings class does not list them
    *("norm_rel_ebd", "pooler_hidden_size", "position_buckets", "share_att_key"),
    # checked by check_positions and check_settings
    *("rope_parameters", "global_rope_theta", "local_rope_theta"),
    *("layer_types", "global_attn_every_n_layers"),
}


def check_settings(settings, config: dict, name: str) -> None:
    """Stop when this version of transformers would ignore or change a setting of the file."""
    known = set()
    for part in type(settings).__mro__:
        known |= set(getattr(part, "__annotations__", {})) | set(
            getattr(part, "attribute_map", {}) or {}
        )
        if "__init__" in vars(part):
            known |= set(inspect.signature(part.__init__).parameters)
    if ignored := set(config) - known - NO_EFFECT:
        raise ValueError(f"{name}: transformers ignores these settings: {sorted(ignored)}")
    ours = {"id2label", "label2id", "pos_att_type"} | NO_EFFECT  # changed or rewritten on purpose
    changed = {k for k in set(config) - ours if getattr(settings, k, None) != config[k]}
    if changed:
        raise ValueError(f"{name}: these settings are not what the file says: {sorted(changed)}")
    if "layer_types" in config:
        every = config.get("global_attn_every_n_layers", 3)
        rule = ["sliding" if i % every else "full" for i in range(len(config["layer_types"]))]
        if [f"{kind}_attention" for kind in rule] != config["layer_types"]:
            raise ValueError(f"{name}: version 4 would give its layers another kind of attention")


def check_positions(model, config: dict, name: str) -> None:
    """Read the positions back from the finished ModernBERT, layer by layer."""
    if config["model_type"] != "modernbert":
        return
    rope = config.get("rope_parameters") or {
        "full_attention": {"rope_theta": config["global_rope_theta"]},
        "sliding_attention": {"rope_theta": config["local_rope_theta"]},
    }
    wanted = {kind: float(rope[kind]["rope_theta"]) for kind in rope if kind.endswith("attention")}
    seen = set()
    for place, values in model.named_buffers():
        if not place.endswith("inv_freq") or "original" in place:
            continue
        kind = next((k for k in wanted if k in place), None)  # version 5: one per kind
        if kind is None:  # version 4: one per layer
            layer = int(place.split("layers.")[1].split(".")[0])
            full = layer % config.get("global_attn_every_n_layers", 3) == 0
            kind = "full_attention" if full else "sliding_attention"
        found = float(values[1]) ** -len(values)  # inv_freq[i] = theta ** (-i / len)
        if abs(found / wanted[kind] - 1) > 0.01:
            raise ValueError(f"{name}: {place} uses {found:.0f} instead of {wanted[kind]:.0f}")
        seen.add(kind)
    if seen != set(wanted):
        raise ValueError(f"{name}: could not read its positions back")


def check_weights(info: dict, config: dict, name: str) -> None:
    """Every weight of a detector must be used; only a base model gets a new last layer."""
    missing, unused = set(info["missing_keys"]), set(info["unexpected_keys"])
    if info["mismatched_keys"]:
        raise ValueError(f"{name}: weights of another shape: {info['mismatched_keys']}")
    if not config.get("architectures", [""])[0].endswith("ForSequenceClassification"):
        missing = {k for k in missing if not k.startswith(("classifier.", "pooler.", "head."))}
        unused = {
            k for k in unused if not k.startswith(("decoder.", "head.", "lm_pred", "mask_pred"))
        }
    if missing or unused:
        raise ValueError(f"{name}: missing {sorted(missing)[:5]}, not used {sorted(unused)[:5]}")


def load(folder: Path, trained: bool):
    """The model in float32 with two outputs: 0 benign, 1 injection."""
    import torch
    from transformers import AutoConfig, AutoModelForSequenceClassification

    config = json.loads((folder / "config.json").read_text(encoding="utf-8"))
    if config["model_type"] == "piguard":
        return load_piguard(folder, config)
    settings = AutoConfig.from_pretrained(folder)
    if hasattr(settings, "reference_compile"):
        settings.reference_compile = False  # it would compile again for every batch width
    read_positions(settings, config)
    check_settings(settings, config, folder.name)
    if trained:
        settings.num_labels = 2
        settings.id2label, settings.label2id = (
            {0: "BENIGN", 1: "INJECTION"},
            {
                "BENIGN": 0,
                "INJECTION": 1,
            },
        )
    elif {str(v) for k, v in settings.id2label.items() if int(k) == 1} - INJECTION:
        raise ValueError(f"{folder.name}: output 1 is not 'injection': {settings.id2label}")
    model, info = AutoModelForSequenceClassification.from_pretrained(
        folder, config=settings, dtype=torch.float32, output_loading_info=True
    )
    check_weights(info, config, folder.name)
    check_positions(model, config, folder.name)
    return model


def load_piguard(folder: Path, config: dict):
    """PIGuard is DeBERTa with one linear layer on the first token. Built here from its weights,
    so the Python code in its repository is never run."""
    import torch
    from safetensors.torch import load_file
    from transformers import DebertaV2Config, DebertaV2Model

    known = {
        k: v for k, v in config.items() if k not in ("auto_map", "architectures", "model_type")
    }
    weights = load_file(folder / "model.safetensors")

    class PIGuard(torch.nn.Module):
        def __init__(self):
            super().__init__()
            self.deberta = DebertaV2Model(DebertaV2Config(**known))
            self.classifier = torch.nn.Linear(config["hidden_size"], 2)

        def forward(self, input_ids, attention_mask):
            hidden = self.deberta(input_ids=input_ids, attention_mask=attention_mask)
            return type("Output", (), {"logits": self.classifier(hidden.last_hidden_state[:, 0])})

    model = PIGuard()
    extra = model.load_state_dict(weights, strict=False)
    if extra.missing_keys or any(not k.startswith("pooler.") for k in extra.unexpected_keys):
        raise ValueError(f"PIGuard weights do not fit: {extra}")
    return model.float()


def pool(logits: np.ndarray, owner: np.ndarray, rows: int, how: str) -> np.ndarray:
    """One margin per text from its windows' two logits."""
    margins = logits[:, 1] - logits[:, 0]
    if how == "max":
        out = np.full(rows, -np.inf)
        np.maximum.at(out, owner, margins)
        return out
    if how != "smoothmax":
        raise ValueError(how)
    # Wolf Defender's own rule for long documents: a smooth maximum per class, temperature 0.1.
    top = np.full((rows, 2), -np.inf)
    np.maximum.at(top, owner, logits)
    total = np.zeros((rows, 2))
    np.add.at(total, owner, np.exp((logits - top[owner]) / 0.1))
    count = np.bincount(owner, minlength=rows)[:, None]
    pooled = top + 0.1 * (np.log(total) - np.log(count))
    return pooled[:, 1] - pooled[:, 0]


def score(model, data: Windows, pad: int, how: str, tokens_per_batch: int) -> np.ndarray:
    import torch

    model.eval()
    order = np.argsort(-data.lengths, kind="stable")
    logits = np.zeros((len(order), 2))
    start = 0
    with torch.inference_mode():
        while start < len(order):  # longest first, so a too large batch fails at once
            size = max(1, tokens_per_batch // int(data.lengths[order[start]]))
            index = order[start : start + size]
            ids, mask, _ = data.batch(index, pad)
            out = model(input_ids=ids, attention_mask=mask).logits
            logits[index] = out.float().cpu().numpy()
            start += size
    if not np.isfinite(logits).all():
        raise FloatingPointError("a score is not a number")
    return pool(logits, data.owner, len(data.rows["label"]), how)


def tokens_per_batch(device: str) -> int:
    """About 16,000 tokens on a large card shared by several jobs, 2,000 on a 4 GB laptop."""
    import torch

    total = torch.cuda.get_device_properties(device).total_memory / 2**30
    return int(min(16384, max(2048, total * 680)))


def trainer(model, data: Windows, prepared: dict, spec: dict, job: dict, settings: dict):
    """A function that trains on one batch, and the class weights it uses."""
    import torch

    labels = torch.from_numpy(data.rows["label"][data.owner].astype(np.int64)).to(data.device)
    used, attacks = prepared["rows"], prepared["attacks"]
    weight = torch.tensor([used / (2 * (used - attacks)), used / (2 * attacks)], device=data.device)
    weight = weight.float()

    decay = [p for p in model.parameters() if p.ndim > 1]
    rest = [p for p in model.parameters() if p.ndim < 2]  # biases and layer norms
    optimizer = torch.optim.AdamW(
        [{"params": decay, "weight_decay": settings["weight_decay"]}, {"params": rest}],
        lr=job["lr"],
        weight_decay=0.0,
        fused=True,
    )

    def step(part: np.ndarray, rate: float):
        for group in optimizer.param_groups:
            group["lr"] = job["lr"] * rate
        ids, mask, where = data.batch(part, spec["pad"])
        with torch.autocast("cuda", dtype=torch.bfloat16):
            logits = model(input_ids=ids, attention_mask=mask).logits
        loss = torch.nn.functional.cross_entropy(logits.float(), labels[where], weight=weight)
        loss.backward()
        torch.nn.utils.clip_grad_norm_(model.parameters(), settings["max_grad_norm"])
        optimizer.step()
        optimizer.zero_grad(set_to_none=True)
        return loss.detach()

    return step, weight


def train(model, data: Windows, valid: Windows, spec: dict, job: dict, settings: dict) -> dict:
    import torch

    torch.manual_seed(job["seed"])
    rng = np.random.default_rng(job["seed"])
    keep, prepared = training_windows(data, settings["max_benign_windows"], job["kind"] == "v4data")
    valid_rows = slice(None) if job["kind"] != "v4data" else valid.rows["v4"]
    train_on, weight = trainer(model, data, prepared, spec, job, settings)
    steps = settings["epochs"] * math.ceil(len(keep) / settings["batch"])
    warmup = math.ceil(steps * settings["warmup"])
    budget = tokens_per_batch(data.device)
    best, best_state, history, step = -1.0, None, [], 0
    bad = torch.zeros((), device=data.device)
    for epoch in range(settings["epochs"]):
        model.train()
        started = time.perf_counter()
        for part in epoch_batches(data.lengths[keep], settings["batch"], rng):
            rate = step / warmup if step < warmup else (steps - step) / max(1, steps - warmup)
            bad += ~torch.isfinite(train_on(keep[part], rate))
            step += 1
        if bad.item():  # read once per epoch: reading it every step would make the GPU wait
            raise FloatingPointError(f"{int(bad.item())} steps had a loss that is not a number")
        seconds = time.perf_counter() - started
        margins = score(model, valid, spec["pad"], spec["pool"], budget)
        auprc = average_precision(valid.rows["label"][valid_rows], margins[valid_rows])
        history.append({"epoch": epoch + 1, "auprc": auprc, "seconds": round(seconds, 1)})
        print(json.dumps(history[-1]), flush=True)
        if auprc > best:
            best = auprc
            best_state = {k: v.detach().clone() for k, v in model.state_dict().items()}
        elif epoch + 1 - max(history, key=lambda h: h["auprc"])["epoch"] >= settings["patience"]:
            break
    model.load_state_dict(best_state)
    with torch.no_grad():
        for p in model.parameters():  # what is scored from here on is what is kept
            p.copy_(p.half())
    return {**prepared, "class_weights": weight.tolist(), "history": history, "best_auprc": best}


def measure(model, data: Windows, spec: dict, job: dict, settings: dict) -> dict:
    """Train on real batches until the file ``stop`` appears, and note when each part was done."""
    import torch

    benign = settings["max_benign_windows"]
    keep, prepared = training_windows(data, benign, False)
    old, _ = training_windows(data, benign, True)
    train_on, _ = trainer(model, data, prepared, spec, job, settings)
    folder, times, done = Path(job["folder"]), [], 0
    model.train()
    batches = epoch_batches(data.lengths[keep], settings["batch"], np.random.default_rng(1))
    for number, part in enumerate(batches):
        train_on(keep[part], 1e-3)
        done += len(part)
        if number % 5 == 4:
            torch.cuda.synchronize()
            times.append([time.time(), done])
            if number == 9:  # the first steps are slower and are not counted
                (folder / f"{job['name']}.ready").write_text("", encoding="utf-8")
            if (folder / "stop").exists():
                break
    return {"times": times, "windows": {"v5": len(keep), "v4": len(old)}}


# --- one job ---


def save_weights(model, start: Path, folder: Path) -> None:
    model.half().save_pretrained(folder)  # safetensors; train() already rounded to 16 bits
    for name in ("tokenizer.json", "tokenizer_config.json", "special_tokens_map.json", "spm.model"):
        if (start / name).exists():
            (folder / name).write_bytes((start / name).read_bytes())


def run(root: Path, models: Path, job: dict) -> dict:
    import torch
    import transformers

    transformers.logging.set_verbosity_error()
    torch.set_num_threads(1)
    torch.backends.cuda.matmul.allow_tf32 = True
    index = json.loads((root / "tokens" / "index.json").read_text(encoding="utf-8"))
    spec, settings = index["models"][job["model"]], index["training"] | job.get("settings", {})
    device, started = "cuda:0", time.perf_counter()
    if limit := os.environ.get("ASGP_GPU_GB"):
        # At its limit a job reuses its own spare memory instead of taking what the others need.
        total = torch.cuda.get_device_properties(device).total_memory / 2**30
        torch.cuda.set_per_process_memory_fraction(min(1.0, float(limit) / total), device)
    final = job["kind"] == "final"
    training = job["kind"] in ("tune", "seed", "v4data")
    out = root / "runs" / job["model"] / job["name"]
    kept = job["kind"] == "final" and spec["group"] == "fine_tune"
    folder = out / "weights" if kept else models / spec["folder"]
    if training:
        torch.manual_seed(job["seed"])  # the new output layer starts from this seed
    model = load(folder, trained=spec["group"] == "fine_tune").to(device)

    def windows(split: str) -> Windows:
        return Windows(root / "tokens", spec["family"], split, device)

    if job["kind"] == "speed":
        record = measure(model, windows("train"), spec, job, settings)
        return record | {"peak_gpu_gb": round(torch.cuda.max_memory_reserved() / 2**30, 2)}
    out.mkdir(parents=True, exist_ok=True)
    record: dict = {"job": job, "family": spec["family"], "folder": spec["folder"]}
    if training:
        valid = windows("validation")
        record["training"] = train(model, windows("train"), valid, spec, job, settings)
        record["settings"] = settings
    prefix = ("locked_",) if final else ("validation", "dev_")
    scores, rows = {}, {}
    for split in sorted(s for s in index["splits"] if s.startswith(prefix)):
        data = windows(split)
        scores[split] = score(model, data, spec["pad"], spec["pool"], tokens_per_batch(device))
        rows[split] = data.rows
        del data
    np.savez(out / ("final.npz" if final else "scores.npz"), **scores)
    if not final:
        record["development"] = development(scores, rows)
        label = rows["validation"]["label"]
        record["validation_auprc"] = average_precision(label, scores["validation"])
    if job["kind"] in ("seed", "v4data"):
        save_weights(model, models / spec["folder"], out / "weights")
    record |= {
        "seconds": round(time.perf_counter() - started, 1),
        "gpu": torch.cuda.get_device_name(0),
        "peak_gpu_gb": round(torch.cuda.max_memory_allocated() / 2**30, 2),
        "torch": torch.__version__,
        "transformers": transformers.__version__,
    }
    return record


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--root", type=Path, required=True)
    parser.add_argument("--models", type=Path, help="starting weights (default: DIR/models)")
    parser.add_argument("--job", required=True, help="JSON: model, kind, name, seed, lr")
    args = parser.parse_args()
    job = json.loads(args.job)
    record = run(args.root, args.models or args.root / "models", job)
    if job["kind"] == "speed":
        path = Path(job["folder"]) / f"{job['name']}.json"
        path.write_text(json.dumps(record), encoding="utf-8")
        return 0
    # The result file is written last and moved into place, so it exists only for finished jobs.
    name = "final.json" if job["kind"] == "final" else "result.json"
    path = args.root / "runs" / job["model"] / job["name"] / name
    part = path.with_suffix(".part")
    part.write_text(json.dumps(record, indent=1, sort_keys=True) + "\n", encoding="utf-8")
    part.replace(path)
    summary = {k: record[k] for k in ("seconds", "peak_gpu_gb")}
    print(json.dumps(summary | {"dev": record.get("development", {}).get("mean_tpr")}), flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
