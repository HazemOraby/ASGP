"""ASGP-44: the gateway checks its keys and the ASGP backend before it serves anything."""

import json
import os
import socket
import subprocess
import sys
from pathlib import Path

import anyio
import httpx
import pytest
from asgp_gateway import cli
from asgp_gateway.config import GatewayConfig
from asgp_sdk import ASGPClient

from tests_support.harness import ADMIN, AGENT


def free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def write_config(tmp_path: Path, base_url: str) -> tuple[Path, Path]:
    """A config whose upstream leaves a marker file if it is ever started."""
    marker = tmp_path / "upstream-started"
    upstream = tmp_path / "upstream.py"
    upstream.write_text(f"open({str(marker)!r}, 'w').write('started')\n")
    config = tmp_path / "gateway.json"
    config.write_text(
        json.dumps(
            {
                "asgp": {"base_url": base_url},
                "upstreams": [{"name": "mail", "command": sys.executable, "args": [str(upstream)]}],
            }
        )
    )
    return config, marker


def run_gateway(config: Path, *args: str, **env: str) -> subprocess.CompletedProcess:
    clean = {key: value for key, value in os.environ.items() if not key.startswith("ASGP_")}
    return subprocess.run(
        [sys.executable, "-m", "asgp_gateway", *args, "--config", str(config)],
        env={**clean, **env},
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        timeout=60,
    )


def test_backend_down_exits_with_one_readable_line_and_never_serves(tmp_path: Path) -> None:
    base = f"http://127.0.0.1:{free_port()}"  # nothing listens here
    config, marker = write_config(tmp_path, base)
    done = run_gateway(
        config,
        ASGP_AGENT_KEY=AGENT,
        ASGP_SESSION_ID="00000000-0000-0000-0000-000000000044",
    )
    assert done.returncode != 0
    assert done.stderr.strip().splitlines() == [
        f"asgp-gateway: the ASGP backend at {base} is unreachable; start it "
        "(or fix asgp.base_url) and try again"
    ]
    assert done.stdout == ""  # no MCP traffic: tools were never served
    assert not marker.exists()  # no upstream was started


def test_register_with_the_backend_down_exits_the_same_way(tmp_path: Path) -> None:
    base = f"http://127.0.0.1:{free_port()}"
    config, marker = write_config(tmp_path, base)
    done = run_gateway(config, "register", ASGP_ADMIN_KEY=ADMIN)
    assert done.returncode != 0
    assert len(done.stderr.strip().splitlines()) == 1 and "is unreachable" in done.stderr
    assert not marker.exists()


@pytest.mark.parametrize(
    ("action", "key_env"), [((), "ASGP_AGENT_KEY"), (("register",), "ASGP_ADMIN_KEY")]
)
def test_a_missing_key_is_reported_before_any_request(
    tmp_path: Path, monkeypatch, action, key_env
) -> None:
    config, marker = write_config(tmp_path, "http://asgp.test")
    for name in list(os.environ):
        if name.startswith("ASGP_"):
            monkeypatch.delenv(name)
    sent: list[httpx.Request] = []
    monkeypatch.setattr(httpx.Client, "send", lambda self, request, **_: sent.append(request))
    with pytest.raises(SystemExit) as exited:
        cli.main([*action, "--config", str(config)])
    assert str(exited.value).startswith(f"Set {key_env} to an ASGP")
    assert sent == [] and not marker.exists()


def test_an_unsupported_backend_stops_the_gateway_before_any_upstream(monkeypatch, caplog):
    config = GatewayConfig.model_validate(
        {"asgp": {"base_url": "http://asgp.test"}, "upstreams": [{"name": "m", "url": "http://u"}]}
    )
    monkeypatch.setenv("ASGP_AGENT_KEY", AGENT)
    monkeypatch.setenv("ASGP_SESSION_ID", "00000000-0000-0000-0000-000000000045")
    version = {"value": "7.0.0"}

    def asgp(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200, json={"status": "ok", "service": "asgp-backend", "version": version["value"]}
        )

    def connected(*args, **kwargs):
        return ASGPClient(
            *args, **kwargs, http_client=httpx.Client(transport=httpx.MockTransport(asgp))
        )

    started: list[str] = []

    class Recording:
        def __init__(self, upstream):
            started.append(upstream.name)

    monkeypatch.setattr(cli, "ASGPClient", connected)
    monkeypatch.setattr(cli, "ManagedUpstream", Recording)
    with pytest.raises(SystemExit) as exited:
        anyio.run(cli.serve, config)
    assert str(exited.value) == (
        "asgp-gateway: ASGP backend version 7.0.0 at http://asgp.test is not supported "
        "(this SDK needs >=0.1.0, <1.0.0)"
    )
    assert started == []

    caplog.set_level("INFO", logger="asgp_gateway")
    version["value"] = "0.1.0"
    cli.check_backend(connected("http://asgp.test"))
    assert "ASGP backend 0.1.0 at http://asgp.test" in caplog.text
