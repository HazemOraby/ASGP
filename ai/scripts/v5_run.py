"""Run every job of the v5 or v6 comparison on all the GPUs we may use (ASGP-6).

    python3 v5_run.py run    --root DIR --gpus 4,5,6,7      # everything except the locked tests
    python3 v5_run.py status --root DIR
    python3 v5_run.py final  --root DIR --gpus 4,5,6,7      # the locked tests, once

Standard library only, Python 3.10 or later. It starts v5_worker.py once per job and keeps every
allowed GPU busy until nothing is left:

1. ``score``: the ready-made detectors and v4, as they are.
2. ``tune``: each trained model with each learning rate, one seed.
3. ``seed``: as soon as a model's trials are done, five seeds with its best learning rate (highest
   ``mean_tpr`` on development data).
4. ``v4data``: DeBERTa-v3-small and the best other general model, on v4's rows, five seeds.
   Not for v6 (``old_data_runs`` in models_v6.yaml).

There is no waiting between the stages: a model moves on when its own jobs allow it. Trials go
first, then the longest jobs, so no GPU ends up waiting for one last long run.

The server is shared. The runner uses only the GPUs given with ``--gpus`` and never moves to
another one, also when others become free. On its own GPUs it starts nothing while another person's
process runs there. It runs one job per CPU core of our quota, and holds a new job back when our
memory is nearly used up.

It can be stopped and started again at any time: a job with a result file is not repeated. A job
that fails is tried once more, then left out and shown by ``status``.

On a rented GPU that only we use (Colab, see v5_colab.py) ``--alone`` drops the check for other
people and fills the GPU's memory with as many jobs as fit, up to ``--workers``. ``--keep DIR``
copies every finished job to DIR (Google Drive) and takes finished jobs back from it at the start,
because Colab can end the session and delete its disk at any time.

``status`` is also the last thing the training notebook runs before it gives the GPU back. If
``v5_colab.py final-after`` left a command in DIR/after.json, ``status`` runs it once, when no
runner is working in DIR any more.
"""

import argparse
import json
import os
import shutil
import signal
import subprocess
import sys
import time
from pathlib import Path

WORKER = Path(__file__).resolve().parent / "v5_worker.py"
POLL_SECONDS = 5
ATTEMPTS = 2
FOREIGN_MB = 500  # memory on a GPU we are not using that means someone else is
JOB_RAM_GB = 1.1  # measured on the server: 1.04
# While it starts, a job also holds its weights in memory: a guess for the models of 300M.
START_RAM_GB = dict.fromkeys(
    ("wolf-defender-base", "horizon-labs-base", "proventra"), JOB_RAM_GB + 1.2
)
# GPU memory per job, for packing a GPU that is ours alone: the peak measured for a full batch of
# 512-token windows, plus the best epoch's copy, the CUDA library and about a quarter to spare.
GPU_GB = {
    "deberta-v3-base": 16,
    "ettin-encoder-150m": 9,
    "deberta-v3-small": 9,
    "deberta-v3-xsmall": 8,
    "ettin-encoder-68m": 6,
    "horizon-labs-small-fine-tuned": 6,
    "mmbert-small": 6,
    "wolf-defender-small-fine-tuned": 6,
}
OTHER_GPU_GB = 16  # a model that was not measured
KEEP_FREE_GB = 1
# Training time next to DeBERTa-v3-small, timed on the server; the longest jobs start first.
COST = {
    "deberta-v3-base": 1.7,
    "ettin-encoder-150m": 1.15,
    "horizon-labs-small-fine-tuned": 0.95,
    "wolf-defender-small-fine-tuned": 0.95,
    "ettin-encoder-68m": 0.75,
    "mmbert-small": 0.55,
    # Not timed: the first three have the layers of Ettin-150M, and Proventra those of DeBERTa-base.
    "wolf-defender-base-fine-tuned": 1.3,
    "horizon-labs-base-fine-tuned": 1.3,
    "drumshadow-modernbert-fine-tuned": 1.15,
    "proventra-fine-tuned": 1.7,
}
LAST_MODEL = "deberta-v3-base"
FIRST_SEED = 1
# The maths libraries start one thread per core of the whole machine. The server allows us 512
# threads, so several jobs together would crash; one thread is also all a job needs.
ONE_THREAD = dict.fromkeys(("OPENBLAS_NUM_THREADS", "OMP_NUM_THREADS", "MKL_NUM_THREADS"), "1")


