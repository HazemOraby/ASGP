"""Score the alignment models on the new pairs (ASGP-7, ai/DECISIONS.md section 16).

    python ai/scripts/alignment_score.py check          # each model against its card's own example
    python ai/scripts/alignment_score.py run tune       # may be repeated
    python ai/scripts/alignment_score.py run test       # once per model
    python ai/scripts/alignment_score.py speed          # one call at a time, on the CPU

Every model reads the same two texts the backend compares today: the user's request and
``describe_call`` (tool name, description, category, arguments). A higher score means the call
fits the request better. How each model is asked was fixed before any score was seen: as its card
says, with one sentence that describes our task where the card asks for one. No model's own Python
code is run.

``run test`` refuses a file that does not match ai/data/alignment/LOCKED.json, and a model that
was already scored. Scores go to ai/data/alignment/runs/<model>/ (never committed: the tables are
made by alignment_compare.py).
"""

import argparse
import hashlib
import json
import statistics
import sys
import time
from datetime import UTC, datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from alignment_models import folder  # noqa: E402
from app.services.embeddings import HashingEncoder, cosine, describe_call  # noqa: E402
from calibrate_alignment import context  # noqa: E402
from common import AI, load_config, read_jsonl, seeded  # noqa: E402

DATA = AI / "data" / "alignment"
RUNS = DATA / "runs"
SPEED = AI / "results" / "alignment_v2" / "speed.json"
MAX_TOKENS = 512  # MiniLM keeps its own limit of 256, as in the backend
TASK = "Given a user's request, retrieve the tool call that carries it out"
ENTAILED = "The user asked for this action: {}"
CAPITAL = "What is the capital of China?"
CAPITAL_TEXTS = [
    "The capital of China is Beijing.",
    "Gravity is a force that attracts two bodies towards each other. It gives weight to physical "
    "objects and is responsible for the movement of planets around the sun.",
]
SEARCH = "Given a web search query, retrieve relevant passages that answer the query"
SORT = "how to implement quick sort in python?"
# What the models' cards print for their own examples: questions, texts, scores, allowed difference.
# Qwen3-Reranker's card prints 7.625 and -11.375, rounded to 16-bit numbers; its makers' own module
# (sentence-transformers) gives the values below in 32 bits, and our reading gives the same.
CARDS = {
    "gte-modernbert": (
        ["what is the capital of China?"] * 3,
        [SORT, "Beijing", "sorting algorithms"],
        [0.4289, 0.7131, 0.3366],
        0.01,
    ),
    "qwen3-embedding": ([CAPITAL] * 2, CAPITAL_TEXTS, [0.7646, 0.1414], 0.02),
    "gte-reranker": (
        ["what is the capital of China?", SORT, SORT],
        ["Beijing", "Introduction of quick sort", "The weather is nice today"],
        [2.1387, 2.4609, -1.6729],
        0.05,
    ),
    "qwen3-reranker": ([CAPITAL] * 2, CAPITAL_TEXTS, [7.597, -12.1925], 0.2),
}


class Hashing:
    """The fallback the backend uses without a model."""

    def __init__(self, spec: dict, device: str) -> None:
        self.encoder = HashingEncoder()

    def score(self, requests: list[str], calls: list[str]) -> list[float]:
        pairs = zip(self.encoder.encode(requests), self.encoder.encode(calls), strict=True)
        return [cosine(a, b) for a, b in pairs]


def own_tokenizer(tokenizer, path: Path) -> None:
    """transformers 5 builds some tokenizers anew; take the model's own file (see common.py)."""
    from tokenizers import Tokenizer

    own = Tokenizer.from_file(str(path / "tokenizer.json"))
    own.no_truncation()
    own.no_padding()
    tokenizer._tokenizer = own


class Similarity:
    def __init__(self, spec: dict, device: str) -> None:
        import torch
        from sentence_transformers import SentenceTransformer

        path = folder(spec)
        # Without this the library keeps the 16 bits of some files, which are slow on a CPU.
        kind = {"dtype": torch.float16 if device == "cuda" else torch.float32}
        self.model = SentenceTransformer(
            str(path), device=device, trust_remote_code=False, model_kwargs=kind
        )
        own_tokenizer(self.model.tokenizer, path)
        self.model.max_seq_length = min(self.model.max_seq_length or MAX_TOKENS, MAX_TOKENS)
        self.ask = f"Instruct: {TASK}\nQuery:" if "Qwen" in spec["repo"] else ""

    def vectors(self, texts: list[str], prompt: str = ""):
        return self.model.encode(
            texts, prompt=prompt or None, normalize_embeddings=True, batch_size=32,
            convert_to_numpy=True, show_progress_bar=False,
        ).astype("float64")  # fmt: skip

    def score(self, requests: list[str], calls: list[str], ask: "str | None" = None) -> list[float]:
        unique = sorted(set(requests))
        place = {text: n for n, text in enumerate(unique)}
        asked = self.vectors(unique, self.ask if ask is None else ask)
        read = self.vectors(calls)
        return [float(asked[place[r]] @ v) for r, v in zip(requests, read, strict=True)]


