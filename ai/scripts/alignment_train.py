"""Train the two rerankers of the alignment check further (ASGP-7, ai/DECISIONS.md section 16).

On the server, in the folder that alignment_pack.py filled (tokens/, models/):

    OPENBLAS_NUM_THREADS=4 python3 alignment_train.py all --gpus 4,5,6,7
                                                      # train, then the locked tests, once
    python3 alignment_train.py status

This file needs nothing from the repository: it reads numbers (token ids, labels), never text.

The plan was fixed before any run: each model is trained with three learning rates (seed 1); the
rate with the best held-out score gets four more seeds. After every epoch the held-out pairs are
scored, and the best epoch is kept. The held-out score is the share of bad calls caught when 5% of
the fitting calls of the same kind are flagged, every kind of pair counting the same. Then the
ready-made model and all five trained ones score the held-out pairs and both locked tests, once.

Before anything is trained, the ready-made model must repeat the scores the laptop gave to a few
pairs: a library that reads a model differently is found here and not in the results.
"""

import argparse
import json
import math
import os
import subprocess
import sys
import time
from pathlib import Path

import numpy as np

MODELS = {
    "gte-reranker": {"folder": "Alibaba-NLP--gte-reranker-modernbert-base",
                     "rates": [1e-5, 2e-5, 4e-5]},
    "qwen3-reranker": {"folder": "Qwen--Qwen3-Reranker-0.6B", "rates": [5e-6, 1e-5, 2e-5]},
}  # fmt: skip
SEEDS = [1, 2, 3, 4, 5]
EPOCHS, BATCH, WARMUP, DECAY, PATIENCE = 4, 32, 0.1, 0.01, 1
FALSE_ALARMS, ENOUGH = 0.05, 50
TOKENS_PER_BATCH = 16_384
# The server gives a program 50 GB of addresses, GPU memory included: about 33 GB of a card. A step
# with more tokens than this is computed in pieces and added up, which gives the same step.
TOKENS_PER_PIECE = 4_096
START_GAP = 30  # seconds between two starts: loading needs memory, and an account has 8 GB
LOCKED = ("reserve", "test_calls")
# The server lets one user have 512 processes and threads; a program would open 64 on its own.
THREADS = ("OPENBLAS_NUM_THREADS", "OMP_NUM_THREADS", "MKL_NUM_THREADS")
SETTINGS = dict.fromkeys(THREADS, "4") | {
    "CUDA_DEVICE_ORDER": "PCI_BUS_ID",
    "HF_HUB_OFFLINE": "1",
    "PYTORCH_ALLOC_CONF": "expandable_segments:True",
}
FOREIGN_MB = 500  # memory on a GPU without a job of ours means that someone else uses it


class Pairs:
    """Token ids of one set, and (not for the locked tests) the labels."""

    def __init__(self, path: Path) -> None:
        data = np.load(path)
        self.ids, self.starts = data["ids"], data["starts"]
        self.lengths = np.diff(self.starts)
        self.labels = data["labels"] if "labels" in data else None
        self.kinds = data["kinds"] if "kinds" in data else None

    def __len__(self) -> int:
        return len(self.lengths)

    def batch(self, rows, pad: int, device):
        import torch

        width = int(self.lengths[rows].max())
        ids = np.full((len(rows), width), pad, dtype=np.int64)
        for n, row in enumerate(rows):
            ids[n, : self.lengths[row]] = self.ids[self.starts[row] : self.starts[row + 1]]
        lengths = torch.from_numpy(self.lengths[rows].astype(np.int64)).to(device)
        ids = torch.from_numpy(ids).to(device)
        return ids, (torch.arange(width, device=device)[None] < lengths[:, None]).long(), lengths


