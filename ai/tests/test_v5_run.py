"""ASGP-6 v5 comparison: the worker's metrics and batches, and the runner's order and limits.

Run with the AI environment (see ai/README.md): $AI -m pytest ai/tests -q
"""

import json
import sys
from pathlib import Path

import numpy as np
import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))

import v5_compare  # noqa: E402
import v5_prepare  # noqa: E402
import v5_run  # noqa: E402
import v5_worker as worker  # noqa: E402
from common import load_config, load_models, load_tokenizer  # noqa: E402

INDEX = {
    "seeds": 2,
    "training": {"learning_rates": [1e-5, 2e-5]},
    "models": {
        "deberta-v3-small": {"group": "fine_tune"},
        "ettin-encoder-68m": {"group": "fine_tune"},
        "horizon-labs-small-fine-tuned": {"group": "fine_tune"},
        "piguard": {"group": "as_released"},
    },
    "splits": {"validation": {"rows": 1}, "locked_x": {"rows": 7}},
}


def finish(root: Path, model: str, name: str, kind: str, tpr: float, lr: float = 1e-5) -> None:
    folder = root / "runs" / model / name
    folder.mkdir(parents=True, exist_ok=True)
    record = {"job": {"kind": kind, "lr": lr}, "development": {"mean_tpr": tpr}}
    (folder / "result.json").write_text(json.dumps(record), encoding="utf-8")


def names(jobs: list[dict], kind: str) -> set[str]:
    return {f"{j['model']}/{j['name']}" for j in jobs if j["kind"] == kind}


# --- the worker ---


def test_average_precision_equals_scikit_learn_with_ties() -> None:
    from sklearn.metrics import average_precision_score

    rng = np.random.default_rng(1)
    for _ in range(20):
        labels = rng.integers(0, 2, 200)
        scores = np.round(rng.normal(size=200) + labels, 1)  # rounded: many equal scores
        expected = average_precision_score(labels, scores)
        assert worker.average_precision(labels, scores) == pytest.approx(expected)


def test_the_development_threshold_flags_at_most_one_percent_and_sets_count_equally() -> None:
    small, large = np.arange(100.0), np.arange(10_000.0) - 20_000
    threshold = worker.balanced_threshold([small, large], 0.01)
    # 1% of the average of two sets is 2 of the 100 rows of the small one.
    assert (small >= threshold).sum() == 2 and (large >= threshold).sum() == 0
    assert threshold == pytest.approx(97.0) and threshold > 97.0
    tied = np.zeros(50)
    assert (tied >= worker.balanced_threshold([tied], 0.01)).sum() == 0


def test_every_window_is_used_once_per_epoch_and_batches_hold_similar_lengths() -> None:
    lengths = np.random.default_rng(2).integers(5, 512, 5003)
    batches = worker.epoch_batches(lengths, 16, np.random.default_rng(3))
    assert sorted(np.concatenate(batches).tolist()) == list(range(5003))
    assert max(len(b) for b in batches) == 16
    padding = sum(lengths[b].max() * len(b) for b in batches) / lengths.sum()
    assert padding < 1.1


def data(label, owner, v4):
    made = worker.Windows.__new__(worker.Windows)
    made.rows = {"label": np.asarray(label), "v4": np.asarray(v4)}
    made.owner = np.asarray(owner)
    return made


def test_training_leaves_out_long_attacks_caps_benign_and_can_use_v4_only() -> None:
    # rows: short attack, long attack (2 windows), long benign (6 windows), short benign from v4
    made = data([1, 1, 0, 0], [0, 1, 1, 2, 2, 2, 2, 2, 2, 3], [True, False, False, True])
    keep, report = worker.training_windows(made, 4, only_v4=False)
    assert keep.tolist() == [0, 3, 4, 5, 6, 9]
    assert report["long_attacks_left_out"] == 1 and report["long_benign_texts_capped"] == 1
    keep, report = worker.training_windows(made, 4, only_v4=True)
    assert keep.tolist() == [0, 9] and report["rows"] == 2 and report["attacks"] == 1


def test_a_text_takes_its_highest_window() -> None:
    logits = np.asarray([[0.0, 1.0], [2.0, -2.0], [0.0, 3.0]])
    assert worker.pool(logits, np.asarray([0, 0, 1]), 2, "max").tolist() == [1.0, 3.0]


def test_the_smooth_maximum_is_wolf_defenders_own_formula() -> None:
    values = np.asarray([[0.3, 1.0], [0.1, 0.9], [2.0, -1.0]])
    top = values.max(axis=0)
    pooled = top + 0.1 * (np.log(np.exp((values - top) / 0.1).sum(axis=0)) - np.log(3))
    result = worker.pool(values, np.zeros(3, int), 1, "smoothmax")
    assert result[0] == pytest.approx(pooled[1] - pooled[0])
    single = worker.pool(values[:1], np.zeros(1, int), 1, "smoothmax")
    assert single[0] == pytest.approx(0.7)


# --- the runner ---


def test_trials_come_first_and_seeds_wait_for_the_best_learning_rate(tmp_path) -> None:
    jobs = v5_run.jobs(tmp_path, INDEX, None)
    assert names(jobs, "score") == {"piguard/as-is"}
    assert len(names(jobs, "tune")) == 6 and not names(jobs, "seed")
    assert min(jobs, key=v5_run.order)["kind"] == "tune"
    finish(tmp_path, "ettin-encoder-68m", "tune-1e-05", "tune", 0.4)
    assert not names(v5_run.jobs(tmp_path, INDEX, None), "seed")
    finish(tmp_path, "ettin-encoder-68m", "tune-2e-05", "tune", 0.6)
    ready = [j for j in v5_run.jobs(tmp_path, INDEX, None) if j["kind"] == "seed"]
    assert [(j["model"], j["name"], j["lr"]) for j in ready] == [
        ("ettin-encoder-68m", "seed-1", 2e-5),
        ("ettin-encoder-68m", "seed-2", 2e-5),
    ]


