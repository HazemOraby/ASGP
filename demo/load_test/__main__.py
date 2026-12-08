"""Run the ASGP load test (ASGP-72) and write evaluation/latest/LOAD.md and load.json.

    python -m demo.load_test [--host http://127.0.0.1:8000] [--levels 1,10,25,50] [--duration 60]

Start the Compose stack first (PostgreSQL, one uvicorn worker) with API rate limiting off, so
the test measures the backend and not the per-key limiter:

    ASGP_RATE_LIMIT_ENABLED=false docker compose up --build --detach --wait

For each concurrency level, Locust runs that many agent sessions at once (one simulated user
per session, see locustfile.py) for ``--duration`` seconds, closed loop. Afterwards every
session's audit chain is verified, and PostgreSQL's per-table scan counts are read to spot a
missing index. Every number in the report comes from the run.

Keys: ASGP_LOAD_ADMIN_KEY, ASGP_LOAD_USER_KEY, ASGP_LOAD_AGENT_KEY (default: the Compose
development keys), ASGP_LOAD_AGENT_NAME (default demo-agent).
"""

import argparse
import csv
import json
import os
import platform
import subprocess
import sys
import tempfile
import time
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import httpx
import psutil

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent.parent
ADMIN_KEY = os.environ.get("ASGP_LOAD_ADMIN_KEY", "dev-admin-key-change-me")
USER_KEY = os.environ.get("ASGP_LOAD_USER_KEY", "dev-user-key-change-me")
ENDPOINTS = ("verify", "content ingress")
PG_STATS = (
    "select relname, seq_scan, seq_tup_read, coalesce(idx_scan, 0), n_live_tup "
    "from pg_stat_user_tables order by seq_scan + coalesce(idx_scan, 0) desc"
)


def machine() -> dict[str, Any]:
    return {
        "system": f"{platform.system()} {platform.release()} ({platform.machine()})",
        "processor": platform.processor() or "unknown",
        "logical_cpus": psutil.cpu_count(logical=True),
        "memory_gb": round(psutil.virtual_memory().total / 2**30, 1),
        "python": platform.python_version(),
    }


def register_tool(http: httpx.Client) -> None:
    response = http.post(
        "/api/v1/tools/register",
        json={
            "name": "read_file",
            "category": "read",
            "sensitivity": "low",
            "path_parameters": ["path"],
        },
        headers={"X-ASGP-Key": ADMIN_KEY},
    )
    if response.status_code not in (201, 409):
        sys.exit(f"Could not register read_file: {response.status_code} {response.text}")


def run_level(host: str, users: int, duration: int, workdir: Path, sessions: Path) -> dict:
    prefix = workdir / f"users_{users}"
    command = [
        sys.executable, "-m", "locust", "-f", str(HERE / "locustfile.py"), "--headless",
        "--users", str(users), "--spawn-rate", str(users), "--run-time", f"{duration}s",
        "--host", host, "--csv", str(prefix), "--only-summary", "--loglevel", "WARNING",
    ]  # fmt: skip
    env = {**os.environ, "ASGP_LOAD_SESSIONS_FILE": str(sessions)}
    cpu_before = psutil.cpu_times()
    subprocess.run(command, env=env, check=False, cwd=ROOT)
    cpu_after = psutil.cpu_times()
    busy = sum(getattr(cpu_after, f) - getattr(cpu_before, f) for f in ("user", "system"))
    total = sum(cpu_after) - sum(cpu_before)
    level = read_stats(prefix, users, duration)
    level["host_cpu_busy"] = round(busy / total, 2) if total else None
    return level


def read_stats(prefix: Path, users: int, duration: int) -> dict[str, Any]:
    """One level's numbers from Locust's ``<prefix>_stats.csv`` and ``_failures.csv``.

    A level whose stats file is missing (Locust did not run) counts as a failed level, not as
    an empty one: it has no throughput and its error rate is unknown.
    """
    level: dict[str, Any] = {"sessions": users, "duration_s": duration, "endpoints": {}}
    stats_file = prefix.with_name(prefix.name + "_stats.csv")
    rows = {}
    if stats_file.exists():
        with stats_file.open(newline="") as handle:
            rows = {row["Name"]: row for row in csv.DictReader(handle)}
    requests = failures = 0
    throughput = 0.0
    for name in ENDPOINTS:
        row = rows.get(name)
        if row is None:
            continue
        count, failed = int(row["Request Count"]), int(row["Failure Count"])
        requests += count
        failures += failed
        throughput += float(row["Requests/s"])
        level["endpoints"][name] = {
            "requests": count,
            "failures": failed,
            "rps": round(float(row["Requests/s"]), 1),
            "p50_ms": float(row["50%"]),
            "p95_ms": float(row["95%"]),
            "p99_ms": float(row["99%"]),
            "max_ms": round(float(row["Max Response Time"]), 1),
        }
    level["requests"] = requests
    level["failures"] = failures
    level["error_rate"] = round(failures / requests, 4) if requests else None
    level["throughput_rps"] = round(throughput, 1)
    failures_file = prefix.with_name(prefix.name + "_failures.csv")
    if failures_file.exists():
        with failures_file.open(newline="") as handle:
            level["failure_kinds"] = [
                {"endpoint": row["Name"], "error": row["Error"], "count": int(row["Occurrences"])}
                for row in csv.DictReader(handle)
            ]
    return level