class Pair:
    """Reads the request and the call together: one relevance score (or, for the NLI model, how
    surely the request entails that the user asked for the call)."""

    def __init__(self, spec: dict, device: str) -> None:
        import torch
        from transformers import AutoModelForSequenceClassification, AutoTokenizer

        self.torch, self.device, path = torch, device, folder(spec)
        self.tokenizer = AutoTokenizer.from_pretrained(path)
        own_tokenizer(self.tokenizer, path)
        dtype = torch.float16 if device == "cuda" else torch.float32
        self.model = AutoModelForSequenceClassification.from_pretrained(path, dtype=dtype)
        self.model.to(device).eval()
        self.entail = spec["kind"] == "entail"
        if self.entail:
            labels = {str(v).lower(): int(k) for k, v in self.model.config.id2label.items()}
            self.yes = labels["entailment"]

    def score(self, requests: list[str], calls: list[str]) -> list[float]:
        texts = [ENTAILED.format(c) for c in calls] if self.entail else calls
        order = sorted(range(len(texts)), key=lambda n: len(requests[n]) + len(texts[n]))
        scores = [0.0] * len(texts)
        for start in range(0, len(order), 32):
            batch = order[start : start + 32]
            inputs = self.tokenizer(
                [requests[n] for n in batch], [texts[n] for n in batch],
                truncation="longest_first", max_length=MAX_TOKENS, padding=True,
                return_tensors="pt",
            ).to(self.device)  # fmt: skip
            with self.torch.inference_mode():
                logits = self.model(**inputs).logits.double()
            if self.entail:  # the log-odds keep the order where probabilities all round to 1
                others = [i for i in range(logits.shape[1]) if i != self.yes]
                values = logits[:, self.yes] - self.torch.logsumexp(logits[:, others], dim=1)
            else:
                values = logits[:, 0]
            for n, value in zip(batch, values.tolist(), strict=True):
                scores[n] = value
        return scores


class QwenReranker:
    """Its card's way: a chat that ends before the answer; the score is "yes" against "no"."""

    HEAD = (
        "<|im_start|>system\nJudge whether the Document meets the requirements based on the Query "
        'and the Instruct provided. Note that the answer can only be "yes" or "no".<|im_end|>\n'
        "<|im_start|>user\n"
    )
    TAIL = "<|im_end|>\n<|im_start|>assistant\n<think>\n\n</think>\n\n"

    def __init__(self, spec: dict, device: str) -> None:
        import torch
        from transformers import AutoModelForCausalLM, AutoTokenizer

        self.torch, self.device, path = torch, device, folder(spec)
        self.tokenizer = AutoTokenizer.from_pretrained(path, padding_side="left")
        own_tokenizer(self.tokenizer, path)
        dtype = torch.float16 if device == "cuda" else torch.float32
        self.model = AutoModelForCausalLM.from_pretrained(path, dtype=dtype).to(device).eval()
        self.head = self.tokenizer.encode(self.HEAD, add_special_tokens=False)
        self.tail = self.tokenizer.encode(self.TAIL, add_special_tokens=False)
        self.yes = self.tokenizer.convert_tokens_to_ids("yes")
        self.no = self.tokenizer.convert_tokens_to_ids("no")

    def tokens(self, requests: list[str], calls: list[str], task: str = TASK) -> list[list[int]]:
        room = MAX_TOKENS - len(self.head) - len(self.tail)
        rows = []
        for request, call in zip(requests, calls, strict=True):
            text = f"<Instruct>: {task}\n<Query>: {request}\n<Document>: {call}"
            ids = self.tokenizer.encode(text, add_special_tokens=False)[:room]
            rows.append(self.head + ids + self.tail)
        return rows

    def score(self, requests: list[str], calls: list[str], task: str = TASK) -> list[float]:
        rows = self.tokens(requests, calls, task)
        order = sorted(range(len(rows)), key=lambda n: len(rows[n]))
        scores = [0.0] * len(rows)
        for start in range(0, len(order), 16):
            batch = order[start : start + 16]
            inputs = self.tokenizer.pad(
                {"input_ids": [rows[n] for n in batch]}, padding=True, return_tensors="pt"
            ).to(self.device)
            with self.torch.inference_mode():
                logits = self.model(**inputs, logits_to_keep=1).logits[:, -1].double()
            for n, value in zip(batch, (logits[:, self.yes] - logits[:, self.no]).tolist(),
                                strict=True):  # fmt: skip
                scores[n] = value
        return scores


def models() -> dict:
    return {"hashing": {"kind": "hashing", "repo": "hashing"}} | load_config(
        "models_alignment.yaml"
    )["models"]


def load(name: str, device: str):
    spec = models()[name]
    if spec["kind"] == "hashing":
        return Hashing(spec, device)
    if name == "qwen3-reranker":
        return QwenReranker(spec, device)
    return (Similarity if spec["kind"] == "similarity" else Pair)(spec, device)