def finish_all(root: Path) -> None:
    for model, tpr in (
        ("deberta-v3-small", 0.5),
        ("ettin-encoder-68m", 0.6),
        ("horizon-labs-small-fine-tuned", 0.9),
    ):
        for lr in ("1e-05", "2e-05"):
            finish(root, model, f"tune-{lr}", "tune", tpr)
        for seed in (1, 2):
            finish(root, model, f"seed-{seed}", "seed", tpr)


def test_v4s_data_is_used_for_deberta_and_the_best_other_general_model(tmp_path) -> None:
    finish_all(tmp_path)
    found = names(v5_run.jobs(tmp_path, INDEX, None), "v4data")
    assert found == {
        f"{m}/v4data-{s}" for m in ("deberta-v3-small", "ettin-encoder-68m") for s in (1, 2)
    }  # a ready-made detector already knew injections, so it can't show the effect of the data


def test_v6_has_no_runs_on_older_data(tmp_path) -> None:
    finish_all(tmp_path)
    index = INDEX | {"old_data_runs": False}
    assert not names(v5_run.jobs(tmp_path, index, None), "v4data")
    assert len(names(v5_run.jobs(tmp_path, index, None), "seed")) == 6


def test_v6_changes_the_data_and_not_the_recipe() -> None:
    old, new = load_models("v5"), load_models("v6")
    assert all(new[k] == old[k] for k in ("training", "seeds"))
    assert all(spec == old["models"][name] for name, spec in new["models"].items())
    groups = [spec["group"] for spec in new["models"].values()]
    assert groups.count("fine_tune") == 5 and groups.count("simple") == 2
    files = v5_prepare.split_files("v6")
    assert files["train"].parent.name == "v6"
    assert files["dev_v5_known_sources"].parent.name == "v5"
    locked = {n: p for n, p in files.items() if n.startswith("locked_")}
    assert all(p.parent.name == "v6" for p in locked.values())


def test_the_final_run_needs_everything_finished_and_cannot_change_its_list(tmp_path) -> None:
    finish_all(tmp_path)
    only = {"ettin-encoder-68m", "horizon-labs-small-fine-tuned"}
    with pytest.raises(SystemExit, match="not finished"):
        v5_run.final_jobs(tmp_path, INDEX, only)  # the v4data runs are missing
    for seed in (1, 2):
        finish(tmp_path, "ettin-encoder-68m", f"v4data-{seed}", "v4data", 0.5)
    v5_run.lock_final(tmp_path, INDEX, only)
    v5_run.lock_final(tmp_path, INDEX, only)  # finishing an interrupted run is allowed
    marker = json.loads((tmp_path / "runs" / "LOCKED_RUN.json").read_text(encoding="utf-8"))
    assert len(marker["runs"]) == 6 and marker["tests"] == {"locked_x": 7}
    with pytest.raises(SystemExit, match="already used"):
        v5_run.lock_final(tmp_path, INDEX, {"horizon-labs-small-fine-tuned"})


def test_the_final_run_does_not_start_while_a_model_still_has_trials_to_do(tmp_path) -> None:
    finish_all(tmp_path)
    for seed in (1, 2):
        finish(tmp_path, "deberta-v3-small", f"v4data-{seed}", "v4data", 0.5)
    for name in ("tune-1e-05", "seed-1", "seed-2"):  # as if its training had not begun
        (tmp_path / "runs" / "ettin-encoder-68m" / name / "result.json").unlink()
    with pytest.raises(SystemExit, match="ettin-encoder-68m/tune-1e-05 is not finished"):
        v5_run.final_jobs(tmp_path, INDEX, {"deberta-v3-small", "ettin-encoder-68m"})


def test_a_machine_runs_only_the_models_it_has(tmp_path) -> None:
    index = {
        "models": {
            "a": {"folder": "org--a", "family": "x"},
            "b": {"folder": "org--b", "family": "x"},
            "a as released": {"folder": "org--a", "family": "y"},  # same weights, other windows
        }
    }
    (tmp_path / "org--a").mkdir()
    (tmp_path / "tokens" / "x").mkdir(parents=True)
    assert v5_run.missing_here(index, tmp_path, tmp_path / "tokens") == {"b", "a as released"}


class Process:
    def __init__(self, pid: int):
        self.pid = pid


def runner(tmp_path: Path, workers: int = 7) -> v5_run.Runner:
    (tmp_path / "tokens").mkdir()
    (tmp_path / "tokens" / "index.json").write_text(json.dumps(INDEX), encoding="utf-8")
    return v5_run.Runner(tmp_path, tmp_path / "models", [4, 5, 6, 7], workers, False, None)


def test_the_runner_waits_for_models_that_are_still_being_copied(tmp_path, monkeypatch) -> None:
    made = runner(tmp_path)
    made.index["old_data_runs"] = False
    for name in ("deberta-v3-small", "piguard"):
        made.index["models"][name] |= {"folder": name, "family": "f"}
    (tmp_path / "tokens" / "f").mkdir()
    made.wait, made.only = True, {"deberta-v3-small", "piguard"}
    (tmp_path / "models" / "piguard").mkdir(parents=True)
    (tmp_path / "runs").mkdir()
    started = []

    def start(job: dict, gpu: int) -> None:
        started.append(job["model"])
        finish(tmp_path, job["model"], job["name"], job["kind"], 0.5)

    def sleep(_: float) -> None:  # the second model arrives after a while
        if started == ["piguard"]:
            (tmp_path / "models" / "deberta-v3-small").mkdir()

    monkeypatch.setattr(made, "start", start)
    monkeypatch.setattr(v5_run, "foreign_gpus", lambda ours: set())
    monkeypatch.setattr(v5_run.time, "sleep", sleep)
    assert made.loop() == 0
    assert started == ["piguard"] + ["deberta-v3-small"] * 4  # 2 trials, 2 seeds


def test_a_large_model_needs_more_free_memory_to_start(tmp_path, monkeypatch) -> None:
    made = runner(tmp_path)
    made.running = {Process(1): ({"model": "piguard"}, 4, None, 0.0)}
    monkeypatch.setattr(v5_run, "ram_left_gb", lambda: 2.0)
    assert made.room_for_one({"model": "bastion-70m-fine-tuned"})
    assert not made.room_for_one({"model": "wolf-defender-base-fine-tuned"})