def verify_chains(http: httpx.Client, sessions: Path) -> dict[str, Any]:
    ids = sorted(set(sessions.read_text().split())) if sessions.exists() else []
    broken: list[dict[str, Any]] = []
    events = 0
    for session_id in ids:
        response = http.post(f"/api/v1/audit/{session_id}/verify", headers={"X-ASGP-Key": USER_KEY})
        result = response.json() if response.status_code == 200 else {}
        events += int(result.get("event_count", 0))
        if not result.get("valid"):
            broken.append({"session_id": session_id, "errors": result.get("errors", response.text)})
    valid = len(ids) - len(broken)
    return {"sessions": len(ids), "valid": valid, "events": events, "broken": broken}


def postgres_stats(command: str) -> list[dict[str, Any]] | str:
    try:
        output = subprocess.run(
            [*command.split(), "-At", "-F", "|", "-c", PG_STATS],
            capture_output=True, text=True, check=True, timeout=60, cwd=ROOT,
        ).stdout  # fmt: skip
    except (OSError, subprocess.SubprocessError) as error:
        return f"not available ({type(error).__name__})"
    stats = []
    for line in output.strip().splitlines():
        table, seq, seq_rows, idx, live = line.split("|")
        stats.append(
            {"table": table, "seq_scan": int(seq), "seq_tup_read": int(seq_rows),
             "idx_scan": int(idx), "rows": int(live)}
        )  # fmt: skip
    return stats


def latency_cell(endpoint: dict[str, Any]) -> str:
    if not endpoint:
        return "-"
    return f"{endpoint['p50_ms']:g} / {endpoint['p95_ms']:g} / {endpoint['p99_ms']:g}"


def _run_section(result: dict[str, Any], *, heading: str | None = None) -> list[str]:
    workers = int(result.get("workers", 1))
    lines: list[str] = []
    if heading:
        lines += [heading, ""]
    lines += [
        "| Sessions | Throughput (req/s) | Error rate | verify p50 / p95 / p99 (ms) "
        "| ingress p50 / p95 / p99 (ms) | Host CPU busy |",
        "|---:|---:|---:|---|---|---:|",
    ]
    for level in result["levels"]:
        v = level["endpoints"].get("verify", {})
        i = level["endpoints"].get("content ingress", {})
        rate = "-" if level["error_rate"] is None else f"{level['error_rate']:.2%}"
        cpu = "-" if level["host_cpu_busy"] is None else f"{level['host_cpu_busy']:.0%}"
        lines.append(
            f"| {level['sessions']} | {level['throughput_rps']} | {rate} | "
            f"{latency_cell(v)} | {latency_cell(i)} | {cpu} |"
        )
    failures = [
        (level["sessions"], kind)
        for level in result["levels"]
        for kind in level.get("failure_kinds", [])
    ]
    if failures:
        lines += ["", "Failures:", ""]
        lines += [
            f"- {users} sessions, {k['endpoint']}: {k['error']} ({k['count']}x)"
            for users, k in failures
        ]
    chains = result["audit"]
    suffix = f" ({workers} worker{'s' if workers != 1 else ''})" if heading else ""
    sub = "###" if heading else "##"
    lines += [
        "",
        f"{sub} Audit chains after the run{suffix}",
        "",
        f"{chains['valid']} of {chains['sessions']} sessions verified ({chains['events']} audit "
        f"events). Broken chains: {len(chains['broken'])}.",
    ]
    stats = result["postgres"]
    scan_note = (
        f"whole run, {workers} worker{'s' if workers != 1 else ''}" if heading else "whole run"
    )
    lines += ["", f"{sub} PostgreSQL table scans ({scan_note})", ""]
    if isinstance(stats, str):
        lines.append(f"Table statistics {stats}.")
    else:
        lines += [
            "| Table | Rows | Sequential scans | Rows read by them | Index scans |",
            "|---|---:|---:|---:|---:|",
        ]
        lines += [
            f"| {s['table']} | {s['rows']} | {s['seq_scan']} | {s['seq_tup_read']} "
            f"| {s['idx_scan']} |"
            for s in stats
            if s["seq_scan"] or s["idx_scan"]
        ]
    return lines


