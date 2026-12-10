"""Set up everything to try the gateway in a real MCP host (ASGP-34), in one command.

Run it from the repository root, on the machine where the MCP host runs (Windows, macOS or
Linux; needs Python 3.11+ with the backend installed, ``pip install -e ./backend``, and Node)::

    python scripts/host_check.py              # build, install, start the backend, print configs
    python scripts/host_check.py session      # in a second terminal: a fresh session and configs

``python scripts/host_check.py`` does what a new user would, the way the README says:

1. builds the 0.1.0 wheels (``scripts/packaging.py build``) and installs them into a clean
   virtual environment outside the checkout (not the repository source);
2. installs the reference upstream ``@modelcontextprotocol/server-filesystem`` once, started
   with ``node`` (hosts that wait a fixed time for tools, see the gateway README);
3. makes a demo folder (``demo/notes.txt``) and a folder outside it (``outside/secret.txt``);
4. starts a local backend (SQLite in the work folder, the development keys from
   ``compose.yaml``), registers the tools with the admin key, drafts an intent with the agent
   key and confirms it with the user key;
5. writes ``mcp.json`` and prints the config to paste into Claude Desktop and Cursor, and the
   checklist. The backend keeps running until Ctrl+C.

A session ends after repeated blocks (``SESSION_TERMINATED_REPEATED_BLOCKS``). Then run
``python scripts/host_check.py session`` for a new one and paste the new config. Development
keys only: never point this at a shared backend.
"""

import argparse
import base64
import importlib.util
import json
import os
import platform
import shutil
import signal
import subprocess
import sys
import time
import urllib.error
import urllib.request
import venv
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
ADMIN_KEY = "dev-admin-key-change-me"
USER_KEY = "dev-user-key-change-me"
AGENT_KEY = "dev-agent-key-change-me"
API_KEYS = f"admin:ops:{ADMIN_KEY},user:reviewer:{USER_KEY},agent:demo-agent:{AGENT_KEY}"
ALLOWED = ["read_text_file", "list_directory", "list_allowed_directories", "get_file_info"]
ESCALATING = ["create_directory"]  # medium sensitivity: shows the approval flow
FORBIDDEN = ["write_file", "edit_file", "move_file"]
SERVER = "governed-filesystem"
WINDOWS = platform.system() == "Windows"


def default_work_dir() -> Path:
    base = os.environ.get("LOCALAPPDATA") if WINDOWS else None
    return (Path(base) if base else Path.home()) / "asgp-host-check"


def say(message: str) -> None:
    print(f"[host-check] {message}", flush=True)


def run(command: list[str], **kwargs: object) -> None:
    subprocess.run(command, check=True, **kwargs)  # type: ignore[call-overload]


def tool(name: str) -> str:
    found = shutil.which(name)
    if found is None:
        sys.exit(f"{name} is not on PATH; install it first")
    return found


def venv_exe(work: Path, name: str) -> Path:
    folder = work / "venv" / ("Scripts" if WINDOWS else "bin")
    return folder / (f"{name}.exe" if WINDOWS else name)


def http(method: str, url: str, key: str, body: object | None = None) -> object:
    data = json.dumps(body).encode() if body is not None else None
    request = urllib.request.Request(
        url,
        data=data,
        method=method,
        headers={"X-ASGP-Key": key, "Content-Type": "application/json"},
    )
    try:
        with urllib.request.urlopen(request, timeout=30) as response:
            return json.loads(response.read() or b"null")
    except urllib.error.HTTPError as error:
        sys.exit(f"{method} {url} -> HTTP {error.code}: {error.read()[:300]!r}")


def install_gateway(work: Path) -> None:
    # scripts/packaging.py builds with the 'build' package (not imported here: this folder's
    # packaging.py would shadow the library it needs).
    if importlib.util.find_spec("build") is None:
        sys.exit("the 'build' package is missing: pip install -r requirements-dev.txt")
    say("building the 0.1.0 wheels (scripts/packaging.py build)")
    run(
        [sys.executable, str(ROOT / "scripts" / "packaging.py"), "build"],
        cwd=ROOT,
        stdout=subprocess.DEVNULL,
    )
    wheels = sorted((ROOT / "dist").glob("asgp_*-*.whl"))
    if len(wheels) < 2:
        sys.exit("expected the asgp-sdk and asgp-gateway wheels in dist/")
    say(f"installing {', '.join(w.name for w in wheels)} into a clean venv at {work / 'venv'}")
    shutil.rmtree(work / "venv", ignore_errors=True)
    venv.EnvBuilder(with_pip=True).create(work / "venv")
    run([str(venv_exe(work, "python")), "-m", "pip", "install", "-q", *map(str, wheels)])