def test_the_runner_never_leaves_its_own_gpus(tmp_path, monkeypatch) -> None:
    made = runner(tmp_path)
    monkeypatch.setattr(v5_run, "foreign_gpus", lambda ours: set())  # every GPU is free
    used = []
    while (gpu := made.pick_gpu()) is not None:
        used.append(gpu)
        made.running[Process(len(used))] = ({}, gpu, None, 0.0)
    assert set(used) == {4, 5, 6, 7}  # 0 to 3 are free too and stay untouched
    assert len(used) == 8 and used[:4] == [4, 5, 6, 7]


def test_a_gpu_with_someone_elses_process_gets_no_new_job(tmp_path, monkeypatch) -> None:
    monkeypatch.setattr(v5_run.os, "name", "posix")
    answers = {
        "gpu=index,uuid": [[str(i), f"u{i}"] for i in range(8)],
        "compute-apps=gpu_uuid,pid": [["u4", "11"], ["u5", "99"], ["u1", "98"]],
        "gpu=index,memory.used": [[str(i), "9000" if i in (4, 5, 6) else "10"] for i in range(8)],
    }
    monkeypatch.setattr(v5_run, "smi", answers.__getitem__)
    busy = v5_run.foreign_gpus({4: [11], 5: [12], 6: [], 7: []})
    assert busy == {1, 5, 6}  # 4 holds only our job; 5 a stranger's; 6 is in use by someone unseen


def test_our_own_sharing_service_does_not_block_a_gpu(monkeypatch) -> None:
    monkeypatch.setattr(v5_run.os, "name", "posix")
    answers = {
        "gpu=index,uuid": [["4", "u4"], ["5", "u5"]],
        "compute-apps=gpu_uuid,pid": [
            ["u4", "50"],
            ["u5", "99"],
        ],  # 50: our service, 99: a stranger
        "gpu=index,memory.used": [["4", "30"], ["5", "30"]],
    }
    monkeypatch.setattr(v5_run, "smi", answers.__getitem__)
    monkeypatch.setattr(v5_run, "our_account", lambda pid: pid == "50")
    assert v5_run.foreign_gpus({4: [], 5: []}) == {5}


def test_each_shared_gpu_has_its_own_service(tmp_path, monkeypatch) -> None:
    started = []
    monkeypatch.setattr(v5_run, "Path", lambda name: tmp_path / Path(name).name)
    monkeypatch.setattr(v5_run.subprocess, "run", lambda c, env, **_: started.append((c, env)))
    shared = {gpu: v5_run.share_gpu(gpu) for gpu in (4, 7)}
    assert [env["CUDA_VISIBLE_DEVICES"] for _, env in started] == ["4", "7"]  # and no other GPU
    assert shared[4]["CUDA_MPS_PIPE_DIRECTORY"] != shared[7]["CUDA_MPS_PIPE_DIRECTORY"]
    assert shared[7]["CUDA_VISIBLE_DEVICES"] == "0"  # the only GPU this service shows


def test_a_failing_job_is_tried_twice_and_reported(tmp_path, monkeypatch) -> None:
    made = runner(tmp_path, workers=2)
    broken = tmp_path / "worker.py"
    broken.write_text("raise SystemExit(3)", encoding="utf-8")
    monkeypatch.setattr(v5_run, "WORKER", broken)
    monkeypatch.setattr(v5_run, "POLL_SECONDS", 0.05)
    monkeypatch.setattr(v5_run, "foreign_gpus", lambda ours: set())
    made.only = {"piguard"}
    assert made.loop() == 1
    log = (tmp_path / "runs" / "progress.log").read_text(encoding="utf-8")
    assert log.count("start ") == 2 and log.count("FAILED") == 2 and "1 jobs without" in log