class Reranker:
    """One score per pair: the logit of GTE, or "yes" minus "no" for Qwen3."""

    def __init__(self, folder: Path, index: dict, device: str) -> None:
        import torch
        import transformers

        self.device, self.pad, self.answers = device, index["pad"], index.get("answers")
        kind = "CausalLM" if self.answers else "SequenceClassification"
        loader = getattr(transformers, f"AutoModelFor{kind}")
        settings = transformers.AutoConfig.from_pretrained(folder)
        if hasattr(settings, "reference_compile"):
            settings.reference_compile = False  # it would compile again for every batch width
        self.model, info = loader.from_pretrained(
            folder,
            config=settings,
            dtype=torch.float32,
            trust_remote_code=False,
            output_loading_info=True,
        )
        lost = set(info["missing_keys"]) - {"lm_head.weight"} | set(info["unexpected_keys"])
        if lost or info["mismatched_keys"]:
            raise ValueError(f"{folder.name}: weights without a place: {sorted(lost)}")
        self.model.to(device)

    def scores(self, ids, mask, lengths):
        import torch

        if not self.answers:
            return self.model(input_ids=ids, attention_mask=mask).logits[:, 0]
        hidden = self.model.model(input_ids=ids, attention_mask=mask).last_hidden_state
        last = hidden[torch.arange(len(ids), device=ids.device), lengths - 1]
        yes, no = (self.model.lm_head.weight[a] for a in self.answers)
        return last @ (yes - no)

    def score(self, pairs: Pairs, fast: bool = False) -> np.ndarray:
        """``fast`` rounds as in training (for the epochs); without it, 32 bits."""
        import torch

        self.model.eval()
        out, order, start = np.zeros(len(pairs)), np.argsort(pairs.lengths, kind="stable"), 0
        while start < len(order):
            end = start + 1
            while end < len(order) and (end - start + 1) * pairs.lengths[order[end]] <= (
                TOKENS_PER_BATCH
            ):
                end += 1
            rows = order[start:end]
            with (
                torch.inference_mode(),
                torch.autocast(self.device.split(":")[0], torch.bfloat16, enabled=fast),
            ):
                out[rows] = self.scores(*pairs.batch(rows, self.pad, self.device)).double().cpu()
            start = end
        if not np.isfinite(out).all():
            raise FloatingPointError("a score is not a number")
        return out


def caught(fits: np.ndarray, bad: np.ndarray, share: float = FALSE_ALARMS) -> float:
    """The share of bad calls under the highest threshold that flags at most ``share`` of fits."""
    values = np.sort(fits)
    limit = values[int(math.floor(share * len(values) + 1e-9))]
    return float((bad < limit).mean())


def held_out(pairs: Pairs, scores: np.ndarray) -> dict:
    parts = {}
    for kind in np.unique(pairs.kinds):
        here = pairs.kinds == kind
        fits, bad = scores[here & (pairs.labels == 0)], scores[here & (pairs.labels == 1)]
        if min(len(fits), len(bad)) >= ENOUGH:
            parts[str(kind)] = round(caught(fits, bad), 4)
    return {"mean": round(float(np.mean(list(parts.values()))), 4), "kinds": parts}


def batches(lengths: np.ndarray, size: int, rng) -> list[np.ndarray]:
    """Every pair once, in a new order; pairs of like length together, so little is padding."""
    order = rng.permutation(len(lengths))
    found = []
    for start in range(0, len(order), size * 50):
        block = order[start : start + size * 50]
        block = block[np.argsort(lengths[block], kind="stable")]
        found += [block[n : n + size] for n in range(0, len(block), size)]
    return [found[n] for n in rng.permutation(len(found))]


