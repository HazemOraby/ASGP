"""Run the v5 or v6 training on one Colab GPU instead of the university server (ASGP-6).

    python ai/scripts/v5_colab.py pack                 # laptop: the one file to upload
    python ai/scripts/v5_colab.py setup --root DIR --pack FILE         # Colab
    python ai/scripts/v5_colab.py speed --root DIR --keep DIR          # Colab
    python ai/scripts/v5_colab.py bring results.zip    # laptop: the results back

    python ai/scripts/v5_colab.py pack-final           # laptop: the locked tests, for the final run
    python ai/scripts/v5_colab.py setup-final --root DIR --pack FILE   # Colab
    python ai/scripts/v5_colab.py wait --root DIR --keep DIR --weights DIR DIR     # Colab
    python ai/scripts/v5_colab.py final-after --root DIR --keep DIR --weights DIR DIR   # Colab

The notebook ``ai/notebooks/train_v5_colab.ipynb`` runs the two Colab steps and then v5_run.py.
``ai/notebooks/final_v5_colab.ipynb`` waits for the training and then runs the locked tests once.

The laptop commands take ``--data v6``; ``train_v6_colab.ipynb`` is its notebook.

- ``pack``: the token files of the trained models (numbers, no locked tests) in one archive, with
  the programs that read them, so the training needs nothing from GitHub.
- ``setup``: unpacks it and downloads the starting weights from Hugging Face at their pinned
  revisions. Every file's sha256 is checked.
- ``speed``: trains one of the models for half a minute with 4 to 16 copies at once, with and
  without NVIDIA's MPS (lets programs use the GPU at the same moment instead of taking turns), and
  writes down the fastest setting and how long all runs will take with it.
- ``bring``: puts the results next to the laptop's own and never overwrites a file.
- ``pack-final`` and ``setup-final``: the same two steps for the locked tests, for the trained
  models and the ready-made ones pinned in MODELS_v5.json (READY_MADE). v4, ProtectAI v2, Prompt
  Guard 2 (its download needs an account) and the simple models are scored on the laptop.
- ``wait``: collects the trained weights, and returns only when every training run is finished.
- ``final-after``: for one GPU session instead of two. Run in the training session's terminal, it
  prepares the final run next to the training and leaves the command ``final-now`` for the training
  notebook's last step (see ``status`` in v5_run.py).

The memory of the GPU does not limit how many runs fit side by side, its computing speed does: past
some number they only slow each other down. That is why the number is measured.
"""

import argparse
import hashlib
import io
import json
import os
import shutil
import subprocess
import sys
import tarfile
import time
import urllib.request
import zipfile
from pathlib import Path

import v5_run

AI = Path(__file__).resolve().parents[1]
CODE = ("scripts/v5_run.py", "scripts/v5_worker.py", "scripts/v5_colab.py", "data/MODELS_v5.json")
MODEL = "wolf-defender-small-fine-tuned"  # average cost, and 16 copies fit in 80 GB
BASELINE = "deberta-v3-small"
MEASURE_SECONDS = 30
START_SECONDS = 240
MPS = {"CUDA_MPS_PIPE_DIRECTORY": "/tmp/asgp-mps", "CUDA_MPS_LOG_DIRECTORY": "/tmp/asgp-mps-log"}
WORTH_IT = 1.05  # more copies or MPS must be at least this much faster to be chosen
FINAL_PACK = "asgp-v5-final.tar.xz"
OLDER_PACK = "asgp-v5-models-v6-tests.tar.xz"
READY_MADE = ("horizon-labs-small", "wolf-defender-small", "piguard")
FINAL_WORKERS = 8  # with MPS, the fastest setting measured for training on the A100
WAIT_SECONDS = 60
WAIT_HOURS = 5


def sha256(path: Path) -> str:
    with path.open("rb") as handle:
        return hashlib.file_digest(handle, "sha256").hexdigest()


# --- laptop: pack and bring ---


def pack(data: Path, target: Path) -> None:
    from v5_copy import files_to_send

    files = {n: f for n, f in files_to_send(data / "tokens").items() if n.startswith("tokens/")}
    part = target.with_suffix(".part")
    with tarfile.open(part, "w:gz", compresslevel=6) as archive:
        for name in CODE:
            archive.add(AI / name, f"code/ai/{name}")
        for name, (local, digest) in files.items():
            if sha256(local) != digest:
                sys.exit(f"{name} changed since v5_prepare.py wrote it")
            archive.add(local, name)
    part.replace(target)
    print(f"{target}: {len(files)} files, {target.stat().st_size / 1e6:,.0f} MB")


