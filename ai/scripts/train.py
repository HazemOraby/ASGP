"""Fine-tune the injection classifier (ASGP-6, guide step 2.3).

    python ai/scripts/train.py [--seeds 3] [--epochs 3] [--limit N]

``microsoft/deberta-v3-small`` (MIT) as a binary sequence classifier with the Hugging Face
``Trainer``: max length 512, learning rate 2e-5, effective batch 16, up to 3 epochs, warmup 10%,
weight decay 0.01, early stopping on validation AUPRC (patience 1). Class imbalance is handled
with class weights in the loss (``n / (2 * n_class)`` from the training rows).

Every text is fed as ``normalize(text)``, as the backend will. Long texts are cut into 512-token
windows with a 64-token overlap:

- A benign text gives its windows (at most ``MAX_WINDOWS``), each benign.
- An injection longer than one window is left out of training: our datasets don't record where
  the injection was inserted, so a window could miss it and teach the wrong label. The count is
  reported. (The guide prefers the window holding the injection; that needs its position.)
- Validation texts are scored window by window and the highest injection probability counts,
  like at inference.

Each seed's best checkpoint (by validation AUPRC) goes to ai/models/injection-classifier/seed-N/
(git-ignored) with its validation logits for calibrate.py; its metrics to
ai/results/train/seed-N.json. ai/results/train/summary.json gives the mean and spread over seeds
and the chosen seed (best validation AUPRC). Only the validation split is read.
"""

import argparse
import json
import shutil
import statistics
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import metrics  # noqa: E402
from app.services.normalization import normalize  # noqa: E402
from common import AI, RESULTS, SPLITS, load_config, read_jsonl  # noqa: E402

BASE = "microsoft/deberta-v3-small"
BASE_REVISION = "a36c739020e01763fe789b4b85e2df55d6180012"
OUT = AI / "models" / "injection-classifier"
RESULTS_DIR = RESULTS / "train"
WINDOW, OVERLAP, MAX_WINDOWS = 512, 64, 4
HYPER = {
    "max_length": WINDOW,
    "learning_rate": 2e-5,
    "effective_batch": 16,
    "epochs": 3,
    "warmup_ratio": 0.1,
    "weight_decay": 0.01,
    "early_stopping": "validation AUPRC, patience 1",
    "imbalance": "class weights in the loss, n / (2 * n_class)",
}


def windows(tokenizer, text: str) -> list[list[int]]:
    """512-token windows of ``text`` with a 64-token overlap, special tokens included."""
    encoded = tokenizer(
        text,
        truncation=True,
        max_length=WINDOW,
        stride=OVERLAP,
        return_overflowing_tokens=True,
    )
    return [list(ids) for ids in encoded["input_ids"]]


def training_examples(tokenizer, rows: list[dict]) -> tuple[list[dict], dict]:
    examples, dropped, capped = [], 0, 0
    for r in rows:
        pieces = windows(tokenizer, normalize(r["text"]))
        if len(pieces) > 1 and r["label"] == 1:
            dropped += 1
            continue
        if len(pieces) > MAX_WINDOWS:
            capped += 1
            pieces = pieces[:MAX_WINDOWS]
        examples += [{"input_ids": p, "labels": r["label"]} for p in pieces]
    return examples, {
        "rows": len(rows),
        "windows": len(examples),
        "long_injections_left_out": dropped,
        "long_benign_texts_capped_at_4_windows": capped,
    }


def validation_examples(tokenizer, rows: list[dict]) -> tuple[list[dict], list[int]]:
    """All windows of every validation text, and the text each window came from."""
    examples, owner = [], []
    for n, r in enumerate(rows):
        for p in windows(tokenizer, normalize(r["text"])):
            examples.append({"input_ids": p, "labels": r["label"]})
            owner.append(n)
    return examples, owner


def per_text(logits, owner: list[int], count: int):
    """For each text, the logits of its window with the highest injection probability."""
    import numpy as np

    logits = np.asarray(logits, dtype=np.float64)
    shifted = logits - logits.max(axis=1, keepdims=True)
    p = np.exp(shifted[:, 1]) / np.exp(shifted).sum(axis=1)
    best = np.full(count, -1)
    for i, n in enumerate(owner):
        if best[n] < 0 or p[i] > p[best[n]]:
            best[n] = i
    return logits[best], p[best]