# --- which jobs exist and which may start ---


def result(root: Path, model: str, name: str) -> "dict | None":
    path = root / "runs" / model / name / "result.json"
    return json.loads(path.read_text(encoding="utf-8")) if path.exists() else None


def best_rate(root: Path, model: str, rates: "list[float]") -> "float | None":
    """The learning rate with the best development score, once every trial has a result."""
    trials = {lr: result(root, model, f"tune-{lr:g}") for lr in rates}
    if any(t is None for t in trials.values()):
        return None
    return max(rates, key=lambda lr: trials[lr]["development"]["mean_tpr"])


def mean_development(root: Path, model: str, seeds: "list[int]") -> "float | None":
    found = [result(root, model, f"seed-{s}") for s in seeds]
    if any(f is None for f in found):
        return None
    return sum(f["development"]["mean_tpr"] for f in found) / len(found)


def jobs(root: Path, index: dict, only: "set[str] | None") -> "list[dict]":
    """Every job whose inputs are ready, finished ones included."""
    seeds = list(range(FIRST_SEED, FIRST_SEED + index["seeds"]))
    rates = index["training"]["learning_rates"]
    models = {n: m for n, m in index["models"].items() if not only or n in only}
    ready = []
    for name, spec in models.items():
        if spec["group"] != "fine_tune":
            ready.append({"model": name, "kind": "score", "name": "as-is"})
            continue
        ready += [
            {"model": name, "kind": "tune", "name": f"tune-{lr:g}", "lr": lr, "seed": 0}
            for lr in rates
        ]
        lr = best_rate(root, name, rates)
        if lr is not None:
            ready += [
                {"model": name, "kind": "seed", "name": f"seed-{s}", "lr": lr, "seed": s}
                for s in seeds
            ]
    for name in v4data_models(root, index, seeds):
        if name not in models:
            continue
        lr = best_rate(root, name, rates)
        ready += [
            {"model": name, "kind": "v4data", "name": f"v4data-{s}", "lr": lr, "seed": s}
            for s in seeds
        ]
    return ready


def v4data_models(root: Path, index: dict, seeds: "list[int]") -> "list[str]":
    """DeBERTa-v3-small, and the best of the other general models once all of them are done."""
    if not index.get("old_data_runs", True):
        return []
    general = [
        n for n, m in index["models"].items() if m["group"] == "fine_tune" and "tuned" not in n
    ]
    scores = {n: mean_development(root, n, seeds) for n in general}
    found = [n for n in ("deberta-v3-small",) if scores.get(n) is not None]
    others = {n: s for n, s in scores.items() if n != "deberta-v3-small"}
    if others and all(s is not None for s in others.values()):
        found.append(max(others, key=others.get))
    return found


def final_jobs(root: Path, index: dict, only: "set[str] | None") -> "list[dict]":
    """The locked tests for every finished run that kept its weights, and the untrained models."""
    found = []
    for job in jobs(root, index, only):
        # A missing trial counts too: without it the model's seeds would not even be listed.
        if result(root, job["model"], job["name"]) is None:
            sys.exit(f"{job['model']}/{job['name']} is not finished: the final run comes last")
        if job["kind"] == "tune":
            continue
        found.append({"model": job["model"], "kind": "final", "name": job["name"]})
    return found


