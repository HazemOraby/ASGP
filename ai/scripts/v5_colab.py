"""Run the v5 training on one Colab GPU instead of the university server (ASGP-6).

    python ai/scripts/v5_colab.py pack                 # laptop: the one file to upload
    python ai/scripts/v5_colab.py setup --root DIR --pack FILE         # Colab
    python ai/scripts/v5_colab.py speed --root DIR --keep DIR          # Colab
    python ai/scripts/v5_colab.py bring results.zip    # laptop: the results back

The notebook ``ai/notebooks/train_v5_colab.ipynb`` runs the two Colab steps and then v5_run.py.

- ``pack``: the token files of the trained models (numbers, no locked tests) in one archive.
- ``setup``: unpacks it and downloads the starting weights from Hugging Face at their pinned
  revisions. Every file's sha256 is checked.
- ``speed``: trains one of the models for half a minute with 4 to 16 copies at once, with and
  without NVIDIA's MPS (lets programs use the GPU at the same moment instead of taking turns), and
  writes down the fastest setting and how long all runs will take with it.
- ``bring``: puts the results next to the laptop's own and never overwrites a file.

The memory of the GPU does not limit how many runs fit side by side, its computing speed does: past
some number they only slow each other down. That is why the number is measured.
"""

import argparse
import hashlib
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
PACK = AI / "data" / "v5" / "asgp-v5-tokens.tar.gz"
MODEL = "wolf-defender-small-fine-tuned"  # average cost, and 16 copies fit in 80 GB
BASELINE = "deberta-v3-small"
MEASURE_SECONDS = 30
START_SECONDS = 240
MPS = {"CUDA_MPS_PIPE_DIRECTORY": "/tmp/asgp-mps", "CUDA_MPS_LOG_DIRECTORY": "/tmp/asgp-mps-log"}
WORTH_IT = 1.05  # more copies or MPS must be at least this much faster to be chosen


def sha256(path: Path) -> str:
    with path.open("rb") as handle:
        return hashlib.file_digest(handle, "sha256").hexdigest()


# --- laptop: pack and bring ---


def pack(target: Path) -> None:
    from v5_copy import files_to_send

    files = {n: f for n, f in files_to_send().items() if n.startswith("tokens/")}
    part = target.with_suffix(".part")
    with tarfile.open(part, "w:gz", compresslevel=6) as archive:
        for name, (local, digest) in files.items():
            if sha256(local) != digest:
                sys.exit(f"{name} changed since v5_prepare.py wrote it")
            archive.add(local, name)
    part.replace(target)
    print(f"{target}: {len(files)} files, {target.stat().st_size / 1e6:,.0f} MB")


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


def needed_weights(index: dict, pinned: dict) -> "list[tuple[str, str, str, str]]":
    """(folder, file name, address, sha256) of every starting weight the training needs."""
    folders = {m["folder"] for m in index["models"].values() if m["group"] == "fine_tune"}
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
    pinned = json.loads((AI / "data" / "MODELS_v5.json").read_text(encoding="utf-8"))
    for folder, name, address, digest in needed_weights(index, pinned):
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
    """All 74 runs at this speed. An upper estimate: a run may stop after two of three epochs."""
    trained = [n for n, m in index["models"].items() if m["group"] == "fine_tune"]
    cost = {n: v5_run.COST.get(n, 1.0) for n in trained}
    runs = len(index["training"]["learning_rates"]) + index["seeds"]
    general = [c for n, c in cost.items() if "tuned" not in n and n != BASELINE]
    work = runs * sum(cost.values()) * windows["v5"]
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


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("command", choices=("pack", "setup", "speed", "bring"))
    parser.add_argument("archive", nargs="?", type=Path, help="results.zip, for bring")
    parser.add_argument("--root", type=Path)
    parser.add_argument("--pack", type=Path, default=PACK)
    parser.add_argument("--keep", type=Path)
    parser.add_argument("--copies", type=int, nargs="+", default=[4, 8, 12, 16])
    args = parser.parse_args()
    if args.command == "pack":
        pack(args.pack)
    elif args.command == "bring":
        if not args.archive:
            parser.error("name the results.zip")
        print(f"{bring(args.archive, AI / 'data' / 'v5' / 'runs')} new results")
    elif not args.root:
        parser.error("--root is needed")
    elif args.command == "setup":
        setup(args.root, args.pack)
    else:
        speed(args.root, args.keep or args.root, args.copies)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