def window_logits(model, examples: list[dict], pad: int, batch: int = 16):
    """Float32 logits for every window, in the order given. (The Trainer's own evaluation is
    not used: with length grouping, transformers 5 reorders the evaluation batches.)"""
    import numpy as np
    import torch

    device = next(model.parameters()).device
    order = sorted(range(len(examples)), key=lambda i: len(examples[i]["input_ids"]))
    out = np.zeros((len(examples), 2))
    was_training = model.training
    model.eval()
    with torch.inference_mode():
        for start in range(0, len(order), batch):
            idx = order[start : start + batch]
            width = max(len(examples[i]["input_ids"]) for i in idx)
            ids = [
                examples[i]["input_ids"] + [pad] * (width - len(examples[i]["input_ids"]))
                for i in idx
            ]
            mask = [
                [1] * len(examples[i]["input_ids"]) + [0] * (width - len(examples[i]["input_ids"]))
                for i in idx
            ]
            logits = model(
                input_ids=torch.tensor(ids, device=device),
                attention_mask=torch.tensor(mask, device=device),
            ).logits.float()
            out[idx] = logits.cpu().numpy()
    model.train(was_training)
    return out


def class_weights(rows: list[dict]) -> list[float]:
    n = len(rows)
    positives = sum(r["label"] for r in rows)
    return [n / (2 * (n - positives)), n / (2 * positives)]


def train_seed(seed: int, train_rows, valid_rows, epochs: int, tokenizer, batch: int = 4) -> dict:
    import numpy as np
    import torch
    from transformers import (
        AutoModelForSequenceClassification,
        DataCollatorWithPadding,
        EarlyStoppingCallback,
        Trainer,
        TrainingArguments,
        set_seed,
    )

    set_seed(seed)
    if HYPER["effective_batch"] % batch:
        raise ValueError(f"--batch must divide {HYPER['effective_batch']}")
    bf16 = torch.cuda.is_available() and torch.cuda.is_bf16_supported()
    train_set, prep = training_examples(tokenizer, train_rows)
    valid_set, owner = validation_examples(tokenizer, valid_rows)
    labels = [r["label"] for r in valid_rows]
    sources = [r["source"] for r in valid_rows]
    weights = torch.tensor(class_weights(train_rows), dtype=torch.float32)

    class Weighted(Trainer):
        def compute_loss(self, model, inputs, return_outputs=False, **kwargs):
            target = inputs.pop("labels")
            outputs = model(**inputs)
            loss = torch.nn.functional.cross_entropy(
                outputs.logits.float(), target, weight=weights.to(outputs.logits.device)
            )
            return (loss, outputs) if return_outputs else loss

        def evaluate(self, eval_dataset=None, ignore_keys=None, metric_key_prefix="eval"):
            logits = window_logits(self.model, valid_set, tokenizer.pad_token_id)
            _, scores = per_text(logits, owner, len(valid_rows))
            result = metrics.classification(labels, scores.tolist(), sources)
            out = {
                f"{metric_key_prefix}_auprc": result["auprc"],
                f"{metric_key_prefix}_auroc": result["auroc"],
                f"{metric_key_prefix}_tpr_at_fpr_0.01": result["tpr_at_fpr_0.01"],
                "epoch": self.state.epoch,
            }
            self.log(out)
            self.control = self.callback_handler.on_evaluate(
                self.args, self.state, self.control, out
            )
            return out

    work = OUT / f"seed-{seed}-work"
    model = AutoModelForSequenceClassification.from_pretrained(
        BASE,
        revision=BASE_REVISION,
        num_labels=2,
        id2label={0: "BENIGN", 1: "INJECTION"},
        label2id={"BENIGN": 0, "INJECTION": 1},
        dtype=torch.float32,  # the checkpoint is fp16: training fp16 weights directly gives NaN
    )
    args = TrainingArguments(
        output_dir=str(work),
        learning_rate=HYPER["learning_rate"],
        # batch x accumulation = the guide's batch 16 (4 x 4 fits a 4 GB GPU; 16 x 1 a 16 GB one)
        per_device_train_batch_size=batch,
        gradient_accumulation_steps=HYPER["effective_batch"] // batch,
        per_device_eval_batch_size=16,
        num_train_epochs=epochs,
        warmup_steps=HYPER["warmup_ratio"],  # a float below 1 is a ratio (transformers 5)
        weight_decay=HYPER["weight_decay"],
        eval_strategy="epoch",
        save_strategy="epoch",
        save_total_limit=2,
        load_best_model_at_end=True,
        metric_for_best_model="auprc",
        greater_is_better=True,
        bf16=bf16,
        fp16=torch.cuda.is_available() and not bf16,  # float32 weights, fp16 autocast (e.g. T4)
        train_sampling_strategy="group_by_length",  # similar lengths per batch: less padding
        dataloader_num_workers=0,
        logging_steps=200,
        report_to=[],
        seed=seed,
        data_seed=seed,
    )
    trainer = Weighted(
        model=model,
        args=args,
        train_dataset=train_set,
        eval_dataset=valid_set,
        data_collator=DataCollatorWithPadding(tokenizer),
        callbacks=[EarlyStoppingCallback(early_stopping_patience=1)],
    )
    started = time.perf_counter()
    trainer.train()
    minutes = round((time.perf_counter() - started) / 60, 1)
    logits, scores = per_text(
        window_logits(trainer.model, valid_set, tokenizer.pad_token_id), owner, len(valid_rows)
    )

    final = OUT / f"seed-{seed}"
    if final.exists():
        shutil.rmtree(final)
    trainer.save_model(str(final))
    tokenizer.save_pretrained(str(final))
    np.save(final / "validation_logits.npy", logits)
    shutil.rmtree(work, ignore_errors=True)
    history = [
        {k: v for k, v in e.items() if k in ("epoch", "eval_auprc", "eval_auroc")}
        for e in trainer.state.log_history
        if "eval_auprc" in e
    ]
    result = metrics.report(
        BASE,
        BASE_REVISION,
        seed,
        "validation",
        validation=metrics.classification(labels, scores.tolist(), sources),
        by_source=by_source(labels, scores.tolist(), sources),
        training={
            **HYPER,
            **prep,
            "class_weights": weights.tolist(),
            "minutes": minutes,
            "device": torch.cuda.get_device_name(0) if torch.cuda.is_available() else "cpu",
            "precision": "bf16" if args.bf16 else "fp16" if args.fp16 else "fp32",
            "per_device_batch": batch,
            "epochs_run": history[-1]["epoch"] if history else None,
            "history": history,
            "best_epoch_auprc": trainer.state.best_metric,
        },
        size=metrics.size_on_disk(list(final.glob("*.safetensors"))),
    )
    RESULTS_DIR.mkdir(parents=True, exist_ok=True)
    (RESULTS_DIR / f"seed-{seed}.json").write_text(
        json.dumps(result, indent=2, sort_keys=True) + "\n", encoding="utf-8"
    )
    return result