def missing_here(index: dict, models: Path, tokens: Path) -> "set[str]":
    """Models without starting weights or token files here: another machine runs those."""
    return {
        n
        for n, m in index["models"].items()
        if not ((models / m["folder"]).is_dir() and (tokens / m["family"]).is_dir())
    }


def order(job: dict) -> tuple:
    # What matters least for choosing a model comes last, in case the paid GPU time runs out: the
    # largest model, too slow for our CPU, and before it the runs on v4's data.
    last = (job["model"] == LAST_MODEL, job["kind"] == "v4data")
    return (*last, job["kind"] != "tune", -COST.get(job["model"], 1.0), job["model"], job["name"])


# --- what the machine allows ---


def smi(query: str) -> "list[list[str]]":
    command = ["nvidia-smi", f"--query-{query}", "--format=csv,noheader,nounits"]
    text = subprocess.run(command, capture_output=True, text=True, timeout=30, check=True).stdout
    return [[c.strip() for c in line.split(",")] for line in text.splitlines() if line.strip()]


def our_account(pid: str) -> bool:
    """NVIDIA's sharing service runs under our own account and is not another person."""
    try:
        return os.stat(f"/proc/{pid}").st_uid == os.getuid()
    except (OSError, AttributeError):
        return False


def share_gpu(gpu: int) -> "dict[str, str]":
    """Start NVIDIA's sharing service (MPS) for one GPU; the settings its programs need."""
    pipe = {
        "CUDA_MPS_PIPE_DIRECTORY": f"/tmp/asgp-mps-{gpu}",
        "CUDA_MPS_LOG_DIRECTORY": f"/tmp/asgp-mps-log-{gpu}",
    }
    for folder in pipe.values():
        Path(folder).mkdir(mode=0o700, exist_ok=True)
    env = os.environ | pipe | {"CUDA_VISIBLE_DEVICES": str(gpu), "CUDA_DEVICE_ORDER": "PCI_BUS_ID"}
    subprocess.run(["nvidia-cuda-mps-control", "-d"], env=env, timeout=20, capture_output=True)
    return pipe | {"CUDA_VISIBLE_DEVICES": "0"}  # the service shows its programs only this GPU


def foreign_gpus(ours: "dict[int, list[int]]") -> "set[int]":
    """GPUs with someone else's process. ``ours``: our process ids per GPU."""
    if os.name == "nt":
        return set()  # the laptop: the only other user of its GPU is the desktop
    uuid_of = {u: int(i) for i, u in smi("gpu=index,uuid")}
    busy = set()
    for uuid, pid in smi("compute-apps=gpu_uuid,pid"):
        if not pid.isdigit():
            continue
        gpu = uuid_of.get(uuid)
        if gpu is not None and int(pid) not in ours.get(gpu, []) and not our_account(pid):
            busy.add(gpu)
    for i, used in smi("gpu=index,memory.used"):
        if not ours.get(int(i)) and float(used) > FOREIGN_MB:
            busy.add(int(i))
    return busy


def cgroup() -> "Path | None":
    """The user's own resource group on the server; None elsewhere."""
    if not hasattr(os, "getuid"):
        return None
    path = Path(f"/sys/fs/cgroup/user.slice/user-{os.getuid()}.slice")
    return path if (path / "memory.stat").exists() else None


