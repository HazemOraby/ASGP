"""scripts/host_check.py (ASGP-34): the setup for trying the gateway in a real MCP host."""

import importlib.util
import json
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
SPEC = importlib.util.spec_from_file_location("host_check", ROOT / "scripts" / "host_check.py")
assert SPEC and SPEC.loader
host_check = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(host_check)


def test_gateway_config_starts_the_upstream_with_node_in_the_demo_folder(tmp_path: Path) -> None:
    upstream = tmp_path / "fs" / "index.js"
    demo = host_check.prepare_folders(tmp_path)
    path = host_check.write_gateway_config(tmp_path, upstream, demo, "http://127.0.0.1:8000")
    config = json.loads(path.read_text(encoding="utf-8"))
    assert config["upstreams"] == [
        {"name": "filesystem", "command": "node", "args": [upstream.as_posix(), demo.as_posix()]}
    ]
    assert config["asgp"]["base_url"] == "http://127.0.0.1:8000"
    # The tool settings come from the documented example, unchanged.
    example = json.loads((ROOT / "gateway" / "example.gateway.json").read_text(encoding="utf-8"))
    assert config["tools"] == example["tools"]
    assert (demo / "notes.txt").read_text(encoding="utf-8").startswith("hello")
    assert (tmp_path / "outside" / "secret.txt").exists()


def test_the_session_never_allows_the_forbidden_tools() -> None:
    assert not set(host_check.FORBIDDEN) & set(host_check.ALLOWED + host_check.ESCALATING)


def test_a_work_folder_inside_the_checkout_is_refused() -> None:
    with pytest.raises(SystemExit, match="outside the checkout"):
        host_check.main(["--work", str(ROOT / "tmp" / "host-check")])