def final_models(index: dict) -> "list[str]":
    """The models whose locked tests run on Colab."""
    return [n for n, m in index["models"].items() if m["group"] == "fine_tune" or n in READY_MADE]


def final_files(index: dict) -> "list[str]":
    families = {index["models"][n]["family"] for n in final_models(index)} | {"rows"}
    return [n for n in index["files"] if n.split("/")[0] in families and "/locked_" in n]


def pack_final(data: Path, target: Path) -> None:
    index = json.loads((data / "tokens" / "index.json").read_text(encoding="utf-8"))
    names = final_files(index)
    part = target.with_suffix(".part")
    with tarfile.open(part, "w:xz", preset=1) as archive:
        archive.add(data / "tokens" / "index.json", "tokens/index.json")
        for name in names:
            if sha256(data / "tokens" / name) != index["files"][name]:
                sys.exit(f"{name} changed since v5_prepare.py wrote it")
            archive.add(data / "tokens" / name, f"tokens/{name}")
        for model in READY_MADE:  # their development results, which the final run asks for
            name = f"runs/{model}/as-is/result.json"
            archive.add(data / name, name)
    part.replace(target)
    print(f"{target}: {len(names)} token files, {target.stat().st_size / 1e6:,.0f} MB")


def pack_older(old: Path, new: Path, target: Path) -> None:
    """The v5-trained models on v6's locked tests: those tests, v5's results and the programs.

    The trained weights are not in it: they are in Drive since v5's training."""
    index = json.loads((new / "tokens" / "index.json").read_text(encoding="utf-8"))
    before = json.loads((old / "tokens" / "index.json").read_text(encoding="utf-8"))
    trained = {n: m for n, m in before["models"].items() if m["group"] == "fine_tune"}
    index = index | {"models": trained, "old_data_runs": False}
    names = final_files(index)
    index["files"] = {n: index["files"][n] for n in names}
    results = [p for n in trained for kind in ("tune", "seed")
               for p in sorted((old / "runs" / n).glob(f"{kind}-*/result.json"))]  # fmt: skip
    part = target.with_suffix(".part")
    with tarfile.open(part, "w:xz", preset=1) as archive:
        for name in CODE:
            archive.add(AI / name, f"code/ai/{name}")
        text = json.dumps(index).encode()
        entry = tarfile.TarInfo("tokens/index.json")
        entry.size = len(text)
        archive.addfile(entry, io.BytesIO(text))
        for name in names:
            if sha256(new / "tokens" / name) != index["files"][name]:
                sys.exit(f"{name} changed since v5_prepare.py wrote it")
            archive.add(new / "tokens" / name, f"tokens/{name}")
        for path in results:
            archive.add(path, path.relative_to(old).as_posix())
    part.replace(target)
    print(f"{target}: {len(trained)} models, {len(names)} token files, {len(results)} results, "
          f"{target.stat().st_size / 1e6:,.0f} MB")  # fmt: skip


def bring(archive: Path, runs: Path) -> int:
    """Unpack results into ``runs``. Colab's log and locked-run record get another name."""
    count = 0
    with zipfile.ZipFile(archive) as opened:
        for entry in opened.infolist():
            path = Path(entry.filename)
            if entry.is_dir():
                continue
            if path.is_absolute() or ".." in path.parts:
                sys.exit(f"unexpected path in the archive: {entry.filename}")
            target = runs / path if len(path.parts) > 1 else runs / f"colab-{path.name}"
            if target.exists() and len(path.parts) > 1:
                continue
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(opened.read(entry))
            count += path.name in ("result.json", "final.json")
    return count


# --- Colab: files ---


def needed_weights(
    index: dict, pinned: dict, models: "tuple[str, ...]" = ()
) -> "list[tuple[str, str, str, str]]":
    """(folder, file name, address, sha256) of the weights of these models, or of every starting
    weight the training needs."""
    chosen = {n: m for n, m in index["models"].items() if n in models} or index["models"]
    folders = {m["folder"] for m in chosen.values() if models or m["group"] == "fine_tune"}
    found = []
    for entry in pinned.values():
        folder = entry["repo"].replace("/", "--")
        for name, details in entry["files"].items() if folder in folders else ():
            if name.endswith((".md", ".py")) or name in ("LICENSE", "NOTICE", "POOLING.json"):
                continue
            address = f"https://huggingface.co/{entry['repo']}/resolve/{entry['revision']}/{name}"
            found.append((folder, name, address, details["sha256"]))
    return found


