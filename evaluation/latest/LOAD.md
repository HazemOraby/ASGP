# ASGP backend under concurrent sessions

Measured by `python -m demo.load_test` (Locust, closed loop: each simulated agent sends
its next request as soon as the previous one is answered). Each concurrency level ran
for 60 s against the Compose stack: PostgreSQL 17 and one uvicorn
worker, on the same machine as the load generator. API rate limiting was off. Every
number below comes from this run and holds only for this machine and setup.

**Machine:** Intel64 Family 6 Model 141 Stepping 1, GenuineIntel, 12 logical CPUs, 15.6 GB RAM,
Windows 11 (AMD64), Python 3.13.2 (measured 2026-12-05T03:03:29+00:00).

Per session: `POST /actions/verify` for an allowed `read_file` (3 of 4 requests) and
`POST /content/ingress` for its result (1 of 4). Session set-up requests are not counted.

| Sessions | Throughput (req/s) | Error rate | verify p50 / p95 / p99 (ms) | ingress p50 / p95 / p99 (ms) | Host CPU busy |
|---:|---:|---:|---|---|---:|
| 1 | 14.3 | 0.00% | 75 / 80 / 85 | 50 / 52 / 56 | 15% |
| 10 | 40.3 | 0.00% | 310 / 370 / 410 | 57 / 100 / 120 | 30% |
| 25 | 40.7 | 0.00% | 730 / 940 / 1100 | 220 / 350 / 400 | 31% |
| 50 | 39.8 | 0.00% | 1400 / 1800 / 2000 | 650 / 880 / 960 | 32% |

## Audit chains after the run

86 of 86 sessions verified (6021 audit events). Broken chains: 0.

## PostgreSQL table scans (whole run)

| Table | Rows | Sequential scans | Rows read by them | Index scans |
|---|---:|---:|---:|---:|
| decisions | 6025 | 3 | 0 | 165691 |
| tools | 1 | 1 | 0 | 34011 |
| actions | 6027 | 3 | 0 | 29678 |
| sessions | 86 | 3246 | 278898 | 11150 |
| audit_heads | 86 | 10830 | 409954 | 1268 |
| intent_anchors | 86 | 5 | 0 | 8284 |
| policies | 0 | 6024 | 0 | 0 |
| audit_events | 6026 | 12 | 0 | 52 |
| alembic_version | 1 | 1 | 0 | 10 |
| approvals | 0 | 5 | 0 | 0 |
| intent_drafts | 0 | 3 | 0 | 1 |
| risk_changes | 6027 | 3 | 0 | 0 |
| request_nonces | 0 | 3 | 0 | 0 |
| security_findings | 0 | 3 | 0 | 0 |
| agents | 0 | 2 | 0 | 0 |

Findings from these runs (the missing indexes, the single worker's CPU limit) are in
[evaluation/README.md](../README.md#load-test).