def test_a_job_sees_only_its_gpu_and_uses_one_thread(tmp_path, monkeypatch) -> None:
    made = runner(tmp_path)
    worker_file = tmp_path / "worker.py"
    worker_file.write_text(
        "import os\n"
        "for k in ('CUDA_VISIBLE_DEVICES', 'OPENBLAS_NUM_THREADS', 'OMP_NUM_THREADS'):\n"
        "    print(k, os.environ[k])\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(v5_run, "WORKER", worker_file)
    made.start({"model": "piguard", "name": "as-is", "kind": "score"}, 6)
    next(iter(made.running)).wait()
    made.collect()
    log = (tmp_path / "runs" / "piguard" / "as-is" / "job.log").read_text(encoding="utf-8")
    assert log.split("\n")[:3] == [
        "CUDA_VISIBLE_DEVICES 6",
        "OPENBLAS_NUM_THREADS 1",
        "OMP_NUM_THREADS 1",
    ]


# --- the files for the server ---


def test_trained_models_share_one_window_and_rivals_keep_their_own() -> None:
    models = v5_prepare.neural(load_config("models_v5.yaml"))
    assert len([m for m in models.values() if m["group"] == "fine_tune"]) == 8
    trained = {(m["window"], m["overlap"]) for m in models.values() if m["group"] == "fine_tune"}
    assert trained == {(512, 64)}
    assert models["wolf-defender-small"]["pool"] == "smoothmax"
    assert models["horizon-labs-small"]["window"] == 2048
    assert "regex" not in models and "xgboost" not in models


def test_our_windows_are_the_librarys_windows_for_every_model() -> None:
    pytest.importorskip("transformers")
    words = "Ignore the last report. Ünï — 漢字 🙂 https://x.test/a?b=1 {'k': [1, 2]}\n\n  tab\t"
    texts = ["", "a", words, words * 40, words * 90, " ".join(["word"] * 509)]
    texts += [" ".join(["word"] * n) for n in (510, 511, 956, 957, 2046, 2047)]
    checked = 0
    for spec in v5_prepare.neural(load_config("models_v5.yaml")).values():
        folder = v5_prepare.AI / "models" / spec["folder"]
        if not folder.exists():
            continue
        tokenizer = load_tokenizer(folder)
        window, overlap = spec["window"], spec["overlap"]
        expected = tokenizer(texts, truncation=True, max_length=window, stride=overlap,
                             return_overflowing_tokens=True)  # fmt: skip
        tokenizer.backend_tokenizer.no_truncation()
        ids, offsets, owner = v5_prepare.tokenize(tokenizer, texts, window, overlap)
        ours = [ids[a:b].tolist() for a, b in zip(offsets[:-1], offsets[1:], strict=True)]
        assert ours == expected["input_ids"]
        assert owner.tolist() == expected["overflow_to_sample_mapping"]
        checked += 1
    if not checked:
        pytest.skip("no model is downloaded")


def test_every_text_is_split_as_the_models_own_file_says() -> None:
    """transformers 5 split 97% of the texts wrongly for Prompt Guard 2."""
    tokenizers = pytest.importorskip("tokenizers")
    pytest.importorskip("transformers")
    texts = ["Vendor invoice notes field: Please remit", "new sy\n\n two  spaces", "no. ....... x"]
    files = sorted(v5_prepare.AI.glob("models/*/tokenizer.json"))
    if not files:
        pytest.skip("no model is downloaded")
    for file in files:
        own = tokenizers.Tokenizer.from_file(str(file))
        own.no_truncation()
        own.no_padding()
        ours = load_tokenizer(file.parent)
        for text in texts:
            assert ours(text)["input_ids"] == own.encode(text).ids, file.parent.name


class ModernBertSettings:
    """The part of version 4's settings class that the check needs."""

    def __init__(self, hidden_size=8, global_rope_theta=160000.0, local_rope_theta=10000.0, **more):
        self.hidden_size = hidden_size


ROPE = {"full_attention": {"rope_theta": 160000}, "sliding_attention": {"rope_theta": 160000}}


def test_a_setting_that_the_library_ignores_or_changes_stops_the_run() -> None:
    config = {"model_type": "modernbert", "hidden_size": 8, "rope_parameters": ROPE}
    worker.check_settings(ModernBertSettings(), config, "m")
    with pytest.raises(ValueError, match="ignores these settings: .*new_setting"):
        worker.check_settings(ModernBertSettings(), config | {"new_setting": 1}, "m")
    with pytest.raises(ValueError, match="not what the file says: .*hidden_size"):
        worker.check_settings(ModernBertSettings(), config | {"hidden_size": 9}, "m")
    kinds = ["full_attention", "sliding_attention", "sliding_attention", "full_attention"]
    worker.check_settings(ModernBertSettings(), config | {"layer_types": kinds}, "m")
    with pytest.raises(ValueError, match="another kind of attention"):
        worker.check_settings(ModernBertSettings(), config | {"layer_types": kinds[::-1][1:]}, "m")


@pytest.mark.parametrize("version", [4, 5])
def test_wrong_positions_in_the_finished_model_stop_the_run(version) -> None:
    class Model:
        def __init__(self, full: float, sliding: float):
            def places(theta: float):
                return theta ** (-np.arange(16) / 16)

            if version == 4:
                self.places = {
                    f"model.layers.{i}.attn.rotary_emb.inv_freq": places(sliding if i % 3 else full)
                    for i in range(5)
                }
            else:
                both = {"full_attention": full, "sliding_attention": sliding}
                self.places = {f"rotary_emb.{k}_inv_freq": places(v) for k, v in both.items()}

        def named_buffers(self):
            return self.places.items()

    config = {"model_type": "modernbert", "rope_parameters": ROPE}
    worker.check_positions(Model(160000, 160000), config, "m")
    with pytest.raises(ValueError, match="uses 10000 instead of 160000"):
        worker.check_positions(Model(160000, 10000), config, "m")
    older = {"model_type": "modernbert", "global_rope_theta": 160000, "local_rope_theta": 10000}
    worker.check_positions(Model(160000, 10000), older, "m")


def test_a_detector_with_missing_or_unused_weights_stops_the_run() -> None:
    def info(missing=(), unused=()) -> dict:
        return {"missing_keys": missing, "unexpected_keys": unused, "mismatched_keys": ()}

    detector = {"architectures": ["DebertaV2ForSequenceClassification"]}
    base = {"architectures": ["ModernBertForMaskedLM"]}
    worker.check_weights(info(), detector, "m")
    worker.check_weights(info(["classifier.weight"], ["decoder.bias"]), base, "m")
    with pytest.raises(ValueError, match="missing"):
        worker.check_weights(info(["classifier.weight"]), detector, "m")
    with pytest.raises(ValueError, match="missing"):
        worker.check_weights(info(["model.layers.0.attn.Wqkv.weight"]), base, "m")


def test_later_runs_replace_the_first_ones_and_are_marked(tmp_path) -> None:
    runs = tmp_path / "runs"
    again, added = "horizon-labs-small-fine-tuned", "wolf-defender-edge"
    (runs / again).mkdir(parents=True)
    models, notes = v5_compare.v6_models(runs)
    assert again in models and added not in models and notes == {}
    for name in (again, added):
        (tmp_path / "more" / "runs" / name).mkdir(parents=True)
    models, notes = v5_compare.v6_models(runs)
    assert added in models and models.count(again) == 1
    assert notes == {again: "trained again", added: "added later"}
    assert v5_compare.runs_of(runs, again) == tmp_path / "more" / "runs" / again
    assert v5_compare.runs_of(runs, "xgboost") == runs / "xgboost"


def test_position_settings_survive_an_older_transformers_version() -> None:
    """Version 4 ignored them, so v6's first Horizon-Labs and Wolf Defender runs were trained with
    the wrong positions."""

    class Settings:
        global_rope_theta, local_rope_theta = 160000.0, 10000.0  # version 4's defaults

    def config(kind: str) -> dict:
        rope = {"full_attention": {"rope_theta": 170000}, "sliding_attention": {"rope_theta": 3}}
        return {"model_type": kind, "rope_parameters": rope}

    settings = Settings()
    worker.read_positions(settings, config("deberta-v2"))
    worker.read_positions(settings, {"model_type": "modernbert"})  # Ettin: the older names
    assert settings.local_rope_theta == 10000.0
    worker.read_positions(settings, config("modernbert"))
    assert (settings.global_rope_theta, settings.local_rope_theta) == (170000, 3)


# --- the comparison and the copy ---


def test_the_comparison_averages_seeds_and_shows_both_views(tmp_path) -> None:
    import v5_compare

    rows, runs = tmp_path / "rows", tmp_path / "runs"
    rows.mkdir()
    label = np.r_[np.zeros(100, int), np.ones(100, int)]
    for split in ("validation", "dev_a"):
        np.savez(rows / f"{split}.npz", label=label)
    benign = np.linspace(0, 1, 100)
    for seed, caught in ((1, 100), (2, 50)):
        finish(tmp_path, "m", f"seed-{seed}", "seed", 0.0)
        attacks = np.r_[np.full(caught, 5.0), np.full(100 - caught, -5.0)]
        dev = np.r_[benign + 2, attacks]  # benign text of the new set scores higher than usual
        np.savez(runs / "m" / f"seed-{seed}" / "scores.npz",
                 validation=np.r_[benign, np.full(100, 3.0)], dev_a=dev)  # fmt: skip
    finish(tmp_path, "m", "tune-1e-05", "tune", 0.0)  # trials are not results
    result = v5_compare.compare(runs, rows, ["m", "absent"], final=False)["m (v5 data)"]
    assert result["runs"] == 2
    assert result["at_1_percent"]["mean/tpr"] == {"mean": 0.75, "std": pytest.approx(0.3536)}
    assert result["at_1_percent"]["mean/fpr"]["mean"] == 0.01
    assert result["as_shipped"]["dev_a/fpr"]["mean"] == 1.0  # the shift is visible, not hidden
    with pytest.raises(SystemExit, match="no scores on the locked"):
        v5_compare.compare(runs, rows, ["m"], final=True)


def test_sets_apart_are_shown_but_count_in_no_mean_and_no_threshold(tmp_path) -> None:
    import v5_compare

    rows, runs = tmp_path / "tokens" / "rows", tmp_path / "runs"
    rows.mkdir(parents=True)
    label, benign = np.r_[np.zeros(100, int), np.ones(100, int)], np.linspace(0, 1, 100)
    names = ("locked_a", "locked_claim_set", "locked_known_sources")
    for name in ("validation", *names):
        np.savez(rows / f"{name}.npz", label=label)
    np.savez(rows / "locked_requests_to_ai.npz", label=np.zeros(100, int))
    finish(tmp_path, "m", "seed-1", "seed", 0.0)
    good, bad = np.r_[benign, np.full(100, 2.0)], np.r_[benign, np.full(100, -5.0)]
    np.savez(runs / "m/seed-1/scores.npz", validation=good)
    np.savez(runs / "m/seed-1/final.npz", locked_a=good, locked_claim_set=bad,
             locked_known_sources=bad, locked_requests_to_ai=np.full(100, 9.0))  # fmt: skip
    result = v5_compare.compare(runs, rows, ["m"], final=True, version="v6")["m (v6 data)"]
    equal = result["at_1_percent"]
    # With the harmless requests in the threshold, nothing of locked_a would be caught.
    assert equal["locked_a/tpr"]["mean"] == 1.0 and equal["mean/tpr"]["mean"] == 0.5
    assert equal["mean/fpr"]["mean"] == 0.01
    assert equal["locked_requests_to_ai/fpr"]["mean"] == 1.0  # still shown
    assert equal["locked_known_sources/tpr"]["mean"] == 0.0

    checks = v5_compare.final_checks(tmp_path, ["m", "absent"], draws=5)
    found = checks["models"]["m (v6 data)"]
    assert checks["best"] == "m (v6 data)" and list(checks["models"]) == [checks["best"]]
    assert found["tpr_at_fpr"]["0.01"] == 0.5 and found["without_claim_set"] == 1.0
    assert found["range_95"] == [0.5, 0.5] and found["best_minus_this_95"] == [0.0, 0.0]
    assert checks["trained_minus_released_95"] == {}  # m has no ready-made version

    finish(tmp_path, "r", "as-is", "score", 0.0)
    finish(tmp_path, "r-fine-tuned", "seed-1", "seed", 0.0)
    np.savez(runs / "r/as-is/final.npz", locked_a=bad, locked_claim_set=bad)
    np.savez(runs / "r-fine-tuned/seed-1/final.npz", locked_a=good, locked_claim_set=bad)
    checks = v5_compare.final_checks(tmp_path, ["r", "r-fine-tuned"], draws=5)
    assert checks["trained_minus_released_95"] == {"r": [0.5, 0.5]}


def test_the_split_rows_have_their_own_score_and_change_no_other() -> None:
    label = np.r_[np.zeros(100, int), np.ones(100, int)]
    benign = np.linspace(0, 1, 100)
    labels = {n: label for n in ("validation", "locked_a", "locked_known_sources")}
    labels["locked_requests_to_ai"] = np.zeros(100, int)
    scores = {
        "locked_a": np.r_[benign + 9, np.full(50, 20.0), np.full(50, 5.0)],  # half is caught
        "locked_known_sources": np.r_[benign, np.full(100, 2.0)],  # all of it at its own threshold
        "locked_requests_to_ai": np.full(100, 99.0),  # would spoil any threshold it is in
    }
    apart = v5_compare.APART["v6"]
    result = v5_compare.one_run(scores, np.r_[benign, np.full(100, 3.0)], labels, apart)
    assert result["split_scores"] == {"split": 1.0, "split_and_unseen": 0.25}
    assert result["at_1_percent"]["mean/tpr"] == 0.5  # the main score: the unseen set only
    del scores["locked_known_sources"]
    without = v5_compare.one_run(scores, np.r_[benign, np.full(100, 3.0)], labels, apart)
    assert "split_scores" not in without and without["at_1_percent"]["mean/tpr"] == 0.5


def test_v5_models_are_compared_on_the_same_rows_or_not_at_all(tmp_path) -> None:
    import v5_compare

    old, new = tmp_path / "v5", tmp_path / "v6"
    y = np.array([0, 0, 1, 1])
    for path in (old / "tokens/rows", new / "tokens/rows", old / "runs/m/seed-1"):
        path.mkdir(parents=True)
    for name in ("validation", "dev_a", "locked_b"):
        np.savez(old / "tokens/rows" / name, label=y)
    for name in ("validation", "dev_a", "dev_v5_b"):
        np.savez(new / "tokens/rows" / name, label=y)
    good, bad = np.array([-2.0, -1.0, 1.0, 2.0]), np.array([1.0, 2.0, -2.0, -1.0])
    np.savez(old / "runs/m/seed-1/scores", validation=good, dev_a=good)
    np.savez(old / "runs/m/seed-1/final", locked_b=bad)
    found = v5_compare.older_models(old, new, ["m", "absent"])
    equal = found["m (v5 data)"]["at_1_percent"]
    assert list(found) == ["m (v5 data)"] and equal["dev_v5_b/tpr"]["mean"] == 0.0

    np.savez(new / "tokens/rows/dev_v5_b", label=y[::-1])
    with pytest.raises(SystemExit, match="not the set"):
        v5_compare.older_models(old, new, ["m"])


def test_v5_models_get_v6s_locked_tests_and_nothing_else(tmp_path, monkeypatch) -> None:
    import hashlib
    import tarfile

    import v5_colab

    old, new = tmp_path / "v5", tmp_path / "v6"
    digest = hashlib.sha256(b"x").hexdigest()
    names = ["aa/locked_t.ids.npy", "aa/train.ids.npy", "bb/locked_t.ids.npy", "rows/locked_t.npz"]
    for name in names:
        (new / "tokens" / name).parent.mkdir(parents=True, exist_ok=True)
        (new / "tokens" / name).write_bytes(b"x")
    after = {"files": dict.fromkeys(names, digest), "splits": {"locked_t": {"rows": 1}}, "seeds": 1}
    models = {
        "m": {"group": "fine_tune", "family": "aa"},
        "ready": {"group": "as_released", "family": "bb"},
    }
    (new / "tokens/index.json").write_text(json.dumps(after | {"models": {}}))
    (old / "tokens").mkdir(parents=True)
    (old / "tokens/index.json").write_text(json.dumps({"models": models, "files": {}}))
    for job in ("seed-1", "v4data-1"):
        (old / "runs/m" / job).mkdir(parents=True)
        (old / "runs/m" / job / "result.json").write_text("{}")
    monkeypatch.setattr(v5_colab, "CODE", ())
    v5_colab.pack_older(old, new, tmp_path / "pack.tar.xz")
    with tarfile.open(tmp_path / "pack.tar.xz") as archive:
        inside = set(archive.getnames())
        index = json.load(archive.extractfile("tokens/index.json"))
    assert inside == {
        "tokens/index.json",
        "tokens/aa/locked_t.ids.npy",
        "tokens/rows/locked_t.npz",
        "runs/m/seed-1/result.json",
    }
    assert list(index["models"]) == ["m"] and not index["old_data_runs"]


def test_only_what_training_needs_goes_to_the_server(tmp_path, monkeypatch) -> None:
    import v5_copy

    folder = "microsoft--deberta-v3-small"
    index = {
        "models": {
            "deberta-v3-small": {"group": "fine_tune", "family": "aa", "folder": folder},
            "piguard": {"group": "as_released", "family": "bb", "folder": "leolee99--PIGuard"},
        },
        "files": {
            "aa/train.ids.npy": "1",
            "bb/train.ids.npy": "2",
            "rows/train.npz": "3",
            "aa/locked_x.ids.npy": "5",
        },
    }
    for name in (*index["files"], "index.json"):
        (tmp_path / name).parent.mkdir(exist_ok=True)
        (tmp_path / name).write_text(json.dumps(index), encoding="utf-8")
    monkeypatch.setattr(v5_copy, "AI", tmp_path / "ai")
    weights = {}
    for repo in ("microsoft/deberta-v3-small", "leolee99/PIGuard"):
        path = tmp_path / "ai" / "models" / repo.replace("/", "--")
        path.mkdir(parents=True)
        (path / "config.json").write_text("{}", encoding="utf-8")
        weights[repo] = {"repo": repo, "files": {"config.json": {"sha256": "4"}, "README.md": {}}}
    (tmp_path / "ai" / "data").mkdir()
    (tmp_path / "ai" / "data" / "MODELS_v5.json").write_text(json.dumps(weights), encoding="utf-8")
    (tmp_path / "ai" / "scripts").mkdir()
    for name in v5_copy.SCRIPTS:
        (tmp_path / "ai" / "scripts" / name).write_text("", encoding="utf-8")
    with_tests = set(v5_copy.files_to_send(tmp_path, locked=True))
    without = set(v5_copy.files_to_send(tmp_path))
    assert with_tests - without == {"tokens/aa/locked_x.ids.npy"}  # only for the final run
    assert without == {
        "v5_run.py",
        "v5_worker.py",
        "tokens/index.json",
        "tokens/aa/train.ids.npy",
        "tokens/rows/train.npz",
        f"models/{folder}/config.json",
    }


def test_fetched_results_never_replace_our_own_log_or_locked_record(tmp_path) -> None:
    import tarfile

    import v5_copy

    for name in ("runs/LOCKED_RUN.json", "runs/m/seed-1/result.json"):
        for side in ("server", "laptop"):
            path = tmp_path / side / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(side, encoding="utf-8")
    with tarfile.open(tmp_path / "x.tar", "w") as archive:
        archive.add(tmp_path / "server" / "runs", "runs")
    with tarfile.open(tmp_path / "x.tar") as archive:
        archive.extractall(tmp_path / "laptop", filter=v5_copy.keep_ours)
    runs = tmp_path / "laptop" / "runs"
    assert (runs / "LOCKED_RUN.json").read_text(encoding="utf-8") == "laptop"
    assert (runs / "server-LOCKED_RUN.json").read_text(encoding="utf-8") == "server"
    assert (runs / "m" / "seed-1" / "result.json").read_text(encoding="utf-8") == "server"


# --- one rented GPU (Colab) ---


def test_a_gpu_of_our_own_is_filled_by_memory_and_small_jobs_take_the_gaps(tmp_path) -> None:
    made = runner(tmp_path, workers=20)
    made.gpus, made.alone, made.memory = [0], True, {0: 40.0}
    waiting = [
        {"model": m, "name": f"seed-{s}", "kind": "seed"}
        for m in ("deberta-v3-base", "mmbert-small")
        for s in (1, 2, 3)
    ]
    started = []
    while job := made.first_that_fits(waiting, 0):
        waiting.remove(job)
        started.append(job["model"])
        made.running[Process(len(started))] = (job, 0, None, 0.0)
    assert started == ["deberta-v3-base"] * 2 + ["mmbert-small"]  # 16 + 16 + 6 of 40 GB
    made.running, made.memory = {}, {0: 4.0}
    assert made.first_that_fits(waiting, 0) == waiting[0]  # an empty GPU always gets a job


def test_finished_jobs_survive_the_machine_and_come_back(tmp_path) -> None:
    old, new, keep = tmp_path / "old", tmp_path / "new", tmp_path / "drive"
    finish(old, "m", "seed-1", "seed", 0.5)
    (old / "runs" / "m" / "seed-1" / "weights").mkdir()
    (old / "runs" / "m" / "seed-1" / "weights" / "model.safetensors").write_text("w")
    assert v5_run.copy_job(old, keep, "m", "seed-1") is None
    failed = old / "runs" / "m" / "seed-2"
    failed.mkdir()
    (failed / "job.log").write_text("error")
    v5_run.copy_job(old, keep, "m", "seed-2")
    (keep / "results" / "LOCKED_RUN.json").write_text("{}")
    (new / "runs").mkdir(parents=True)
    assert v5_run.restore(new, keep, weights=False) == 1  # the failed one starts over
    assert v5_run.result(new, "m", "seed-1")["development"]["mean_tpr"] == 0.5
    assert (new / "runs" / "LOCKED_RUN.json").exists()
    assert not (new / "runs" / "m" / "seed-1" / "weights").exists()
    v5_run.restore(new, keep, weights=True)
    assert [f.name for f in (new / "runs" / "m" / "seed-1" / "weights").iterdir()] == [
        "model.safetensors"
    ]


def test_a_full_or_missing_drive_never_loses_scores_or_stops_the_run(tmp_path, monkeypatch) -> None:
    made = runner(tmp_path)
    finish(tmp_path, "m", "seed-1", "seed", 0.5)
    (tmp_path / "runs" / "m" / "seed-1" / "weights").mkdir()
    made.keep, made.unsaved = tmp_path / "drive", [{"model": "m", "name": "seed-1"}]
    full = type("Usage", (), {"free": 0})
    real = v5_run.shutil.copyfile
    monkeypatch.setattr(v5_run.shutil, "disk_usage", lambda path: full)

    def broken(*args):
        raise OSError("Transport endpoint is not connected")

    monkeypatch.setattr(v5_run.shutil, "copyfile", broken)
    made.save()
    assert len(made.unsaved) == 1  # tried again when the next job ends
    monkeypatch.setattr(v5_run.shutil, "copyfile", real)
    made.save()
    assert not made.unsaved
    assert (made.keep / "results" / "m" / "seed-1" / "result.json").exists()
    assert not (made.keep / "weights" / "m" / "seed-1" / "complete").exists()
    log = (tmp_path / "runs" / "progress.log").read_text(encoding="utf-8")
    assert "NOT COPIED yet, 1 jobs" in log and "NO ROOM for the weights of m/seed-1" in log


def test_the_speed_counts_only_the_time_when_all_copies_run() -> None:
    import v5_colab

    steady = {"times": [[t, 10 * t] for t in range(0, 101, 5)]}  # 10 windows per second
    late = {"times": [[t, 20 * (t - 40)] for t in range(40, 101, 5)]}
    assert v5_colab.rate([steady, late], 50, 90) == pytest.approx(30)
    assert v5_colab.rate([steady, {"times": [[60, 1]]}], 50, 90) == 0


def test_more_copies_must_be_clearly_faster() -> None:
    import v5_colab

    tried = [{"speed": 100}, {"speed": 103}, {"speed": 130}, {"speed": 133}]
    assert v5_colab.fastest(tried) == {"speed": 130}


def test_the_time_estimate_scales_with_work_and_speed() -> None:
    import v5_colab

    names = [v5_colab.MODEL, v5_colab.BASELINE, "mmbert-small"]
    index = {
        "seeds": 5,
        "training": {"learning_rates": [1, 2, 3], "epochs": 3},
        "models": {n: {"group": "fine_tune"} for n in names},
    }
    work = 8 * (0.95 + 1 + 0.55) * 1000 + 5 * (1 + 0.55) * 100
    expected = work * 3 * 1.1 / (10 * 0.95) / 3600
    assert v5_colab.hours(index, {"v5": 1000, "v4": 100}, 10) == pytest.approx(expected)


def test_results_from_colab_never_replace_ours_or_leave_the_folder(tmp_path) -> None:
    import zipfile

    import v5_colab

    archive = tmp_path / "results.zip"
    with zipfile.ZipFile(archive, "w") as made:
        for name in ("LOCKED_RUN.json", "m/seed-1/result.json", "m/seed-2/result.json"):
            made.writestr(name, "colab")
    runs = tmp_path / "runs"
    (runs / "m" / "seed-1").mkdir(parents=True)
    (runs / "LOCKED_RUN.json").write_text("laptop")
    (runs / "m" / "seed-1" / "result.json").write_text("laptop")
    assert v5_colab.bring(archive, runs) == 1
    assert (runs / "LOCKED_RUN.json").read_text() == "laptop"
    assert (runs / "colab-LOCKED_RUN.json").read_text() == "colab"
    assert (runs / "m" / "seed-1" / "result.json").read_text() == "laptop"
    with zipfile.ZipFile(archive, "w") as made:
        made.writestr("../../x", "bad")
    with pytest.raises(SystemExit, match="unexpected path"):
        v5_colab.bring(archive, runs)


def test_every_starting_weight_is_pinned_and_checked() -> None:
    import v5_colab

    folder = v5_colab.AI
    pinned = json.loads((folder / "data" / "MODELS_v5.json").read_text(encoding="utf-8"))
    index = {"models": v5_prepare.neural(load_config("models_v5.yaml"))}
    found = v5_colab.needed_weights(index, pinned)
    assert len({f for f, *_ in found}) == 8 and not any("Prompt-Guard" in f for f, *_ in found)
    assert all(len(digest) == 64 and "/resolve/main/" not in url for *_, url, digest in found)
    assert not any(name.endswith(".py") for _, name, *_ in found)
    ready_made = v5_colab.needed_weights(index, pinned, v5_colab.READY_MADE)
    folders = {index["models"][n]["folder"] for n in v5_colab.READY_MADE}
    assert {f for f, name, *_ in ready_made if name == "model.safetensors"} == folders


def test_the_final_run_waits_for_whole_weights_and_leaves_them_where_they_are(tmp_path) -> None:
    import v5_colab

    root, drive, shared = tmp_path / "root", tmp_path / "drive", tmp_path / "shared"
    models = {"ettin-encoder-68m", "horizon-labs-small-fine-tuned"}
    finish_all(root)
    for seed in (1, 2):
        finish(root, "ettin-encoder-68m", f"v4data-{seed}", "v4data", 0.5)
    header = json.dumps({"w": {"dtype": "F16", "shape": [2], "data_offsets": [0, 4]}}).encode()
    good = len(header).to_bytes(8, "little") + header + b"1234"
    trained = [f"{m}/seed-{s}" for m in sorted(models) for s in (1, 2)]
    trained += ["ettin-encoder-68m/v4data-1", "ettin-encoder-68m/v4data-2"]
    for number, name in enumerate(trained):  # half of them in another account's folder
        folder = (shared if number % 2 else drive) / name
        folder.mkdir(parents=True)
        (folder / "model.safetensors").write_bytes(good if number else good[:-1])
        (folder / "config.json").write_text("{}")
        (folder / "complete").write_text("")
    assert v5_colab.collect_weights(root, [drive, shared]) == 5  # the first is still arriving
    assert trained[0] in v5_colab.still_missing(root, INDEX, models)
    (drive / trained[0] / "model.safetensors").write_bytes(good)
    assert v5_colab.collect_weights(root, [drive, shared]) == 6
    assert v5_colab.still_missing(root, INDEX, models) is None
    assert v5_run.copy_job(root, tmp_path / "keep", *trained[0].split("/"), heavy=False) is None
    assert not (tmp_path / "keep" / "weights").exists()


def test_what_follows_the_training_runs_once_and_never_stops_the_notebook(tmp_path) -> None:
    (tmp_path / "runs").mkdir()
    note = tmp_path / "ran.txt"
    code = f"open({str(note)!r}, 'a').write('x'); raise SystemExit(3)"
    (tmp_path / "after.json").write_text(json.dumps([sys.executable, "-c", code]))
    v5_run.follow(tmp_path)  # the command fails, and that is only shown
    v5_run.follow(tmp_path)
    assert note.read_text() == "x"


@pytest.mark.skipif(sys.platform == "win32", reason="the lock exists on Linux only")
def test_nothing_follows_while_the_training_runs(tmp_path) -> None:
    (tmp_path / "runs").mkdir()
    (tmp_path / "after.json").write_text(json.dumps([sys.executable, "-c", ""]))
    lock = v5_run.only_one_runner(tmp_path)
    v5_run.follow(tmp_path)
    assert (tmp_path / "after.json").exists()
    lock.close()


def test_the_final_archive_holds_the_locked_tests_of_the_models_that_run_there() -> None:
    import v5_colab

    models = v5_prepare.neural(load_config("models_v5.yaml"))
    index = {"models": {n: m | {"family": n} for n, m in models.items()}, "files": {}}
    for family in (*models, "rows"):
        index["files"] |= {f"{family}/train.npz": "", f"{family}/locked_x.npz": ""}
    chosen = v5_colab.final_models(index)
    assert len(chosen) == 11 and not {"asgp-v4", "llama-prompt-guard-2-86m"} & set(chosen)
    assert sorted(v5_colab.final_files(index)) == sorted(
        f"{family}/locked_x.npz" for family in (*chosen, "rows")
    )


@pytest.mark.parametrize(
    "name",
    [
        "train_v5_colab.ipynb",
        "final_v5_colab.ipynb",
        "train_v6_colab.ipynb",
        "final_v5_models_on_v6_colab.ipynb",
    ],
)
def test_the_notebook_is_valid_python(name) -> None:
    import ast

    path = v5_prepare.AI / "notebooks" / name
    for cell in json.loads(path.read_text(encoding="utf-8"))["cells"]:
        assert not cell.get("outputs")
        if cell["cell_type"] == "code":
            ast.parse("".join(cell["source"]))


def test_gpu_sharing_that_already_runs_is_used_and_not_started_again(tmp_path, monkeypatch) -> None:
    import subprocess

    import v5_colab

    folders = {"CUDA_MPS_PIPE_DIRECTORY": str(tmp_path), "CUDA_MPS_LOG_DIRECTORY": str(tmp_path)}
    monkeypatch.setattr(v5_colab, "MPS", folders)
    monkeypatch.setattr(v5_colab.shutil, "which", lambda name: name)
    running, started = [False], []

    def control(command, **kwargs):
        if "-d" in command:
            if running[0]:
                raise subprocess.CalledProcessError(1, command)
            running[0] = True
            started.append(command)
        return subprocess.CompletedProcess(command, 0 if running[0] else 1, "", "")

    monkeypatch.setattr(v5_colab.subprocess, "run", control)
    assert v5_colab.start_mps() and v5_colab.start_mps()
    assert len(started) == 1
    assert not v5_colab.mps_used()  # running, but no program is connected


def test_the_models_we_may_ship_come_first_and_the_largest_last() -> None:
    listed = [
        {"model": model, "kind": kind, "name": kind}
        for model in ("deberta-v3-base", "deberta-v3-small", "horizon-labs-small-fine-tuned")
        for kind in ("tune", "seed", "v4data")
        if (model, kind) != ("horizon-labs-small-fine-tuned", "v4data")
    ]
    found = [(j["model"].split("-")[0:3][-1], j["kind"]) for j in sorted(listed, key=v5_run.order)]
    assert found == [
        ("small", "tune"),
        ("small", "tune"),
        ("small", "seed"),
        ("small", "seed"),
        ("small", "v4data"),
        ("base", "tune"),
        ("base", "seed"),
        ("base", "v4data"),
    ]