def report(result: dict[str, Any], *, baseline: dict[str, Any] | None = None) -> str:
    m = result["machine"]
    workers = int(result.get("workers", 1))
    worker_label = (
        "one uvicorn worker" if workers == 1 else f"{workers} uvicorn workers"
    )
    if baseline is not None:
        base_workers = int(baseline.get("workers", 1))
        setup_text = (
            f"PostgreSQL 17 with {base_workers} uvicorn worker and with {workers} uvicorn workers, "
            "on the same machine as the load generator."
        )
        measured_text = (
            f"measured {baseline['measured_at']} for {base_workers} worker, "
            f"{result['measured_at']} for {workers} workers"
        )
    else:
        setup_text = f"PostgreSQL 17 and {worker_label}, on the same machine as the load generator."
        measured_text = f"measured {result['measured_at']}"
    lines = [
        "# ASGP backend under concurrent sessions",
        "",
        "Measured by `python -m demo.load_test` (Locust, closed loop: each simulated agent sends",
        "its next request as soon as the previous one is answered). Each concurrency level ran",
        f"for {result['duration_s']} s against the Compose stack: {setup_text}",
        "API rate limiting was off. Every number below comes from these runs and holds only for",
        "this machine and setup.",
        "",
        f"**Machine:** {m['processor']}, {m['logical_cpus']} logical CPUs, "
        f"{m['memory_gb']} GB RAM,",
        f"{m['system']}, Python {m['python']} ({measured_text}).",
        "",
        "Per session: `POST /actions/verify` for an allowed `read_file` (3 of 4 requests) and",
        "`POST /content/ingress` for its result (1 of 4). Session set-up requests are not counted.",
        "",
    ]
    if baseline is not None:
        base_w = int(baseline.get("workers", 1))
        base_heading = (
            f"## {base_w} uvicorn worker{'s' if base_w != 1 else ''} (`ASGP_WORKERS={base_w}`)"
        )
        cur_heading = (
            f"## {workers} uvicorn worker{'s' if workers != 1 else ''} (`ASGP_WORKERS={workers}`)"
        )
        lines += _run_section(baseline, heading=base_heading)
        lines += [""]
        lines += _run_section(result, heading=cur_heading)
    else:
        lines += _run_section(result)
    lines += [
        "",
        "Findings from these runs (missing indexes, single-worker vs multi-worker scaling) are in",
        "[evaluation/README.md](../README.md#load-test).",
    ]
    return "\n".join(lines).rstrip() + "\n"


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--host", default="http://127.0.0.1:8000")
    parser.add_argument("--levels", default="1,10,25,50")
    parser.add_argument("--duration", type=int, default=60, help="seconds per level")
    parser.add_argument(
        "--workers", type=int, default=1, help="uvicorn worker count of target stack"
    )
    parser.add_argument(
        "--baseline",
        type=Path,
        default=None,
        help="optional load.json from an earlier run on the same machine to compare in LOAD.md",
    )
    parser.add_argument("--out", type=Path, default=ROOT / "evaluation" / "latest")
    parser.add_argument(
        "--psql",
        default="docker compose exec -T postgres psql -U asgp -d asgp",
        help="command that runs psql against the backend's database",
    )
    args = parser.parse_args()
    levels = [int(value) for value in args.levels.split(",")]

    with httpx.Client(base_url=args.host, timeout=30) as http:
        for attempt in range(30):  # the backend may still be starting
            try:
                http.get("/api/v1/health").raise_for_status()
                break
            except httpx.HTTPError:
                if attempt == 29:
                    raise
                time.sleep(1)
        register_tool(http)
        with tempfile.TemporaryDirectory() as workdir:
            sessions = Path(workdir) / "sessions.txt"
            results = []
            for users in levels:
                print(f"--- {users} concurrent session(s), {args.duration} s", flush=True)
                results.append(run_level(args.host, users, args.duration, Path(workdir), sessions))
                print(json.dumps(results[-1], indent=2), flush=True)
            audit = verify_chains(http, sessions)
    result = {
        "measured_at": datetime.now(UTC).isoformat(timespec="seconds"),
        "machine": machine(),
        "workers": args.workers,
        "duration_s": args.duration,
        "levels": results,
        "audit": audit,
        "postgres": postgres_stats(args.psql),
    }
    baseline_data = (
        json.loads(args.baseline.read_text(encoding="utf-8")) if args.baseline else None
    )
    if baseline_data is not None:
        result["baseline"] = baseline_data
    args.out.mkdir(parents=True, exist_ok=True)
    (args.out / "load.json").write_text(json.dumps(result, indent=2) + "\n", encoding="utf-8")
    (args.out / "LOAD.md").write_text(report(result, baseline=baseline_data), encoding="utf-8")
    print(f"Wrote {args.out / 'LOAD.md'} and load.json")
    return exit_code(result)


def exit_code(result: dict[str, Any]) -> int:
    """1 when a chain is broken or a level answered no requests: the run is not good evidence."""
    empty = [level["sessions"] for level in result["levels"] if not level["requests"]]
    if empty:
        print(f"No requests were answered at {empty} session(s)", file=sys.stderr)
    return 1 if result["audit"]["broken"] or empty else 0


if __name__ == "__main__":
    raise SystemExit(main())
