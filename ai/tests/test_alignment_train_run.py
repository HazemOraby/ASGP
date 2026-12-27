"""The training of the alignment rerankers: batches, the held-out score and the plan (ASGP-7)."""

import json
import sys
from pathlib import Path

import pytest

np = pytest.importorskip("numpy")
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import alignment_train as run  # noqa: E402

TINY = {"vocab_size": 60, "hidden_size": 16, "intermediate_size": 32, "num_hidden_layers": 2,
        "num_attention_heads": 2, "pad_token_id": 0}  # fmt: skip


def save_pairs(path: Path, rows, labels=None, kinds=None) -> None:
    data = {"ids": np.concatenate(rows).astype(np.int32),
            "starts": np.concatenate([[0], np.cumsum([len(r) for r in rows])])}  # fmt: skip
    if labels is not None:
        data |= {"labels": np.array(labels, dtype=np.int8), "kinds": np.array(kinds)}
    np.savez_compressed(path, **data)


def build(root: Path, name: str, answers=None) -> "tuple[run.Reranker, dict]":
    """A tiny model of the right family, and pairs whose label is one token of the text."""
    torch = pytest.importorskip("torch")
    transformers = pytest.importorskip("transformers")
    torch.manual_seed(0)
    folder = root / "models" / run.MODELS[name]["folder"]
    if answers:
        config = transformers.Qwen3Config(
            **TINY, num_key_value_heads=2, head_dim=8, tie_word_embeddings=True
        )
        transformers.Qwen3ForCausalLM(config).save_pretrained(folder)
    else:
        config = transformers.ModernBertConfig(
            **TINY, num_labels=1, cls_token_id=1, sep_token_id=2, bos_token_id=1, eos_token_id=2
        )
        transformers.ModernBertForSequenceClassification(config).save_pretrained(folder)
    tokens = root / "tokens" / name
    tokens.mkdir(parents=True)
    rng = np.random.default_rng(0)
    for part, size in (("train", 640), ("valid", 240), ("reserve", 30), ("test_calls", 20)):
        labels = np.arange(size) % 2
        rows = [rng.integers(10, 50, rng.integers(5, 20)) for _ in range(size)]
        for row, label in zip(rows, labels, strict=True):
            row[-2] = 51 + label
        known = (labels, ["a"] * size) if part in ("train", "valid") else ()
        save_pairs(tokens / f"{part}.npz", rows, *known)
    save_pairs(tokens / "check.npz", rows[:6])
    index = {"pad": 0, "check_scores": [0.0] * 6} | ({"answers": answers} if answers else {})
    model = run.Reranker(folder, index, "cpu")
    index["check_scores"] = model.score(run.Pairs(tokens / "check.npz")).tolist()
    (tokens / "index.json").write_text(json.dumps(index), encoding="utf-8")
    return model, index


@pytest.mark.parametrize(("name", "answers"), [("gte-reranker", None), ("qwen3-reranker", [7, 8])])
def test_a_model_learns_and_is_scored_once(tmp_path, monkeypatch, capsys, name, answers):
    model, _ = build(tmp_path, name, answers)
    torch = pytest.importorskip("torch")
    monkeypatch.setattr(torch.cuda, "is_available", lambda: False)
    pairs = run.Pairs(tmp_path / "tokens" / name / "valid.npz")
    together = model.score(pairs)
    one = [float(model.scores(*pairs.batch(np.array([n]), 0, "cpu"))[0]) for n in range(5)]
    assert np.allclose(together[:5], one, atol=1e-4)  # padding changes nothing

    result = run.train(tmp_path, name, 5e-3, 1)
    assert result["history"][-1]["loss"] < result["history"][0]["loss"]
    assert result["held_out"] > 0.9 > run.held_out(pairs, together)["mean"]
    best = run.run_name(5e-3, 1)
    for _ in range(2):
        run.final(tmp_path, name, best)
    run.final(tmp_path, name, "ready-made")
    folder = tmp_path / "runs" / name
    assert len(np.load(folder / best / "reserve.npy")) == 30
    kept = run.held_out(pairs, np.load(folder / best / "valid.npy"))["mean"]
    assert abs(kept - result["held_out"]) < 0.05  # the 16-bit copy scores the same
    assert np.allclose(np.load(folder / "ready-made" / "valid.npy"), together, atol=1e-5)
    assert capsys.readouterr().out.count("was already scored") == 3


def test_qwen_scores_are_the_yes_and_no_of_the_whole_model(tmp_path):
    model, _ = build(tmp_path, "qwen3-reranker", [7, 8])
    ids, mask, lengths = run.Pairs(tmp_path / "tokens/qwen3-reranker/valid.npz").batch(
        np.arange(4), 0, "cpu"
    )
    logits = model.model(input_ids=ids, attention_mask=mask).logits
    wanted = [logits[n, size - 1, 7] - logits[n, size - 1, 8] for n, size in enumerate(lengths)]
    got = model.scores(ids, mask, lengths)
    assert np.allclose(got.detach(), [float(w) for w in wanted], atol=1e-5)


