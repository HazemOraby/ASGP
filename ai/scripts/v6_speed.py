"""How long do the classifiers of v6's final table need on a laptop CPU? (ASGP-6)

    python ai/scripts/v6_speed.py                          # -> ai/results/v6/speed.json

One text at a time, 32-bit PyTorch, for a short text, a window of 512 tokens (what training and
DeBERTa use) and one of 2,048 (what the makers of Wolf Defender and Horizon-Labs recommend). The
models take turns, so a moment in which the laptop is busy slows all of them and not one.

Speed depends on a model's shape and not on its learned numbers, so the models are built from their
settings with random weights and a short vocabulary: nothing is downloaded and all fit in memory.
Models of the same shape are measured once.
A fine-tuned model is as fast as its ready-made version, and v4 is as fast as DeBERTa-v3-small. An
exported (ONNX) model can be faster or slower: these numbers compare models.
"""

import json
import platform
import statistics
import sys
import time
from datetime import UTC, datetime
from pathlib import Path
from unittest import mock

import torch  # before v5_worker, which limits a program that has no torch yet to one thread

sys.path.insert(0, str(Path(__file__).resolve().parent))
from build_v5 import RESULTS, write_json  # noqa: E402
from common import AI  # noqa: E402
from v5_worker import read_positions  # noqa: E402

CALLS = {32: 15, 512: 7, 2048: 3}  # tokens -> measured calls
VOCABULARY = 20_000
SHAPES = {  # one folder with settings -> the models of the comparison with this shape
    "microsoft--deberta-v3-small": ["asgp-v4", "deberta-v3-small"],
    "microsoft--deberta-v3-base": ["deberta-v3-base"],
    "bastionsoft--binary-bastion-prompt-protection-deberta-v3-xsmall-v1": ["bastion-70m"],
    "patronus-studio--wolf-defender-prompt-injection": [
        "wolf-defender-base",
        "horizon-labs-base",
        "drumshadow-modernbert",
    ],
    "patronus-studio--wolf-defender-prompt-injection-small": [
        "wolf-defender-small",
        "horizon-labs-small",
    ],
    "patronus-studio--wolf-defender-prompt-injection-edge": ["wolf-defender-edge"],
}


def build(folder: Path):
    from transformers import AutoConfig, AutoModelForSequenceClassification, PreTrainedModel

    settings = AutoConfig.from_pretrained(folder)
    if hasattr(settings, "reference_compile"):
        settings.reference_compile = False
    read_positions(settings, json.loads((folder / "config.json").read_text(encoding="utf-8")))
    settings.vocab_size = VOCABULARY
    for name in ("pad", "bos", "eos", "cls", "sep"):
        if (getattr(settings, f"{name}_token_id", None) or 0) >= VOCABULARY:
            setattr(settings, f"{name}_token_id", 0)
    # torch's own random numbers do; the library's take minutes for the ModernBERT models.
    with mock.patch.object(PreTrainedModel, "init_weights", lambda self: None):
        return AutoModelForSequenceClassification.from_config(settings, dtype=torch.float32).eval()


def measure(models: dict) -> dict:
    found: dict[str, dict] = {name: {} for name in models}
    for tokens, calls in CALLS.items():
        able = {n: m for n, m in models.items() if m.config.max_position_embeddings >= tokens}
        times: dict[str, list] = {name: [] for name in able}
        for turn in range(calls + 1):  # the first turn warms up
            ids = torch.randint(1000, VOCABULARY, (1, tokens))
            for name, model in able.items():
                start = time.perf_counter()
                with torch.inference_mode():
                    model(input_ids=ids, attention_mask=torch.ones_like(ids))
                if turn:
                    times[name].append(1000 * (time.perf_counter() - start))
        for name, values in times.items():
            found[name][str(tokens)] = {
                "median_ms": round(statistics.median(values), 1),
                "min_ms": round(min(values), 1),
                "max_ms": round(max(values), 1),
            }
            print(tokens, "tokens", name, found[name][str(tokens)], flush=True)
    return found


def main() -> int:
    result = {
        "calls": {str(k): v for k, v in CALLS.items()},
        "machine": platform.processor(),
        "threads": torch.get_num_threads(),
        "measured_at": datetime.now(UTC).isoformat(timespec="seconds"),
    }
    found = measure({folder: build(AI / "models" / folder) for folder in SHAPES})
    result["models"] = {name: found[folder] for folder, names in SHAPES.items() for name in names}
    write_json(RESULTS / "v6" / "speed.json", result)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