def setup(root: Path, archive: Path) -> None:
    root.mkdir(parents=True, exist_ok=True)
    with tarfile.open(archive) as opened:
        opened.extractall(root, filter="data")
    index = json.loads((root / "tokens" / "index.json").read_text(encoding="utf-8"))
    files = [p for p in (root / "tokens").rglob("*") if p.is_file() and p.name != "index.json"]
    for path in files:
        name = path.relative_to(root / "tokens").as_posix()
        if name.split("/")[-1].startswith("locked_"):
            sys.exit(f"{name}: the locked tests do not belong in this archive")
        if sha256(path) != index["files"].get(name):
            sys.exit(f"{name} is damaged: upload the archive again")
    families = {m["family"] for m in index["models"].values() if m["group"] == "fine_tune"}
    there = {p.relative_to(root / "tokens").as_posix() for p in files}
    absent = [n for n in index["files"] if n.split("/")[0] in families | {"rows"}
              and "/locked_" not in n and n not in there]  # fmt: skip
    if absent:
        sys.exit(f"{len(absent)} token files are missing from the archive, for example {absent[0]}")
    print(f"{len(files)} token files unpacked and checked", flush=True)
    download(root, index)


def download(root: Path, index: dict, models: "tuple[str, ...]" = ()) -> None:
    pinned = json.loads((AI / "data" / "MODELS_v5.json").read_text(encoding="utf-8"))
    for folder, name, address, digest in needed_weights(index, pinned, models):
        path = root / "models" / folder / name
        if path.exists() and sha256(path) == digest:
            continue
        path.parent.mkdir(parents=True, exist_ok=True)
        part = path.with_name(path.name + ".part")
        with urllib.request.urlopen(address, timeout=60) as answer, part.open("wb") as out:
            shutil.copyfileobj(answer, out, 1 << 20)
        if sha256(part) != digest:
            sys.exit(f"{folder}/{name} is not the pinned file")
        part.replace(path)
        print(f"downloaded and checked {folder}/{name}", flush=True)


# --- Colab: the final run ---


