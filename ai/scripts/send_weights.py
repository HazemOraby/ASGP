"""Pass the pinned weights of models_v6_more.yaml from Hugging Face to the server (ASGP-6).

    python ai/scripts/send_weights.py small      # config and tokenizer, to ai/models/
    python ai/scripts/send_weights.py send --host USER@HOST --key KEYFILE [--only NAME ...]

The server has no internet and the laptop little free space, so ``send`` passes the weights on
without storing them here. A dropped connection continues where it stopped. Every file is checked
against its sha256, and a model's folder gets its real name only when all its files are right, so
the runner there (``v5_run.py run --wait``) never sees half a model. ``small`` also writes
ai/data/MODELS_v6_more.json: the sha256 of every file, for the weights as Hugging Face states it.
"""

import argparse
import json
import subprocess
import sys
import time
import urllib.request
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from common import AI, load_config  # noqa: E402
from split import file_sha256  # noqa: E402
from v5_copy import Server  # noqa: E402

CONFIG = "models_v6_more.yaml"
MANIFEST = AI / "data" / "MODELS_v6_more.json"
WEIGHTS = "model.safetensors"
ON_SERVER = ("config.json", WEIGHTS)


def address(spec: dict, name: str) -> str:
    return f"https://huggingface.co/{spec['repo']}/resolve/{spec['revision']}/{name}"


def small(models: dict[str, dict]) -> None:
    manifest = {}
    for name, spec in models.items():
        folder = AI / "models" / spec["repo"].replace("/", "--")
        folder.mkdir(parents=True, exist_ok=True)
        files = {}
        for file in spec["files"]:
            if file == WEIGHTS:
                continue
            if not (folder / file).exists():
                with urllib.request.urlopen(address(spec, file), timeout=120) as response:  # noqa: S310
                    (folder / file).write_bytes(response.read())
            size = (folder / file).stat().st_size
            files[file] = {"bytes": size, "sha256": file_sha256(folder / file)}
        info = f"https://huggingface.co/api/models/{spec['repo']}/revision/{spec['revision']}?blobs=true"
        with urllib.request.urlopen(info, timeout=60) as response:  # noqa: S310
            listed = {s["rfilename"]: s for s in json.load(response)["siblings"]}
        files[WEIGHTS] = {
            "bytes": listed[WEIGHTS]["size"],
            "sha256": listed[WEIGHTS]["lfs"]["sha256"],
        }
        manifest[name] = {k: spec[k] for k in ("repo", "revision", "license")} | {"files": files}
    text = json.dumps(manifest, indent=2, sort_keys=True) + "\n"
    MANIFEST.write_text(text, encoding="utf-8", newline="\n")
    total = sum(m["files"][WEIGHTS]["bytes"] for m in manifest.values())
    print(f"{len(manifest)} models, {total / 1e9:.2f} GB of weights")


def there(server: Server, path: str) -> int:
    command = f"stat -c %s {server.folder}/{path} 2>/dev/null || echo 0"
    return int(server.run(command, capture_output=True, text=True).stdout)


def pass_on(server: Server, link: str, path: str, wanted: dict) -> None:
    """One file, from the internet into ``path`` on the server, continued after an interruption."""
    ssh = ["ssh", *server.options, server.host, f"cat >> {server.folder}/{path}.part"]
    while (have := there(server, f"{path}.part")) < wanted["bytes"]:
        source = subprocess.Popen(["curl", "-sfL", "-r", f"{have}-", link], stdout=subprocess.PIPE)
        subprocess.run(ssh, stdin=source.stdout)
        source.stdout.close()
        source.wait()
        time.sleep(5)
    check = f"cd {server.folder} && echo '{wanted['sha256']}  {path}.part' | sha256sum -c --quiet"
    if subprocess.run(["ssh", *server.options, server.host, check]).returncode:
        server.run(f"rm {server.folder}/{path}.part")
        sys.exit(f"{path} arrived damaged and was removed: run send again")
    server.run(f"mv {server.folder}/{path}.part {server.folder}/{path}")


def send(server: Server, models: dict[str, dict]) -> None:
    manifest = json.loads(MANIFEST.read_text(encoding="utf-8"))
    server.run(f"mkdir -p -m 700 {server.folder}/incoming {server.folder}/models")
    for name, spec in models.items():
        folder, started = spec["repo"].replace("/", "--"), time.time()
        if there(server, f"models/{folder}/{WEIGHTS}"):
            print(f"{name}: already there", flush=True)
            continue
        server.run(f"mkdir -p {server.folder}/incoming/{folder}")
        for file in ON_SERVER:
            path, wanted = f"incoming/{folder}/{file}", manifest[name]["files"][file]
            if there(server, path) != wanted["bytes"]:  # it gets this name only after the check
                pass_on(server, address(spec, file), path, wanted)
        server.run(f"mv {server.folder}/incoming/{folder} {server.folder}/models/{folder}")
        minutes = (time.time() - started) / 60
        print(f"{name}: complete and checked, {minutes:.0f} min", flush=True)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("command", choices=("small", "send"))
    parser.add_argument("--host", help="USER@HOST (not kept anywhere: this repository is public)")
    parser.add_argument("--key", type=Path)
    parser.add_argument("--folder", default="asgp-v6-more")
    parser.add_argument("--only", nargs="*")
    args = parser.parse_args()
    listed = {n: s for n, s in load_config(CONFIG)["models"].items() if "repo" in s}
    models = {n: s for n, s in listed.items() if not args.only or n in args.only}
    if unknown := set(args.only or ()) - set(listed):
        parser.error(f"unknown: {sorted(unknown)}")
    if args.command == "small":
        small(listed)
        return 0
    if not (args.host and args.key):
        parser.error("--host and --key are needed")
    send(Server(args.host, args.key, args.folder), models)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