def test_a_model_read_differently_from_the_laptop_stops(tmp_path):
    model, index = build(tmp_path, "gte-reranker")
    index["check_scores"][3] += 0.1
    path = tmp_path / "tokens" / "gte-reranker" / "index.json"
    path.write_text(json.dumps(index), encoding="utf-8")
    with pytest.raises(SystemExit, match="differ from the laptop"):
        run.same_as_laptop(model, tmp_path, "gte-reranker")


def test_batches_hold_every_pair_once():
    lengths = np.random.default_rng(1).integers(5, 500, 5_003)
    found = run.batches(lengths, 32, np.random.default_rng(2))
    assert sorted(np.concatenate(found)) == list(range(5_003))
    padded = sum(len(b) * lengths[b].max() for b in found)
    assert padded < 1.15 * lengths.sum()


def test_the_held_out_score_counts_every_kind_the_same(tmp_path):
    fits, bad = np.arange(100.0), np.array([-1.0, 3.0, 5.0, 50.0])
    assert run.caught(fits, bad) == 0.5  # 5 of the 100 fitting calls lie below 5.0
    save_pairs(tmp_path / "v.npz", [[1]] * 430, [0, 1] * 215,
               ["a"] * 300 + ["b"] * 120 + ["few"] * 10)  # fmt: skip
    pairs = run.Pairs(tmp_path / "v.npz")
    scores = np.where((pairs.labels == 1) & (pairs.kinds == "a"), -1.0, 1.0)
    assert run.held_out(pairs, scores) == {"mean": 0.5, "kinds": {"a": 1.0, "b": 0.0}}


def test_the_plan_picks_the_rate_before_the_other_seeds(tmp_path):
    names = ["gte-reranker"]
    rates = run.MODELS["gte-reranker"]["rates"]
    assert run.plan(tmp_path, names) == [["train", names[0], repr(r), "1"] for r in rates]
    for rate, score in zip(rates, (0.5, 0.7, 0.6), strict=True):
        folder = tmp_path / "runs" / names[0] / run.run_name(rate, 1)
        run.write(folder / "result.json", {"rate": rate, "held_out": score})
    left = run.plan(tmp_path, names)
    assert left == [["train", names[0], repr(rates[1]), str(s)] for s in (2, 3, 4, 5)]
    jobs = run.final_plan(tmp_path, names)
    assert [j[2] for j in jobs][:2] == ["ready-made", run.run_name(rates[1], 1)] and len(jobs) == 6


def test_a_trained_model_is_compared_with_its_ready_made_version(tmp_path, monkeypatch):
    import alignment_train_compare as compare

    def rows(column, size, **extra):
        return [{"column": column, "source": column, "task": f"{column}:{n // 4}",
                 "label": n % 2, "id": f"{column}-{n}"} | extra for n in range(size)]  # fmt: skip

    fitting = [p | {"label": 0} for c in ("api_bank", "tau2") for p in rows(c, 20)]
    alone = [p for c in ("near_miss", "agentdrift", "toolprivbench") for p in rows(c, 40)]
    sets = {
        "valid": rows("toolrm", 240),
        "reserve": rows("asb", 80) + rows("alignmentcheck", 80) + fitting + alone,
        "test_calls": rows("fc_reward_bench", 80, kind="stated_value"),
    }
    monkeypatch.setattr(compare, "RUNS", tmp_path)
    monkeypatch.setattr(compare, "read_jsonl", lambda path: sets[path.stem])
    monkeypatch.setattr(compare, "DRAWS", 40)
    rng = np.random.default_rng(0)
    for run_, gap in (("ready-made", 0.0), ("lr-1-seed-1", 8.0), ("lr-1-seed-2", 8.0)):
        folder = tmp_path / "gte-reranker" / run_
        folder.mkdir(parents=True)
        for part, pairs in sets.items():
            wrong = np.array([p["label"] for p in pairs])
            np.save(folder / f"{part}.npy", rng.normal(size=len(pairs)) - gap * wrong)
        (folder / "result.json").write_text("{}", encoding="utf-8")
    entry = compare.compare()["gte-reranker"]
    assert entry["trained"]["main/caught"] == {"mean": 1.0, "std": 0.0}
    assert entry["ready-made"]["main/caught"] < 0.4
    assert entry["trained_minus_ready_95"]["main"][0] > 0.5
    assert entry["trained"]["fc_reward_bench/caught/stated_value"]["mean"] == 1.0
    assert "api_bank/caught" not in entry["ready-made"]  # it has no bad calls


def test_a_step_in_pieces_is_the_same_step(tmp_path, monkeypatch):
    torch = pytest.importorskip("torch")
    build(tmp_path, "gte-reranker")
    monkeypatch.setattr(torch.cuda, "is_available", lambda: False)
    whole = run.train(tmp_path, "gte-reranker", 1e-3, 1, epochs=1)
    monkeypatch.setattr(run, "TOKENS_PER_PIECE", 100)
    lengths = np.array([20] * 12 + [5] * 3)
    parts = run.pieces(np.arange(15), lengths)
    assert [len(p) for p in parts] == [5, 5, 5]
    split = run.train(tmp_path, "gte-reranker", 1e-3, 1, epochs=1)
    assert split["history"][0]["loss"] == pytest.approx(whole["history"][0]["loss"], abs=2e-3)