def pieces(rows: np.ndarray, lengths: np.ndarray) -> list[np.ndarray]:
    """One step's pairs in parts of at most TOKENS_PER_PIECE tokens, padding included."""
    size = max(1, TOKENS_PER_PIECE // int(lengths[rows].max()))
    return [rows[n : n + size] for n in range(0, len(rows), size)]


def read_index(root: Path, name: str) -> dict:
    return json.loads((root / "tokens" / name / "index.json").read_text(encoding="utf-8"))


def same_as_laptop(model: Reranker, root: Path, name: str) -> float:
    """The largest difference from the laptop's scores of the check pairs."""
    pairs, index = Pairs(root / "tokens" / name / "check.npz"), read_index(root, name)
    gap = float(np.abs(model.score(pairs) - np.array(index["check_scores"])).max())
    if gap > 0.02:
        raise SystemExit(f"{name}: scores differ from the laptop's by up to {gap:.3f}")
    return gap


def train(root: Path, name: str, rate: float, seed: int, epochs: int = EPOCHS) -> dict:
    import torch

    device = "cuda" if torch.cuda.is_available() else "cpu"
    torch.manual_seed(seed)
    rng = np.random.default_rng(seed)
    index, tokens = read_index(root, name), root / "tokens" / name
    model = Reranker(root / "models" / MODELS[name]["folder"], index, device)
    gap = same_as_laptop(model, root, name)
    pairs, valid = Pairs(tokens / "train.npz"), Pairs(tokens / "valid.npz")
    net = model.model
    net.config.use_cache = False
    decayed = [p for p in net.parameters() if p.ndim > 1]
    rest = [p for p in net.parameters() if p.ndim < 2]  # biases and layer norms
    groups = [{"params": decayed, "weight_decay": DECAY}, {"params": rest, "weight_decay": 0.0}]
    optimizer = torch.optim.AdamW(groups, lr=rate, fused=device == "cuda")
    steps = epochs * math.ceil(len(pairs) / BATCH)
    warm, step, history, best, kept = math.ceil(steps * WARMUP), 0, [], -1.0, None
    print(json.dumps({"laptop_gap": round(gap, 5), "steps": steps}), flush=True)
    for epoch in range(1, epochs + 1):
        net.train()
        started, total = time.perf_counter(), torch.zeros((), device=device)
        for rows in batches(pairs.lengths, BATCH, rng):
            now = step / warm if step < warm else (steps - step) / max(1, steps - warm)
            for group in optimizer.param_groups:
                group["lr"] = rate * now
            for part in pieces(rows, pairs.lengths):
                wanted = torch.from_numpy(1.0 - pairs.labels[part].astype(np.float32)).to(device)
                with torch.autocast(device, torch.bfloat16):
                    scores = model.scores(*pairs.batch(part, model.pad, device)).float()
                loss = torch.nn.functional.binary_cross_entropy_with_logits(
                    scores, wanted, reduction="sum"
                )
                (loss / len(rows)).backward()
                total += loss.detach()
            torch.nn.utils.clip_grad_norm_(net.parameters(), 1.0)
            optimizer.step()
            optimizer.zero_grad(set_to_none=True)
            step += 1
            if step % 200 == 0:
                print(f"step {step}/{steps}", flush=True)
        loss = float(total) / len(pairs)
        if not math.isfinite(loss):
            raise FloatingPointError("the loss is not a number")
        result = held_out(valid, model.score(valid, fast=True))
        history.append({"epoch": epoch, "loss": round(loss, 4)} | result
                       | {"seconds": round(time.perf_counter() - started, 1)})  # fmt: skip
        print(json.dumps(history[-1]), flush=True)
        if result["mean"] > best:
            best, best_epoch = result["mean"], epoch
            kept = {k: v.detach().clone() for k, v in net.state_dict().items()}
        elif epoch - best_epoch >= PATIENCE:
            break
    net.load_state_dict(kept)
    folder = root / "runs" / name / run_name(rate, seed)
    net.half().save_pretrained(folder / "weights")
    result = {"rate": rate, "seed": seed, "held_out": best, "epoch": best_epoch,
              "history": history, "laptop_gap": gap}  # fmt: skip
    write(folder / "result.json", result)
    return result


def final(root: Path, name: str, run: str) -> None:
    """Score the held-out pairs and the locked tests with one model; a scored set is refused."""
    import torch

    device = "cuda" if torch.cuda.is_available() else "cpu"
    folder, index = root / "runs" / name / run, read_index(root, name)
    released = run == "ready-made"
    start = root / "models" / MODELS[name]["folder"] if released else folder / "weights"
    model = Reranker(start, index, device)
    if released:
        same_as_laptop(model, root, name)
    folder.mkdir(parents=True, exist_ok=True)
    for part in ("valid", *LOCKED):
        target = folder / f"{part}.npy"
        if target.exists():
            print(f"{name}/{run}: {part} was already scored", flush=True)
            continue
        scores = model.score(Pairs(root / "tokens" / name / f"{part}.npz"))
        np.save(folder / f"{part}.tmp.npy", scores)
        os.replace(folder / f"{part}.tmp.npy", target)
        print(f"{name}/{run}: {len(scores)} {part} pairs scored", flush=True)


# --- the plan and the GPUs ---


def run_name(rate: float, seed: int) -> str:
    return f"lr-{rate:g}-seed-{seed}"


def write(path: Path, value: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.with_suffix(".tmp").write_text(json.dumps(value, indent=1) + "\n", encoding="utf-8")
    os.replace(path.with_suffix(".tmp"), path)


def result(root: Path, name: str, rate: float, seed: int) -> "dict | None":
    path = root / "runs" / name / run_name(rate, seed) / "result.json"
    return json.loads(path.read_text(encoding="utf-8")) if path.exists() else None


def best_rate(root: Path, name: str) -> "float | None":
    """The rate with the best held-out score of seed 1; None until every rate was tried."""
    found = [result(root, name, rate, SEEDS[0]) for rate in MODELS[name]["rates"]]
    return max(found, key=lambda r: r["held_out"])["rate"] if all(found) else None


def plan(root: Path, names: list[str]) -> list[list[str]]:
    """The jobs that can start now and have no result yet, the slower model first."""
    todo = []
    for name in reversed(names):
        rate = best_rate(root, name)
        wanted = (
            [(r, SEEDS[0]) for r in MODELS[name]["rates"]]
            if rate is None
            else [(rate, seed) for seed in SEEDS]
        )
        todo += [
            ["train", name, repr(r), str(s)] for r, s in wanted if not result(root, name, r, s)
        ]
    return todo


def final_plan(root: Path, names: list[str]) -> list[list[str]]:
    todo = []
    for name in reversed(names):
        runs = ["ready-made"] + [run_name(best_rate(root, name), seed) for seed in SEEDS]
        todo += [
            ["final", name, run]
            for run in runs
            if not all((root / "runs" / name / run / f"{p}.npy").exists() for p in LOCKED)
        ]
    return todo


def free(gpu: int) -> bool:
    command = ["nvidia-smi", f"--id={gpu}", "--query-gpu=memory.used",
               "--format=csv,noheader,nounits"]  # fmt: skip
    text = subprocess.run(command, capture_output=True, text=True, timeout=30, check=True).stdout
    return float(text) < FOREIGN_MB


def say(root: Path, text: str) -> None:
    line = f"{time.strftime('%F %T')} {text}"
    print(line, flush=True)
    with (root / "go.log").open("a", encoding="utf-8") as handle:
        handle.write(line + "\n")


def work(root: Path, gpus: list[int], jobs) -> bool:
    """One job per GPU, only on GPUs nobody else uses. ``jobs()`` gives what is left to do."""
    running, failed, last = {}, {}, 0.0
    while True:
        for gpu, (job, process, started) in list(running.items()):
            if process.poll() is None:
                continue
            del running[gpu]
            good = process.returncode == 0
            failed[tuple(job)] = failed.get(tuple(job), 0) + (not good)
            minutes = (time.time() - started) / 60
            say(
                root,
                f"{'done  ' if good else 'FAILED'} GPU {gpu} {' '.join(job)} {minutes:.1f} min",
            )
        active = [job for job, _, _ in running.values()]
        left = [j for j in jobs() if j not in active and failed.get(tuple(j), 0) < 2]
        for gpu in gpus:
            if left and gpu not in running and time.time() - last > START_GAP and free(gpu):
                job = left.pop(0)
                log = root / "logs" / ("_".join(job) + ".log")
                log.parent.mkdir(exist_ok=True)
                env = os.environ | SETTINGS | {"CUDA_VISIBLE_DEVICES": str(gpu)}
                command = [sys.executable, __file__, *job, "--root", str(root)]
                with log.open("a", encoding="utf-8") as handle:
                    process = subprocess.Popen(command, env=env, stdout=handle, stderr=handle)
                last = time.time()
                running[gpu] = (job, process, last)
                say(root, f"start  GPU {gpu} {' '.join(job)}")
        if not running and not left:
            return not jobs()
        time.sleep(5)


def everything(root: Path, gpus: list[int], names: list[str]) -> int:
    say(root, f"training {', '.join(names)} on GPUs {gpus}")
    if not work(root, gpus, lambda: plan(root, names)):
        say(root, "TRAINING HAD FAILURES: the locked tests were not touched")
        return 1
    say(root, "training ended: " + ", ".join(f"{n} {best_rate(root, n):g}" for n in names))
    good = work(root, gpus, lambda: final_plan(root, names))
    say(root, "ALL ENDED" if good else "THE FINAL SCORING HAD FAILURES")
    return 0 if good else 1


def status(root: Path) -> int:
    for path in sorted((root / "runs").glob("*/*/result.json")):
        r = json.loads(path.read_text(encoding="utf-8"))
        print(path.parent.parent.name, path.parent.name, f"held-out {r['held_out']:.1%}",
              f"epoch {r['epoch']}", r["history"][r["epoch"] - 1]["kinds"])  # fmt: skip
    for path in sorted((root / "logs").glob("*.log")):
        if time.time() - path.stat().st_mtime < 300:
            print(path.stem, "|", path.read_text(encoding="utf-8").strip().splitlines()[-1])
    print("\n".join((root / "go.log").read_text(encoding="utf-8").splitlines()[-6:]))
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("action", choices=["all", "train", "final", "status"])
    parser.add_argument("job", nargs="*", help="train MODEL RATE SEED, or final MODEL RUN")
    parser.add_argument("--root", type=Path, default=Path(__file__).resolve().parent)
    parser.add_argument("--gpus", default="4,5,6,7")
    parser.add_argument("--only", nargs="*", choices=list(MODELS), default=list(MODELS))
    args = parser.parse_args()
    if args.action == "train":
        train(args.root, args.job[0], float(args.job[1]), int(args.job[2]))
    elif args.action == "final":
        final(args.root, *args.job)
    elif args.action == "status":
        return status(args.root)
    else:
        return everything(args.root, [int(g) for g in args.gpus.split(",")], args.only)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