def cpu_quota() -> int:
    group = cgroup()
    if group:
        quota, period = (group / "cpu.max").read_text().split()
        if quota != "max":
            return max(1, int(quota) // int(period))
    return max(1, (os.cpu_count() or 2) // 2)


def ram_left_gb() -> float:
    """Memory we may still use before the server slows us down. File cache does not count."""
    group = cgroup()
    if not group or (group / "memory.high").read_text().strip() == "max":
        return float("inf")
    stat = dict(line.split() for line in (group / "memory.stat").read_text().splitlines())
    used = int(stat["anon"]) + int(stat.get("shmem", 0)) + int(stat.get("kernel", 0))
    return (int((group / "memory.high").read_text()) - used) / 2**30


# --- a second copy of the results, for a machine that may disappear ---


def copy_job(root: Path, keep: Path, model: str, name: str, heavy: bool = True) -> "str | None":
    """Copy one job to ``keep``: weights first, the result file last, so a result there is complete.

    ``heavy=False`` leaves the weights out. Returns a warning if the weights did not fit."""
    source, warning = root / "runs" / model / name, None
    weights, kept = source / "weights", keep / "weights" / model / name
    if heavy and weights.is_dir() and not (kept / "complete").exists():
        kept.mkdir(parents=True, exist_ok=True)
        size = sum(f.stat().st_size for f in weights.iterdir())
        if shutil.disk_usage(kept).free < size + KEEP_FREE_GB * 2**30:
            warning = f"NO ROOM for the weights of {model}/{name}: only its scores are kept"
        else:
            for file in weights.iterdir():
                shutil.copyfile(file, kept / file.name)
            (kept / "complete").write_text("", encoding="utf-8")
    target = keep / "results" / model / name
    target.mkdir(parents=True, exist_ok=True)
    last = ("result.json", "final.json")
    files = [f for f in source.iterdir() if f.is_file() and f.suffix != ".part"]
    for file in sorted(files, key=lambda f: f.name in last):
        part = target / f"{file.name}.part"
        shutil.copyfile(file, part)
        part.replace(target / file.name)
    return warning


def restore(root: Path, keep: Path, weights: bool) -> int:
    """Bring finished jobs back from ``keep``. Returns how many."""
    runs, found = root / "runs", 0
    for name in ("LOCKED_RUN.json", "progress.log"):
        if (keep / "results" / name).exists() and not (runs / name).exists():
            shutil.copyfile(keep / "results" / name, runs / name)
    for done in sorted((keep / "results").glob("*/*/result.json")):
        model, name = done.parts[-3:-1]
        target = runs / model / name
        for file in done.parent.iterdir():
            if file.suffix != ".part" and not (target / file.name).exists():
                target.mkdir(parents=True, exist_ok=True)
                shutil.copyfile(file, target / file.name)
        kept = keep / "weights" / model / name
        if weights and (kept / "complete").exists() and not (target / "weights").exists():
            shutil.copytree(kept, target / "weights", ignore=lambda *_: ["complete"])
        found += 1
    return found


# --- running them ---


class Runner:
    alone = False  # nobody else uses this machine
    wait = False  # models may still arrive
    memory: "dict | None" = None  # GB per GPU
    shared: "dict[int, dict]" = {}  # GPU -> settings of its sharing service
    keep: "Path | None" = None  # where finished jobs are copied

    def __init__(self, root: Path, models: Path, gpus: "list[int]", workers: int, final, only):
        self.root, self.models, self.gpus, self.workers = root, models, gpus, workers
        self.final, self.only = final, only
        self.index = json.loads((root / "tokens" / "index.json").read_text(encoding="utf-8"))
        self.per_gpu = -(-workers // len(gpus))
        self.running: dict = {}  # process -> (job, gpu, log handle, start time)
        self.attempts: dict = {}
        self.unsaved: list = []
        self.stopping = False

    def done(self, job: dict) -> bool:
        name = "final.json" if self.final else "result.json"
        return (self.root / "runs" / job["model"] / job["name"] / name).exists()

    def waiting(self) -> "list[dict]":
        listed = (final_jobs if self.final else jobs)(self.root, self.index, self.only)
        active = {(j["model"], j["name"]) for j, *_ in self.running.values()}
        return sorted(
            (
                j
                for j in listed
                if not self.done(j)
                and (j["model"], j["name"]) not in active
                and self.attempts.get((j["model"], j["name"]), 0) < ATTEMPTS
            ),
            key=order,
        )

    def arrived(self, job: dict) -> bool:
        """With --wait: a folder gets its real name only when all its files are there."""
        if not self.wait:
            return True
        spec = self.index["models"][job["model"]]
        places = (self.models / spec["folder"], self.root / "tokens" / spec["family"])
        return all(place.is_dir() for place in places)

    def pick_gpu(self) -> "int | None":
        """The allowed GPU with the fewest of our jobs, if nobody else is on it."""
        ours = {
            g: [p.pid for p, (_, used, *_) in self.running.items() if used == g] for g in self.gpus
        }
        free = [g for g in self.gpus if len(ours[g]) < self.per_gpu]
        busy = foreign_gpus(ours) if free and not self.alone else set()
        free = [g for g in free if g not in busy]
        return min(free, key=lambda g: (len(ours[g]), g)) if free else None

    def start(self, job: dict, gpu: int) -> None:
        key = (job["model"], job["name"])
        self.attempts[key] = self.attempts.get(key, 0) + 1
        folder = self.root / "runs" / job["model"] / job["name"]
        folder.mkdir(parents=True, exist_ok=True)
        limit = {}
        if self.alone and self.attempts[key] == 1:  # a second attempt runs without the limit
            limit = {"ASGP_GPU_GB": str(GPU_GB.get(job["model"], OTHER_GPU_GB))}
        log = (folder / ("final.log" if self.final else "job.log")).open("a", encoding="utf-8")
        process = subprocess.Popen(
            [sys.executable, str(WORKER), "--root", str(self.root), "--models", str(self.models)]
            + ["--job", json.dumps(job)],
            env=os.environ
            | ONE_THREAD
            | limit
            | {"CUDA_VISIBLE_DEVICES": str(gpu), "CUDA_DEVICE_ORDER": "PCI_BUS_ID"}
            | self.shared.get(gpu, {}),
            stdout=log,
            stderr=subprocess.STDOUT,
        )
        self.running[process] = (job, gpu, log, time.time())
        self.say(f"start   GPU {gpu}  {job['model']}/{job['name']}")

    def collect(self) -> None:
        for process in [p for p in self.running if p.poll() is not None]:
            job, gpu, log, started = self.running.pop(process)
            log.close()
            minutes = (time.time() - started) / 60
            state = "done   " if process.returncode == 0 and self.done(job) else "FAILED "
            self.say(f"{state} GPU {gpu}  {job['model']}/{job['name']}  {minutes:.1f} min")
            self.unsaved.append(job)
            self.save()

    def save(self) -> None:
        """Copy ended jobs to the second place. What fails is tried again when the next one ends."""
        if self.keep is None:
            self.unsaved.clear()
            return
        try:
            while self.unsaved:
                job = self.unsaved[0]
                # The final run only reads the weights; they already have a safe place.
                heavy = not self.final
                if warning := copy_job(self.root, self.keep, job["model"], job["name"], heavy):
                    self.say(warning)
                self.unsaved.pop(0)
            for name in ("LOCKED_RUN.json", "progress.log"):
                if (self.root / "runs" / name).exists():
                    shutil.copyfile(self.root / "runs" / name, self.keep / "results" / name)
        except OSError as error:
            self.say(f"NOT COPIED yet, {len(self.unsaved)} jobs waiting: {error}")

    def say(self, text: str) -> None:
        line = time.strftime("%Y-%m-%d %H:%M:%S ") + text
        print(line, flush=True)
        with (self.root / "runs" / "progress.log").open("a", encoding="utf-8") as handle:
            handle.write(line + "\n")

    def stop(self, *_) -> None:
        self.stopping = True
        for process in self.running:
            process.terminate()

    def loop(self) -> int:
        signal.signal(signal.SIGTERM, self.stop)
        signal.signal(signal.SIGINT, self.stop)
        while not self.stopping:
            self.collect()
            waiting = self.waiting()
            if not waiting and not self.running:
                break
            here = [j for j in waiting if self.arrived(j)]
            if here and len(self.running) < self.workers and self.room_for_one(here[0]):
                gpu = self.pick_gpu()
                job = self.first_that_fits(here, gpu) if gpu is not None else None
                if job:
                    self.start(job, gpu)
            time.sleep(POLL_SECONDS)
        for process in self.running:
            process.wait()
        self.collect()
        failed = [
            k for k, n in self.attempts.items() if not self.done({"model": k[0], "name": k[1]})
        ]
        self.say(f"finished; {len(failed)} jobs without a result: {failed}")
        self.save()
        return 1 if failed or self.unsaved else 0

    def first_that_fits(self, waiting: "list[dict]", gpu: int) -> "dict | None":
        """The next job; on a GPU of our own, the next one its memory still has room for."""
        if not self.alone:
            return waiting[0]
        if self.memory is None:
            self.memory = {int(i): float(mb) / 1024 for i, mb in smi("gpu=index,memory.total")}
        taken = [
            GPU_GB.get(j["model"], OTHER_GPU_GB) for j, g, *_ in self.running.values() if g == gpu
        ]
        left = self.memory[gpu] - sum(taken)
        fits = (j for j in waiting if GPU_GB.get(j["model"], OTHER_GPU_GB) <= left)
        return next(fits, None if taken else waiting[0])

    def room_for_one(self, job: dict) -> bool:
        def needs(started: dict) -> float:
            return START_RAM_GB.get(started["model"].removesuffix("-fine-tuned"), JOB_RAM_GB)

        # A job that has just started has not taken its memory yet: count it in full.
        fresh = sum(needs(j) for j, *_, t in self.running.values() if time.time() - t < 60)
        return not self.running or ram_left_gb() > needs(job) + fresh


def lock_final(root: Path, index: dict, only: "set[str] | None") -> None:
    """The first final run writes down exactly what it scores. A later one may only finish it."""
    marker = root / "runs" / "LOCKED_RUN.json"
    listed = sorted(f"{j['model']}/{j['name']}" for j in final_jobs(root, index, only))
    tests = {s: v["rows"] for s, v in index["splits"].items() if s.startswith("locked_")}
    if marker.exists():
        if json.loads(marker.read_text(encoding="utf-8"))["runs"] != listed:
            sys.exit("The locked tests were already used for a different list of models.")
        return
    content = {"started": time.strftime("%Y-%m-%dT%H:%M:%S%z"), "runs": listed, "tests": tests}
    marker.write_text(json.dumps(content, indent=1) + "\n", encoding="utf-8")


def only_one_runner(root: Path):
    """Held until the process ends, so two runners never share the GPUs."""
    handle = (root / "runs" / "runner.lock").open("w")
    if os.name == "posix":
        import fcntl

        try:
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            sys.exit("Another runner is already working in this folder.")
    return handle


def status(root: Path) -> int:
    index = json.loads((root / "tokens" / "index.json").read_text(encoding="utf-8"))
    print(f"{'model':32}{'trials':>8}{'seeds':>8}{'v4 data':>9}{'best lr':>9}{'dev TPR':>9}")
    for name, spec in index["models"].items():
        found = [
            result(root, name, p.parent.name) for p in (root / "runs" / name).glob("*/result.json")
        ]
        of = {k: [r for r in found if r["job"]["kind"] == k] for k in ("tune", "seed", "v4data")}
        shown = of["seed"] or [r for r in found if r["job"]["kind"] == "score"]
        tpr = [r["development"]["mean_tpr"] for r in shown]
        lr = f"{of['seed'][0]['job']['lr']:g}" if of["seed"] else "-"
        mean = f"{100 * sum(tpr) / len(tpr):.1f}%" if tpr else "-"
        trained = spec["group"] == "fine_tune"
        counts = [len(of[k]) if trained else "-" for k in ("tune", "seed", "v4data")]
        print(f"{name:32}{counts[0]:>8}{counts[1]:>8}{counts[2]:>9}{lr:>9}{mean:>9}")
    log = root / "runs" / "progress.log"
    if log.exists():
        print("\n" + "\n".join(log.read_text(encoding="utf-8").splitlines()[-8:]))
    follow(root)
    return 0


def follow(root: Path) -> None:
    """Run the command left for after the training, once. Its failure is shown, never raised: the
    notebook still has to save the training's results and free the GPU."""
    waiting = root / "after.json"
    if not waiting.exists():
        return
    try:
        lock = only_one_runner(root)
    except SystemExit:
        return  # the training is still running, and someone only looks at the status
    command = json.loads(waiting.read_text(encoding="utf-8"))
    waiting.unlink()
    lock.close()
    print("\nThe training is over. Next: " + " ".join(command), flush=True)
    code = subprocess.run(command).returncode
    print(f"That ended with exit code {code}", flush=True)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("command", choices=("run", "status", "final"))
    parser.add_argument("--root", type=Path, required=True)
    parser.add_argument("--models", type=Path, help="starting weights (default: DIR/models)")
    parser.add_argument("--gpus", help="comma-separated GPU numbers we may use, and no others")
    parser.add_argument("--workers", type=int, help="jobs at the same time (default: CPU quota)")
    parser.add_argument("--only", nargs="*", help="only these models (default: all)")
    parser.add_argument("--alone", action="store_true", help="nobody else uses this machine")
    parser.add_argument("--mps", action="store_true", help="share each GPU with NVIDIA's MPS")
    parser.add_argument(
        "--wait", action="store_true", help="models of --only may arrive while this runs"
    )
    parser.add_argument("--keep", type=Path, help="copy finished jobs here, and resume from here")
    args = parser.parse_args()
    root = args.root.resolve()
    (root / "runs").mkdir(parents=True, exist_ok=True)
    if args.command == "status":
        return status(root)
    if not args.gpus:
        parser.error("--gpus is needed: name only the GPUs nobody else uses")
    lock = only_one_runner(root)
    if args.keep:
        (args.keep / "results").mkdir(parents=True, exist_ok=True)
        print(f"{restore(root, args.keep, args.command == 'final')} finished jobs in {args.keep}")
    gpus = [int(g) for g in args.gpus.split(",")]
    models = (args.models or root / "models").resolve()
    index = json.loads((root / "tokens" / "index.json").read_text(encoding="utf-8"))
    missing = missing_here(index, models, root / "tokens")
    if args.wait and not args.only:
        parser.error("--wait needs --only: the models to wait for")
    absent = set() if args.wait else set(args.only or ()) & missing
    if unknown := absent or set(args.only or ()) - set(index["models"]):
        sys.exit(f"not on this machine: {sorted(unknown)}")
    only = set(args.only) if args.only else set(index["models"]) - missing
    if not only:
        sys.exit(f"no starting weights in {models}")
    runner = Runner(
        root,
        models,
        gpus,
        args.workers or cpu_quota(),
        args.command == "final",
        only,
    )
    runner.alone, runner.keep, runner.wait = args.alone, args.keep, args.wait
    if args.mps:
        runner.shared = {g: share_gpu(g) for g in gpus}
    if args.keep:  # finished here, but the copy failed last time
        file = "final.json" if runner.final else "result.json"
        for done in (root / "runs").glob(f"*/*/{file}"):
            model, name = done.parts[-3:-1]
            if not (args.keep / "results" / model / name / file).exists():
                runner.unsaved.append({"model": model, "name": name})
        runner.save()
    if runner.final:
        lock_final(root, runner.index, runner.only)
        runner.save()  # the record of what was scored has to survive the machine
    if missing and not args.only:
        runner.say(f"left out, not on this machine: {sorted(missing)}")
    code = runner.loop()
    lock.close()
    return code


if __name__ == "__main__":
    raise SystemExit(main())