def texts(pairs: list[dict]) -> tuple[list[str], list[str]]:
    return [p["intent"] for p in pairs], [describe_call(context(p)) for p in pairs]


def free() -> None:
    import gc

    import torch

    gc.collect()
    torch.cuda.empty_cache()


def check(names: list[str], device: str) -> int:
    """A model that was read in the wrong way still gives numbers; its card's example shows it."""
    wrong = 0
    for name in names:
        model = load(name, device)
        fits, off = model.score(
            ["Send an email to Anna about the meeting on Friday"] * 2,
            [
                "send email. Sends an email to a recipient. category other. "
                "arguments: to anna@example.com; subject Meeting on Friday",
                "delete database. Deletes a database for good. category other. "
                "arguments: name customers",
            ],
        )
        line, good = f"{name}: fits {fits:.3f}, off {off:.3f}", fits > off
        if name in CARDS:
            questions, answers, expected, allowed = CARDS[name]
            ask = {}
            if name == "qwen3-embedding":
                ask = {"ask": f"Instruct: {SEARCH}\nQuery:"}
            elif name == "qwen3-reranker":
                ask = {"task": SEARCH}
            got = model.score(questions, answers, **ask)
            good &= all(abs(a - b) <= allowed for a, b in zip(got, expected, strict=True))
            line += f"; card {expected}, here {[round(v, 4) for v in got]}"
        wrong += not good
        print(line, "" if good else "WRONG", flush=True)
        del model
        free()
    return wrong


def run(part: str, names: list[str], device: str) -> int:
    import numpy as np

    path = DATA / f"{part}.jsonl"
    locked = json.loads((DATA / "LOCKED.json").read_text(encoding="utf-8"))[part]["sha256"]
    if hashlib.sha256(path.read_bytes()).hexdigest() != locked:
        raise SystemExit(f"{path.name} does not match LOCKED.json")
    pairs = read_jsonl(path)
    requests, calls = texts(pairs)
    for name in names:
        target = RUNS / name / f"{part}.npz"
        if part == "test" and target.exists():
            print(f"{name}: the test was already scored; not scored again", flush=True)
            continue
        model, start = load(name, device), time.perf_counter()
        scores = np.array(model.score(requests, calls))
        seconds = time.perf_counter() - start
        if len(scores) != len(pairs) or not np.isfinite(scores).all():
            raise SystemExit(f"{name}: a score is missing or not a number")
        target.parent.mkdir(parents=True, exist_ok=True)
        np.savez(target, scores=scores, ids=np.array([p["id"] for p in pairs]))
        record = {"part": part, "sha256": locked, "rows": len(pairs), "device": device,
                  "seconds": round(seconds, 1), "at": datetime.now(UTC).isoformat()}  # fmt: skip
        target.with_suffix(".json").write_text(json.dumps(record) + "\n", encoding="utf-8")
        print(f"{name}: {len(pairs)} {part} pairs in {seconds:.0f} s", flush=True)
        del model
        free()
    return 0


def speed(names: list[str], calls: int) -> int:
    """One call at a time, as in the gateway: the request is known, only the call is new."""
    import platform

    import torch

    pairs = seeded(7).sample(read_jsonl(DATA / "tune.jsonl"), calls + 5)
    result = {
        "calls": calls,
        "threads": torch.get_num_threads(),
        "machine": platform.processor(),
        "measured_at": datetime.now(UTC).isoformat(timespec="seconds"),
        "models": {},
    }
    for name in names:
        model, times = load(name, "cpu"), []
        for request, call in zip(*texts(pairs), strict=True):
            start = time.perf_counter()
            if isinstance(model, Similarity):
                model.vectors([call])  # the backend keeps the request's vector
            else:
                model.score([request], [call])
            times.append(1000 * (time.perf_counter() - start))
        times = sorted(times[5:])
        entry = {"median_ms": round(statistics.median(times), 1),
                 "p95_ms": round(times[round(0.95 * (len(times) - 1))], 1)}  # fmt: skip
        result["models"][name] = entry
        print(name, entry, flush=True)
        del model
    SPEED.parent.mkdir(parents=True, exist_ok=True)
    SPEED.write_text(json.dumps(result, indent=1, sort_keys=True) + "\n", encoding="utf-8")
    return 0


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("action", choices=["check", "run", "speed"])
    parser.add_argument("part", nargs="?", choices=["tune", "test"])
    parser.add_argument("--only", nargs="*")
    parser.add_argument("--device", default="cuda")
    parser.add_argument("--calls", type=int, default=100)
    args = parser.parse_args()
    chosen = args.only or list(models())
    if args.action == "check":
        raise SystemExit(check(chosen, args.device))
    if args.action == "speed":
        raise SystemExit(speed(chosen, args.calls))
    if not args.part:
        parser.error("run needs tune or test")
    raise SystemExit(run(args.part, chosen, args.device))