def setup_final(root: Path, archive: Path) -> None:
    root.mkdir(parents=True, exist_ok=True)
    with tarfile.open(archive) as opened:
        opened.extractall(root, filter="data")
    index = json.loads((root / "tokens" / "index.json").read_text(encoding="utf-8"))
    names = final_files(index)
    for name in names:
        path = root / "tokens" / name
        if not path.exists() or sha256(path) != index["files"][name]:
            sys.exit(f"{name} is missing or damaged: upload the archive again")
    print(f"{len(names)} token files of the locked tests unpacked and checked", flush=True)
    if ready := tuple(n for n in READY_MADE if n in index["models"]):
        download(root, index, ready)
    models = final_models(index)
    for name in models:  # a trained model brings its own weights; the runner looks for this folder
        (root / "models" / index["models"][name]["folder"]).mkdir(parents=True, exist_ok=True)
    memory = float(v5_run.smi("gpu=memory.total")[0][0]) / 1024
    workers = max(1, min(FINAL_WORKERS, int(memory // 9)))
    plan = {"models": models, "workers": workers, "mps": workers > 1 and start_mps()}
    (root / "plan.json").write_text(json.dumps(plan), encoding="utf-8")
    print(f"{len(models)} models, {workers} at once, MPS {plan['mps']}", flush=True)


def whole(path: Path) -> bool:
    """A safetensors file says how long it is, so a copy that is not finished shows."""
    if not path.exists() or path.stat().st_size < 8:
        return False
    with path.open("rb") as handle:
        header = int.from_bytes(handle.read(8), "little")
        if path.stat().st_size < 8 + header:
            return False
        tensors = json.loads(handle.read(header))
    ends = [t["data_offsets"][1] for n, t in tensors.items() if n != "__metadata__"]
    return path.stat().st_size == 8 + header + max(ends, default=0)


def collect_weights(root: Path, places: "list[Path]") -> int:
    """Copy every trained model that is complete in one of the places. Returns how many we have."""
    for place in places:
        for marker in sorted(place.glob("*/*/complete")):
            model, name = marker.parts[-3:-1]
            target = root / "runs" / model / name / "weights"
            if target.exists() or not whole(marker.parent / "model.safetensors"):
                continue
            part = target.with_name("weights.part")
            shutil.rmtree(part, ignore_errors=True)
            shutil.copytree(marker.parent, part, ignore=lambda *_: ["complete"])
            if whole(part / "model.safetensors") and (part / "config.json").exists():
                part.replace(target)
    return len(list((root / "runs").glob("*/*/weights")))


def still_missing(root: Path, index: dict, models: "set[str]") -> "str | None":
    """Why the final run can't start yet, or None."""
    try:
        listed = v5_run.final_jobs(root, index, models)
    except SystemExit as reason:
        return str(reason)
    absent = [
        f"{j['model']}/{j['name']}"
        for j in listed
        if index["models"][j["model"]]["group"] == "fine_tune"
        and not (root / "runs" / j["model"] / j["name"] / "weights").is_dir()
    ]
    return f"no weights yet for {len(absent)} runs, for example {absent[0]}" if absent else None


def final_after(root: Path, keep: Path, places: "list[Path]") -> None:
    """Prepare the final run beside a training that is still running in ``root``."""
    final = root.with_name(f"{root.name}-final")
    setup_final(final, keep / FINAL_PACK)
    index = json.loads((final / "tokens" / "index.json").read_text(encoding="utf-8"))
    print("copying the trained models that are ready, a few minutes", flush=True)
    v5_run.restore(final, keep, weights=False)
    count = collect_weights(final, places)
    command = [sys.executable, str(Path(__file__).resolve()), "final-now", "--root", str(final)]
    command += ["--keep", str(keep), "--weights", *map(str, places)]
    (root / "after.json").write_text(json.dumps(command), encoding="utf-8")
    print(f"{count} trained models here. Still to come: "
          f"{still_missing(final, index, set(final_models(index)))}")  # fmt: skip
    print("READY: the final test starts by itself when the training ends.", flush=True)


def final_now(root: Path, keep: Path, places: "list[Path]") -> None:
    """The final run and its archive in ``keep``. The training is over, so nothing is waited for
    except Drive."""
    wait(root, keep, places, hours=0.2)
    plan = json.loads((root / "plan.json").read_text(encoding="utf-8"))
    command = [sys.executable, str(Path(v5_run.__file__).resolve()), "final", "--root", str(root)]
    command += ["--gpus", "0", "--alone", "--workers", str(plan["workers"])]
    command += ["--keep", str(keep / "final"), "--only", *plan["models"]]
    code = subprocess.run(command, env=os.environ | (MPS if plan["mps"] else {})).returncode
    if (keep / "final" / "results").is_dir():
        made = shutil.make_archive(str(root / "final_results"), "zip", keep / "final" / "results")
        shutil.copyfile(made, keep / "final_results.zip")
        print(f"Saved to {keep / 'final_results.zip'}", flush=True)
    sys.exit(code)


def wait(root: Path, keep: Path, places: "list[Path]", hours: float = WAIT_HOURS) -> None:
    """Return when every training run is finished and its weights are here."""
    index = json.loads((root / "tokens" / "index.json").read_text(encoding="utf-8"))
    models, said, limit = set(final_models(index)), None, time.time() + hours * 3600
    (root / "runs").mkdir(parents=True, exist_ok=True)
    while True:
        try:
            v5_run.restore(root, keep, weights=False)
            count = collect_weights(root, places)
            reason = still_missing(root, index, models)
        except (OSError, ValueError) as error:  # Drive hiccups, or a file that is still arriving
            count, reason = 0, f"Drive: {error}"
        if (count, reason) != said:
            said = (count, reason)
            state = f"Waiting: {reason}" if reason else "Everything is here."
            print(f"{time.strftime('%H:%M:%S')} {count} trained models here. {state}", flush=True)
        if reason is None:
            return
        if time.time() > limit:
            sys.exit(f"The training did not finish within {hours} hours. Nothing was scored.")
        time.sleep(WAIT_SECONDS)


# --- Colab: how many runs at once ---


def rate(records: "list[dict]", ready: float, stop: float) -> float:
    """Windows per second of all copies together, while every one of them was running."""
    total = 0.0
    for record in records:
        inside = [t for t in record["times"] if ready <= t[0] <= stop]
        if len(inside) < 2:
            return 0.0
        total += (inside[-1][1] - inside[0][1]) / (inside[-1][0] - inside[0][0])
    return total


def try_copies(root: Path, copies: int, env: dict) -> "tuple[float, list[dict]]":
    """Speed with this many copies at once; 0 if one of them fails or does not start in time."""
    folder = root / "speed"
    shutil.rmtree(folder, ignore_errors=True)
    folder.mkdir(parents=True)
    processes = []
    for number in range(copies):
        job = {"model": MODEL, "kind": "speed", "name": str(number), "seed": 0, "lr": 2e-5}
        command = [sys.executable, str(v5_run.WORKER), "--root", str(root)]
        command += ["--job", json.dumps(job | {"folder": str(folder)})]
        with (folder / f"{number}.log").open("w") as log:
            processes.append(
                subprocess.Popen(command, env=os.environ | v5_run.ONE_THREAD | env,
                                 stdout=log, stderr=subprocess.STDOUT)
            )  # fmt: skip
    try:
        limit = time.time() + START_SECONDS
        while len(list(folder.glob("*.ready"))) < copies:
            if time.time() > limit or any(p.poll() is not None for p in processes):
                return 0.0, []
            time.sleep(0.5)
        ready = time.time()
        time.sleep(MEASURE_SECONDS)
        stop = time.time()
        (folder / "stop").write_text("", encoding="utf-8")
        for process in processes:
            if process.wait(timeout=60):
                return 0.0, []
    except subprocess.TimeoutExpired:
        return 0.0, []
    finally:
        for process in processes:
            if process.poll() is None:
                process.kill()
                process.wait()
    records = [json.loads((folder / f"{n}.json").read_text()) for n in range(copies)]
    return rate(records, ready, stop), records


def why_not(folder: Path) -> str:
    """The error of the copy that failed, if there is one."""
    for log in sorted(folder.glob("*.log")):
        lines = log.read_text(encoding="utf-8", errors="replace").strip().splitlines()
        if any(line.startswith("Traceback") for line in lines):
            return lines[-1][:300]
    return "too slow or no answer in time"


def start_mps() -> bool:
    """Start NVIDIA's sharing service. False if this machine does not have or allow it."""
    if not shutil.which("nvidia-cuda-mps-control"):
        return False
    if ask_mps("get_server_list") is not None:
        return True  # still running from before: a second start would fail
    for folder in MPS.values():
        Path(folder).mkdir(parents=True, exist_ok=True)
    try:
        subprocess.run(["nvidia-cuda-mps-control", "-d"], env=os.environ | MPS, timeout=20,
                       capture_output=True, check=True)  # fmt: skip
    except (OSError, subprocess.SubprocessError):
        return False
    return True


def ask_mps(question: str) -> "str | None":
    """The answer of the sharing service, or None if it is not running."""
    try:
        answer = subprocess.run(["nvidia-cuda-mps-control"], input=question + "\n", text=True,
                                env=os.environ | MPS, timeout=20, capture_output=True)  # fmt: skip
    except (OSError, subprocess.SubprocessError):
        return None
    return None if answer.returncode else answer.stdout


def mps_used() -> bool:
    """A program that can't reach the service runs without it and says nothing, so ask."""
    return any(line.strip().isdigit() for line in (ask_mps("get_server_list") or "").splitlines())


def stop_mps() -> None:
    try:
        subprocess.run(["nvidia-cuda-mps-control"], input="quit\n", text=True, timeout=30,
                       env=os.environ | MPS, capture_output=True)  # fmt: skip
    except (OSError, subprocess.SubprocessError):
        pass


def hours(index: dict, windows: dict, speed: float) -> float:
    """All runs at this speed. An upper estimate: a run may stop after two of three epochs."""
    trained = [n for n, m in index["models"].items() if m["group"] == "fine_tune"]
    cost = {n: v5_run.COST.get(n, 1.0) for n in trained}
    runs = len(index["training"]["learning_rates"]) + index["seeds"]
    general = [c for n, c in cost.items() if "tuned" not in n and n != BASELINE]
    work = runs * sum(cost.values()) * windows["v5"]
    if index.get("old_data_runs", True):
        work += index["seeds"] * (cost[BASELINE] + max(general)) * windows["v4"]
    work *= index["training"]["epochs"] * 1.1  # scoring and loading
    return work / (speed * cost[MODEL]) / 3600


def fastest(tried: "list[dict]") -> dict:
    """The fastest setting, but a simpler one if the difference is within the noise."""
    best = tried[0]
    for option in tried[1:]:
        if option["speed"] > best["speed"] * WORTH_IT:
            best = option
    return best


def speed(root: Path, keep: Path, copies: "list[int]") -> None:
    gpu = v5_run.smi("gpu=name")[0][0]
    saved = keep / "speed.json"
    if saved.exists():
        known = json.loads(saved.read_text(encoding="utf-8"))
        if known["gpu"] == gpu and known["cpus"] == os.cpu_count():
            chosen = known["chosen"]
            if chosen["mps"] and not start_mps():
                chosen["mps"] = False
            (root / "speed.json").write_text(json.dumps(known), encoding="utf-8")
            print(f"measured before on this kind of machine: {chosen}")
            return
    index = json.loads((root / "tokens" / "index.json").read_text(encoding="utf-8"))
    tried, windows = [], {}
    print(f"{gpu}, {os.cpu_count()} CPU threads", flush=True)
    for mps in (False, True):
        if mps and not start_mps():
            print("MPS is not available here", flush=True)
            break
        before = 0.0
        # Without MPS the largest number, and with it the smallest, are not worth the time.
        for number in copies[1:] if mps else copies[:-1] or copies:
            value, records = try_copies(root, number, MPS if mps else {})
            if mps and value and not mps_used():
                print("MPS is not used by the programs here", flush=True)
                break
            label = f"{number:3} at once{', MPS' if mps else ''}"
            if not value:
                print(f"{label}: not used, {why_not(root / 'speed')}", flush=True)
                continue
            windows = records[0]["windows"]
            if value < before:
                print(f"{label}: {value:7.1f} windows/s, slower: no need to try more", flush=True)
                break
            before = value
            tried.append({"workers": number, "mps": mps, "speed": round(value, 1)})
            print(f"{label}: {value:7.1f} windows/s, all runs in about "
                  f"{hours(index, windows, value):.1f} hours", flush=True)  # fmt: skip
    if not tried:
        log = (root / "speed" / "0.log").read_text(encoding="utf-8")
        sys.exit("no setting worked. The last program said:\n" + log[-3000:])
    chosen = fastest(tried)
    if not chosen["mps"]:
        stop_mps()
    record = {"gpu": gpu, "cpus": os.cpu_count(), "tried": tried, "chosen": chosen,
              "hours": round(hours(index, windows, chosen["speed"]), 1)}  # fmt: skip
    for path in (root / "speed.json", saved):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(record, indent=1) + "\n", encoding="utf-8")
    shutil.rmtree(root / "speed", ignore_errors=True)
    print(f"chosen: {chosen}, about {record['hours']} hours for all runs")


COMMANDS = ("pack", "setup", "speed", "bring")
COMMANDS += ("pack-older", "pack-final", "setup-final", "wait", "final-after", "final-now")


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("command", choices=COMMANDS)
    parser.add_argument("archive", nargs="?", type=Path, help="results.zip, for bring")
    parser.add_argument("--data", choices=("v5", "v6"), default="v5", help="laptop commands")
    parser.add_argument("--root", type=Path)
    parser.add_argument("--pack", type=Path)
    parser.add_argument("--keep", type=Path)
    parser.add_argument("--weights", type=Path, nargs="+", default=[], help="for wait")
    parser.add_argument("--copies", type=int, nargs="+", default=[4, 8, 12, 16])
    args = parser.parse_args()
    data = AI / "data" / args.data
    if args.command == "pack":
        pack(data, args.pack or data / f"asgp-{args.data}-tokens.tar.gz")
    elif args.command == "pack-final":
        pack_final(data, args.pack or data / FINAL_PACK.replace("v5", args.data))
    elif args.command == "pack-older":
        pack_older(AI / "data" / "v5", AI / "data" / "v6",
                   args.pack or AI / "data" / "v6" / OLDER_PACK)  # fmt: skip
    elif args.command == "bring":
        if not args.archive:
            parser.error("name the results.zip")
        print(f"{bring(args.archive, args.root or data / 'runs')} new results")
    elif not args.root:
        parser.error("--root is needed")
    elif args.command in ("setup", "setup-final"):
        if not args.pack:
            parser.error("--pack is needed")
        (setup if args.command == "setup" else setup_final)(args.root, args.pack)
    elif args.command in ("wait", "final-after", "final-now"):
        run = {"wait": wait, "final-after": final_after, "final-now": final_now}[args.command]
        run(args.root, args.keep, args.weights)
    else:
        speed(args.root, args.keep or args.root, args.copies)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