def install_upstream(work: Path) -> Path:
    entry = (
        work
        / "fs"
        / "node_modules"
        / "@modelcontextprotocol"
        / "server-filesystem"
        / "dist"
        / "index.js"
    )
    if not entry.exists():
        say("installing @modelcontextprotocol/server-filesystem once (npm)")
        run(
            [
                tool("npm"),
                "install",
                "--silent",
                "--prefix",
                str(work / "fs"),
                "@modelcontextprotocol/server-filesystem",
            ]
        )
    return entry


def prepare_folders(work: Path) -> Path:
    demo = work / "demo"
    demo.mkdir(parents=True, exist_ok=True)
    (demo / "notes.txt").write_text("hello from the governed folder\n", encoding="utf-8")
    (work / "outside").mkdir(exist_ok=True)
    (work / "outside" / "secret.txt").write_text("this must not be readable\n", encoding="utf-8")
    return demo


def write_gateway_config(work: Path, upstream: Path, demo: Path, base_url: str) -> Path:
    config = json.loads((ROOT / "gateway" / "example.gateway.json").read_text(encoding="utf-8"))
    config["asgp"]["base_url"] = base_url
    config["asgp"]["approval_timeout_seconds"] = 300
    config["upstreams"] = [
        {"name": "filesystem", "command": "node", "args": [upstream.as_posix(), demo.as_posix()]}
    ]
    path = work / "gateway.json"
    path.write_text(json.dumps(config, indent=2), encoding="utf-8")
    return path


