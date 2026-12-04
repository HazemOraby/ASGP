"""ASGP-50: measure what ASGP adds to a tool call, end to end, on this machine.

Three measurements, all against the real backend served over HTTP on 127.0.0.1:

1. **SDK** - ``ToolGuard.check`` with ``ASGPClient``: the round trip the agent waits for
   (``client_latency_ms``) next to the backend's own pipeline time (``server_latency_ms``).
2. **MCP direct** - an MCP client calling a stdio upstream server with no gateway.
3. **MCP via gateway** - the same client and tool through ``python -m asgp_gateway`` (stdio),
   with the default settings (every call verified, results scanned by content ingress).

The gateway's added latency is the difference between (3) and (2). Every number comes from this
run; the hardware and software it ran on are written next to the results.

    python -m demo.bench_overhead [--calls 200] [--output evaluation/latest]
"""

import argparse
import json
import os
import platform
import socket
import statistics
import sys
import tempfile
import textwrap
import threading
import time
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import anyio
import httpx
import uvicorn
from app.main import create_app
from asgp_sdk import ASGPClient, ToolGuard
from mcp import Client, StdioServerParameters

ROOT = Path(__file__).resolve().parents[1]
REPORT_DIR = ROOT / "evaluation" / "latest"
ADMIN = "bench-admin-key-0123456789"
USER = "bench-user-key-01234567890"
AGENT = "bench-agent-key-0123456789"
KEYS = f"admin:ops:{ADMIN},user:bench:{USER},agent:bench-agent:{AGENT}"
WARMUP = 10

UPSTREAM = textwrap.dedent(
    """
    from mcp.server.mcpserver import MCPServer

    server = MCPServer("bench-mail")

    @server.tool()
    def read_email(limit: int = 1) -> str:
        \"\"\"Read inbox emails.\"\"\"
        return f"{limit} email(s): the quarterly report is attached"

    server.run("stdio")
    """
)


def h(key: str) -> dict[str, str]:
    return {"X-ASGP-Key": key}


def percentiles(values: list[float]) -> dict[str, float]:
    ordered = sorted(values)

    def at(share: float) -> float:
        index = max(0, min(len(ordered) - 1, round(share * len(ordered)) - 1))
        return round(ordered[index], 3)

    return {
        "count": len(ordered),
        "median": round(statistics.median(ordered), 3),
        "p95": at(0.95),
        "p99": at(0.99),
        "mean": round(statistics.fmean(ordered), 3),
    }


def machine() -> dict[str, Any]:
    cpu = platform.processor() or platform.machine()
    try:
        for line in Path("/proc/cpuinfo").read_text().splitlines():
            if line.startswith("model name"):
                cpu = line.split(":", 1)[1].strip()
                break
    except OSError:
        pass
    return {
        "cpu": cpu,
        "logical_cpus": os.cpu_count(),
        "os": platform.platform(),
        "python": platform.python_version(),
        "database": "SQLite file (single process)",
        "measured_at": datetime.now(UTC).isoformat(timespec="seconds"),
    }


@contextmanager
def backend(workdir: Path):
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    app = create_app(
        database_url=f"sqlite+pysqlite:///{(workdir / 'bench.db').as_posix()}",
        initialize_schema=True,
        auth_mode="required",
        api_keys=KEYS,
        rate_limit_enabled=False,
    )
    server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=port, log_level="error"))
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    base = f"http://127.0.0.1:{port}"
    try:
        for _ in range(200):
            try:
                if httpx.get(f"{base}/api/v1/health", timeout=0.5).status_code == 200:
                    break
            except httpx.HTTPError:
                time.sleep(0.05)
        yield base
    finally:
        server.should_exit = True
        thread.join(timeout=10)


def setup_session(base: str) -> str:
    tool = {"name": "read_email", "category": "read", "description": "Read inbox emails"}
    httpx.post(f"{base}/api/v1/tools/register", json=tool, headers=h(ADMIN)).raise_for_status()
    response = httpx.post(
        f"{base}/api/v1/sessions",
        json={"intent": "Read my latest emails", "allowed_tools": ["read_email"]},
        headers=h(USER),
    )
    response.raise_for_status()
    return response.json()["session_id"]


def bench_sdk(base: str, session_id: str, calls: int) -> dict[str, Any]:
    client_ms: list[float] = []
    server_ms: list[float] = []
    with ASGPClient(base, api_key=AGENT) as api:
        guard = ToolGuard(api, session_id=session_id, max_blocks=calls + WARMUP + 1)
        for index in range(calls + WARMUP):
            decision = guard.check("read_email", {"limit": 1})
            if not decision.allowed:
                raise RuntimeError(f"benchmark call was not allowed: {decision.reason_codes}")
            if index >= WARMUP:
                client_ms.append(decision.client_latency_ms or 0.0)
                server_ms.append(decision.server_latency_ms or 0.0)
    return {
        "client_round_trip_ms": percentiles(client_ms),
        "backend_pipeline_ms": percentiles(server_ms),
    }


async def time_calls(params: StdioServerParameters, calls: int) -> list[float]:
    timings: list[float] = []
    async with Client(params) as agent:
        await agent.list_tools()
        for index in range(calls + WARMUP):
            started = time.perf_counter()
            result = await agent.call_tool("read_email", {"limit": 1})
            elapsed = (time.perf_counter() - started) * 1000
            if result.is_error:
                raise RuntimeError(f"benchmark call failed: {result.content}")
            if index >= WARMUP:
                timings.append(elapsed)
    return timings


