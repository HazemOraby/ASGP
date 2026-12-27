"""Copy the v5 training files to the server, and bring the results back (ASGP-6).

    python ai/scripts/v5_copy.py list                          # what would be copied, no connection
    python ai/scripts/v5_copy.py send  --host USER@HOST --key KEYFILE
    python ai/scripts/v5_copy.py fetch --host USER@HOST --key KEYFILE

``send`` copies the two programs, the token files the trained models need and their starting
weights to ``~/asgp-v5`` (``--folder``). Never a text or a password: only numbers and public
weights. A file whose sha256 already matches is skipped and each file is checked after copying, so
a dropped VPN costs one file. The locked tests stay on the laptop until ``--locked`` is given, for
the final run. ``--data v6`` does the same for the v6 files, in ``~/asgp-v6``. ``fetch`` brings
back results, scores and logs, not the trained weights. Log in with an SSH key only.
"""

import argparse
import json
import subprocess
import sys
import tarfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from common import AI, data_folder  # noqa: E402
from split import file_sha256  # noqa: E402

SCRIPTS = ("v5_run.py", "v5_worker.py")
SKIP = {"README.md", "LICENSE", "NOTICE", "POOLING.json", "inference.py"}


def files_to_send(tokens: Path, locked: bool = False) -> dict[str, tuple[Path, str]]:
    """Path on the server -> (local file, sha256), small files first."""
    index = json.loads((tokens / "index.json").read_text(encoding="utf-8"))
    weights = json.loads((AI / "data" / "MODELS_v5.json").read_text(encoding="utf-8"))
    trained = [m for m in index["models"].values() if m["group"] == "fine_tune"]
    families = {m["family"] for m in trained} | {"rows"}
    found = {name: AI / "scripts" / name for name in SCRIPTS}
    known: dict[str, str] = {}
    found["tokens/index.json"] = tokens / "index.json"
    for name, digest in index["files"].items():
        if name.split("/")[0] in families and (locked or "/locked_" not in name):
            found[f"tokens/{name}"] = tokens / name
            known[f"tokens/{name}"] = digest
    folders = {m["folder"] for m in trained}
    for entry in weights.values():
        folder = entry["repo"].replace("/", "--")
        for name, d in entry["files"].items() if folder in folders else ():
            if name not in SKIP:
                found[f"models/{folder}/{name}"] = AI / "models" / folder / name
                known[f"models/{folder}/{name}"] = d["sha256"]
    order = sorted(found, key=lambda n: found[n].stat().st_size)
    return {n: (found[n], known.get(n) or file_sha256(found[n])) for n in order}


class Server:
    def __init__(self, host: str, key: Path, folder: str):
        self.host, self.folder = host, folder
        self.options = ["-i", str(key), "-o", "BatchMode=yes", "-o", "ConnectTimeout=15"]
        self.options += ["-o", "ServerAliveInterval=20", "-C"]

    def run(self, command: str, **kwargs) -> subprocess.CompletedProcess:
        return subprocess.run(["ssh", *self.options, self.host, command], check=True, **kwargs)

    def hashes(self) -> dict[str, str]:
        command = f"mkdir -p -m 700 {self.folder} && cd {self.folder} && "
        command += "find . -path ./runs -prune -o -type f ! -name '*.part' -print0"
        command += " | xargs -0 -r sha256sum"
        text = self.run(command, capture_output=True, text=True).stdout
        pairs = (line.split("  ./", 1) for line in text.splitlines())
        return {name: digest for digest, name in pairs}

    def send(self, local: Path, name: str, digest: str) -> None:
        target = f"{self.folder}/{name}"
        self.run(f"mkdir -p '{Path(target).parent.as_posix()}'")
        command = ["scp", "-q", *self.options, str(local), f"{self.host}:{target}.part"]
        subprocess.run(command, check=True)
        check = f"echo '{digest}  {target}.part' | sha256sum -c --quiet && mv '{target}.part' "
        self.run(check + f"'{target}'")


def send(server: Server, tokens: Path, locked: bool) -> None:
    files = files_to_send(tokens, locked)
    there = server.hashes()
    missing = {n: f for n, f in files.items() if there.get(n) != f[1]}
    total = sum(f.stat().st_size for f, _ in missing.values())
    print(f"{len(files) - len(missing)} files already there, {len(missing)} to copy, "
          f"{total / 1e6:,.0f} MB", flush=True)  # fmt: skip
    sent = 0
    for name, (local, digest) in missing.items():
        server.send(local, name, digest)
        sent += local.stat().st_size
        print(f"{sent / total:4.0%}  {name}", flush=True)
    print("every file is there and its sha256 matches")


def keep_ours(member: tarfile.TarInfo, target: str) -> "tarfile.TarInfo | None":
    """The server's own log and locked-run record get another name, so ours are not overwritten."""
    folder, _, name = member.name.rpartition("/")
    if folder == "runs" and member.isfile():
        member = member.replace(name=f"runs/server-{name}")
    return tarfile.data_filter(member, target)


def fetch(server: Server, data: Path) -> None:
    command = f"cd {server.folder} && tar -cf - --exclude=weights --exclude='*.part' runs"
    process = subprocess.Popen(
        ["ssh", *server.options, server.host, command], stdout=subprocess.PIPE
    )
    with tarfile.open(fileobj=process.stdout, mode="r|") as archive:
        archive.extractall(data, filter=keep_ours)
    if process.wait():
        sys.exit("the copy stopped early: run fetch again")
    print(f"results are in {data / 'runs'}")


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("command", choices=("list", "send", "fetch"))
    parser.add_argument("--host", help="USER@HOST (not kept anywhere: this repository is public)")
    parser.add_argument("--key", type=Path, help="the SSH private key file")
    parser.add_argument("--data", choices=("v5", "v6"), default="v5")
    parser.add_argument("--folder", help="folder in the server's home (default: asgp-DATA)")
    parser.add_argument("--locked", action="store_true", help="also the locked tests (final run)")
    parser.add_argument("--more", action="store_true", help="fetch v6's later models")
    args = parser.parse_args()
    if args.more and (args.command, args.data) != ("fetch", "v6"):
        parser.error("--more goes with fetch --data v6")
    data = data_folder(args.data) / ("more" if args.more else "")
    if args.command == "list":
        files = files_to_send(data / "tokens", args.locked)
        for name, (local, _) in files.items():
            print(f"{local.stat().st_size / 1e6:9.1f} MB  {name}")
        print(f"{sum(f.stat().st_size for f, _ in files.values()) / 1e6:9,.0f} MB in all")
        return 0
    if not (args.host and args.key):
        parser.error("--host and --key are needed")
    server = Server(args.host, args.key, args.folder or f"asgp-{args.data}" + "-more" * args.more)
    if args.command == "send":
        send(server, data / "tokens", args.locked)
    else:
        fetch(server, data)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
