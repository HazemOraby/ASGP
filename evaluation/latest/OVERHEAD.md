# ASGP overhead on one tool call

Measured by `python -m demo.bench_overhead` (200 timed calls per series after
10 warm-up calls). The backend ran on 127.0.0.1 with a SQLite file; every number below
comes from this run and holds only for this machine and setup.

**Machine:** Intel(R) Xeon(R) Processor @ 2.30GHz, 2 logical CPUs, Linux-6.18.44-fc-v1157-x86_64-with-glibc2.39, Python 3.13.18
(measured 2026-12-03T20:53:39+00:00).

## SDK: what the agent waits for per decision (ms)

| Series | Median | P95 | P99 |
|---|---:|---:|---:|
| Client round trip (`client_latency_ms`) | 8.36 | 10.53 | 13.53 |
| Backend pipeline (`server_latency_ms`) | 5.11 | 6.60 | 9.22 |

The difference is HTTP, JSON and the client itself. Request signing was not enabled here.

## MCP gateway: added latency per tool call (ms)

| Series | Median | P95 | P99 |
|---|---:|---:|---:|
| Direct to the upstream (stdio) | 1.40 | 1.67 | 2.15 |
| Through `asgp-gateway` (stdio) | 16.67 | 19.81 | 23.89 |
| **Added by the gateway** | **15.27** | **18.14** | **21.74** |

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