def bench_mcp(base: str, session_id: str, workdir: Path, calls: int) -> dict[str, Any]:
    upstream = workdir / "upstream.py"
    upstream.write_text(UPSTREAM)
    config = workdir / "gateway.json"
    config.write_text(
        json.dumps(
            {
                "asgp": {"base_url": base},
                "upstreams": [{"name": "mail", "command": sys.executable, "args": [str(upstream)]}],
                "register_tools": False,
                "tools": {"read_email": {"sensitivity": "low", "category": "read"}},
            }
        )
    )
    direct = StdioServerParameters(command=sys.executable, args=[str(upstream)])
    env = {
        **os.environ,
        "ASGP_AGENT_KEY": AGENT,
        "ASGP_SESSION_ID": session_id,
        "PYTHONPATH": os.pathsep.join(
            [str(ROOT / "sdk"), str(ROOT / "gateway"), os.environ.get("PYTHONPATH", "")]
        ),
    }
    env.pop("ASGP_INTENT_TOKEN", None)
    gated = StdioServerParameters(
        command=sys.executable,
        args=["-m", "asgp_gateway", "--config", str(config), "--log-level", "WARNING"],
        env=env,
    )
    direct_ms = anyio.run(time_calls, direct, calls)
    gateway_ms = anyio.run(time_calls, gated, calls)
    direct_stats, gateway_stats = percentiles(direct_ms), percentiles(gateway_ms)
    return {
        "direct_ms": direct_stats,
        "via_gateway_ms": gateway_stats,
        "added_ms": {
            key: round(gateway_stats[key] - direct_stats[key], 3)
            for key in ("median", "p95", "p99", "mean")
        },
        "gateway_settings": "defaults: every call verified, scan_results on (content ingress)",
    }


def write_report(results: dict[str, Any], output: Path) -> None:
    output.mkdir(parents=True, exist_ok=True)
    (output / "overhead.json").write_text(json.dumps(results, indent=2), encoding="utf-8")
    m, sdk, mcp = results["machine"], results["sdk"], results["mcp"]

    def row(name: str, stats: dict[str, float]) -> str:
        return f"| {name} | {stats['median']:.2f} | {stats['p95']:.2f} | {stats['p99']:.2f} |"

    added = mcp["added_ms"]
    added_row = (
        f"| **Added by the gateway** | **{added['median']:.2f}** | **{added['p95']:.2f}** "
        f"| **{added['p99']:.2f}** |"
    )
    report = f"""# ASGP overhead on one tool call

Measured by `python -m demo.bench_overhead` ({results["calls"]} timed calls per series after
{WARMUP} warm-up calls). The backend ran on 127.0.0.1 with a SQLite file; every number below
comes from this run and holds only for this machine and setup.

**Machine:** {m["cpu"]}, {m["logical_cpus"]} logical CPUs, {m["os"]}, Python {m["python"]}
(measured {m["measured_at"]}).

## SDK: what the agent waits for per decision (ms)

| Series | Median | P95 | P99 |
|---|---:|---:|---:|
{row("Client round trip (`client_latency_ms`)", sdk["client_round_trip_ms"])}
{row("Backend pipeline (`server_latency_ms`)", sdk["backend_pipeline_ms"])}

The difference is HTTP, JSON and the client itself. Request signing was not enabled here.

## MCP gateway: added latency per tool call (ms)

| Series | Median | P95 | P99 |
|---|---:|---:|---:|
{row("Direct to the upstream (stdio)", mcp["direct_ms"])}
{row("Through `asgp-gateway` (stdio)", mcp["via_gateway_ms"])}
{added_row}

The gateway ran with its defaults: every call verified by ASGP and every result scanned by
content ingress, so each call makes two HTTP requests to the backend. Percentile differences
are differences of percentiles, not percentiles of a difference.

## Human approval wait

Not part of this benchmark: an escalated call waits for a person, so its time is a property of
the people, not of ASGP. Real waits are recorded when they happen:

- per call, as the agent saw it: `ApprovalOutcome.waited_ms` (SDK, `on_approval` hook) and the
  gateway's `Governance for ...` log line;
- per approval, from request to decision: `GET /api/v1/metrics/pipeline` → `approval_wait_ms`
  (median, P95, max; counts of pending and expired approvals).

How many calls would need a person is in `REPORT.md` (benign escalation rate).
"""
    (output / "OVERHEAD.md").write_text(report, encoding="utf-8")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--calls", type=int, default=200)
    parser.add_argument("--output", type=Path, default=REPORT_DIR)
    args = parser.parse_args()
    with tempfile.TemporaryDirectory() as tmp:
        workdir = Path(tmp)
        with backend(workdir) as base:
            session_id = setup_session(base)
            sdk = bench_sdk(base, session_id, args.calls)
            mcp = bench_mcp(base, session_id, workdir, args.calls)
    results = {"calls": args.calls, "machine": machine(), "sdk": sdk, "mcp": mcp}
    write_report(results, args.output)
    print(json.dumps(results, indent=2))


if __name__ == "__main__":
    main()