def start_backend(work: Path, port: int) -> subprocess.Popen[bytes]:
    key_file = work / "intent-signing.key"
    if not key_file.exists():
        key_file.write_text(base64.b64encode(os.urandom(32)).decode(), encoding="ascii")
    env = dict(
        os.environ,
        ASGP_DATABASE_URL=f"sqlite+pysqlite:///{(work / 'asgp.db').as_posix()}",
        ASGP_AUTH_MODE="required",
        ASGP_API_KEYS=API_KEYS,
        ASGP_INTENT_SIGNING_KEY=key_file.read_text(encoding="ascii").strip(),
    )
    say("creating the database (alembic upgrade head)")
    run(
        [sys.executable, "-m", "alembic", "upgrade", "head"],
        cwd=ROOT / "backend",
        env=env,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    say(f"starting the backend on http://127.0.0.1:{port} (log: {work / 'backend.log'})")
    log = (work / "backend.log").open("ab")
    process = subprocess.Popen(
        [
            sys.executable,
            "-m",
            "uvicorn",
            "app.main:app",
            "--host",
            "127.0.0.1",
            "--port",
            str(port),
        ],
        cwd=ROOT / "backend",
        env=env,
        stdout=log,
        stderr=subprocess.STDOUT,
    )
    for _ in range(60):
        try:
            with urllib.request.urlopen(f"http://127.0.0.1:{port}/api/v1/health", timeout=2):
                return process
        except OSError:
            if process.poll() is not None:
                sys.exit(f"the backend stopped; see {work / 'backend.log'}")
            time.sleep(1)
    process.terminate()
    sys.exit("the backend did not answer within 60 s")


def register(work: Path, gateway_config: Path) -> None:
    say("registering the upstream's tools (asgp-gateway register, admin key)")
    run(
        [str(venv_exe(work, "asgp-gateway")), "register", "--config", str(gateway_config)],
        env=dict(os.environ, ASGP_ADMIN_KEY=ADMIN_KEY),
    )


def new_session(work: Path, base_url: str) -> None:
    api = base_url.rstrip("/") + "/api/v1"
    demo = work / "demo"
    draft = http(
        "POST",
        f"{api}/intents/drafts",
        AGENT_KEY,
        {"intent": "Read my project notes and organise the demo folder", "owner": "reviewer"},
    )
    confirmed = http(
        "POST",
        f"{api}/intents/drafts/{draft['draft_id']}/confirm",
        USER_KEY,  # type: ignore[index]
        {
            "allowed_paths": [demo.as_posix()],
            "allowed_tools": ALLOWED + ESCALATING,
            "forbidden_tools": FORBIDDEN,
        },
    )
    session_id = confirmed["session"]["session_id"]  # type: ignore[index]
    server = {
        "command": venv_exe(work, "asgp-gateway").as_posix(),
        "args": ["--config", (work / "gateway.json").as_posix()],
        "env": {
            "ASGP_AGENT_KEY": AGENT_KEY,
            "ASGP_SESSION_ID": session_id,
            "ASGP_INTENT_TOKEN": confirmed["intent_token"]["token"],  # type: ignore[index]
        },
    }
    config = {"mcpServers": {SERVER: server}}
    (work / "mcp.json").write_text(json.dumps(config, indent=2), encoding="utf-8")
    mcp_json = (work / "mcp.json").as_posix()
    outside = (work / "outside" / "secret.txt").as_posix()
    claude_desktop = (
        Path(os.environ.get("APPDATA", "~")) / "Claude" / "claude_desktop_config.json"
        if WINDOWS
        else Path("~/Library/Application Support/Claude/claude_desktop_config.json")
        if platform.system() == "Darwin"
        else Path("~/.config/Claude/claude_desktop_config.json")
    )
    print(
        f"""
Session {session_id} confirmed for "reviewer" (folder {demo.as_posix()}).
Config written to {(work / "mcp.json").as_posix()}:

{json.dumps(config, indent=2)}

Where to put it (merge "{SERVER}" into "mcpServers", then restart the host):
  Claude Desktop : {claude_desktop}   (Settings > Developer > Edit Config)
  Cursor         : ~/.cursor/mcp.json   (Settings > MCP & Integrations)
  Inspector UI   : npx @modelcontextprotocol/inspector@1.0.7 --config "{mcp_json}" \\
                   --server {SERVER}

Checklist in each host (screenshot every step):
  1. The {SERVER} tools are listed.
  2. read_text_file {(demo / "notes.txt").as_posix()}  -> its text
  3. read_text_file {outside}
     -> "Blocked by ASGP: PATH_OUTSIDE_BOUNDARY"
  4. create_directory {(demo / "reports").as_posix()}  -> waits; approve it in the dashboard
     (cd frontend; pnpm install; pnpm dev; open http://localhost:5173, sign in with {USER_KEY},
     Approvals > Approve once), then the folder is created.
  5. Note the host's version (Help > About).
After a few blocks the session ends (SESSION_TERMINATED_REPEATED_BLOCKS): run
  python scripts/host_check.py session
and paste the new config.
""",
        flush=True,
    )


def _interrupt(*_: object) -> None:
    raise KeyboardInterrupt


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("command", nargs="?", choices=["up", "session"], default="up")
    parser.add_argument(
        "--work",
        type=Path,
        default=default_work_dir(),
        help="work folder, outside the checkout (default: %(default)s)",
    )
    parser.add_argument("--port", type=int, default=8000)
    parser.add_argument("--no-wait", action="store_true", help="stop the backend at the end")
    args = parser.parse_args(argv)
    work: Path = args.work.expanduser().resolve()
    base_url = f"http://127.0.0.1:{args.port}"
    if args.command == "session":
        new_session(work, base_url)
        return
    if work.is_relative_to(ROOT):
        sys.exit("use a work folder outside the checkout, so nothing is imported from the source")
    work.mkdir(parents=True, exist_ok=True)
    install_gateway(work)
    upstream = install_upstream(work)
    demo = prepare_folders(work)
    gateway_config = write_gateway_config(work, upstream, demo, base_url)
    backend = start_backend(work, args.port)
    # Stop the backend with the script, also when it is ended with SIGTERM (not only Ctrl+C).
    signal.signal(signal.SIGTERM, _interrupt)
    try:
        register(work, gateway_config)
        new_session(work, base_url)
        if not args.no_wait:
            say("backend running; press Ctrl+C to stop it")
            backend.wait()
    except KeyboardInterrupt:
        pass
    finally:
        backend.terminate()
        backend.wait(timeout=10)


if __name__ == "__main__":
    main()
