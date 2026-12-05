"""Measure how long the stdio gateway takes to start (ASGP-60).

    python gateway/benchmarks/startup.py --config gateway.json [--runs 5] [--command asgp-gateway]

Each run starts ``asgp-gateway --config <file>`` the way an MCP host does (stdio), and records
the time from launch until ``initialize`` is answered and until ``tools/list`` is answered.
ASGP settings come from the environment, as for the gateway itself (``ASGP_AGENT_KEY``,
``ASGP_SESSION_ID``, ``ASGP_INTENT_TOKEN``). Hosts that wait a fixed time for MCP servers (headless
Claude Code waits 5 s) need ``initialize`` answered within that time.
"""

import argparse
import json
import os
import platform
import statistics
import sys
import time

import anyio
from mcp import Client, StdioServerParameters


async def one_run(command: str, config: str) -> tuple[float, float, int]:
    params = StdioServerParameters(command=command, args=["--config", config], env=dict(os.environ))
    started = time.perf_counter()
    async with Client(params) as client:
        initialized = time.perf_counter() - started
        tools = await client.list_tools()
        listed = time.perf_counter() - started
    return initialized, listed, len(tools.tools)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--config", required=True)
    parser.add_argument("--runs", type=int, default=5)
    parser.add_argument("--command", default="asgp-gateway")
    parser.add_argument("--json", action="store_true", help="print the results as JSON")
    args = parser.parse_args()

    runs = []
    for _ in range(args.runs):
        runs.append(anyio.run(one_run, args.command, args.config))
    initialize = [run[0] for run in runs]
    tools_list = [run[1] for run in runs]
    result = {
        "machine": f"{platform.system()} {platform.release()}, Python {platform.python_version()}",
        "runs": args.runs,
        "tools": runs[-1][2],
        "initialize_seconds": {
            "median": round(statistics.median(initialize), 2),
            "min": round(min(initialize), 2),
            "max": round(max(initialize), 2),
        },
        "tools_list_seconds": {
            "median": round(statistics.median(tools_list), 2),
            "min": round(min(tools_list), 2),
            "max": round(max(tools_list), 2),
        },
    }
    if args.json:
        print(json.dumps(result, indent=2))
    else:
        i, t = result["initialize_seconds"], result["tools_list_seconds"]
        print(f"{result['machine']}; {args.runs} runs; {result['tools']} tools")
        print(f"initialize answered: median {i['median']} s (min {i['min']}, max {i['max']})")
        print(f"tools/list answered: median {t['median']} s (min {t['min']}, max {t['max']})")
    return 0


if __name__ == "__main__":
    sys.exit(main())