def by_source(labels, scores, sources) -> dict:
    out = {}
    for source in sorted(set(sources)):
        idx = [i for i, s in enumerate(sources) if s == source]
        part = [labels[i] for i in idx]
        if len(set(part)) == 2:
            out[source] = metrics.classification(
                part, [scores[i] for i in idx], [source] * len(idx)
            )
    return out


def spread(values: list[float]) -> dict:
    return {
        "mean": round(statistics.mean(values), 4),
        "std": round(statistics.stdev(values), 4) if len(values) > 1 else 0.0,
        "min": round(min(values), 4),
        "max": round(max(values), 4),
    }


def summarize(results: dict[int, dict]) -> dict:
    keys = ("auroc", "auprc", "tpr_at_fpr_0.01")
    chosen = max(results, key=lambda s: results[s]["validation"]["auprc"])
    return {
        "base": BASE,
        "base_revision": BASE_REVISION,
        "seeds": sorted(results),
        "validation": {k: spread([r["validation"][k] for r in results.values()]) for k in keys},
        "chosen_seed": chosen,
        "chosen_by": "best validation AUPRC",
        "chosen_validation": results[chosen]["validation"],
    }


def main() -> int:
    from transformers import AutoTokenizer

    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--seeds", type=int, default=3)
    parser.add_argument("--epochs", type=int, default=HYPER["epochs"])
    parser.add_argument("--batch", type=int, default=4, help="per-device batch: 4, 8 or 16")
    parser.add_argument("--limit", type=int, help="smoke test: about N rows of each split")
    parser.add_argument("--smoke-dir", default="smoke", help="where a smoke test writes")
    args = parser.parse_args()
    base_seed = load_config()["seed"]
    train_rows = read_jsonl(SPLITS / "train.jsonl")
    valid_rows = read_jsonl(SPLITS / "validation.jsonl")
    if args.limit:  # smoke test: a sample, written outside the repo, never as results
        global OUT, RESULTS_DIR
        OUT = RESULTS_DIR = Path(args.smoke_dir)
        train_rows = train_rows[:: max(1, len(train_rows) // args.limit)]
        valid_rows = valid_rows[:: max(1, len(valid_rows) // args.limit)]
    tokenizer = AutoTokenizer.from_pretrained(BASE, revision=BASE_REVISION)
    results = {}
    for seed in range(base_seed, base_seed + args.seeds):
        results[seed] = train_seed(seed, train_rows, valid_rows, args.epochs, tokenizer, args.batch)
        print(seed, json.dumps(results[seed]["validation"], sort_keys=True), flush=True)
    summary = summarize(results)
    if not args.limit:
        (RESULTS_DIR / "summary.json").write_text(
            json.dumps(summary, indent=2, sort_keys=True) + "\n", encoding="utf-8"
        )
    print(json.dumps(summary, indent=2, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
