# ASGP backend under concurrent sessions

Measured by `python -m demo.load_test` (Locust, closed loop: each simulated agent sends
its next request as soon as the previous one is answered). Each concurrency level ran
for 60 s against the Compose stack: PostgreSQL 17 with 1 uvicorn worker and with 4 uvicorn workers, on the same machine as the load generator.
API rate limiting was off. Every number below comes from these runs and holds only for
this machine and setup.

**Machine:** AMD64 Family 25 Model 80 Stepping 0, AuthenticAMD, 12 logical CPUs, 13.9 GB RAM,
Windows 11 (AMD64), Python 3.13.3 (measured 2026-12-08T01:28:27+00:00 for 1 worker, 2026-12-08T01:22:34+00:00 for 4 workers).

Per session: `POST /actions/verify` for an allowed `read_file` (3 of 4 requests) and
`POST /content/ingress` for its result (1 of 4). Session set-up requests are not counted.

## 1 uvicorn worker (`ASGP_WORKERS=1`)

| Sessions | Throughput (req/s) | Error rate | verify p50 / p95 / p99 (ms) | ingress p50 / p95 / p99 (ms) | Host CPU busy |
|---:|---:|---:|---|---|---:|
| 1 | 33.1 | 0.00% | 33 / 48 / 66 | 14 / 22 / 31 | 30% |
| 10 | 42.5 | 0.00% | 280 / 390 / 460 | 66 / 110 / 130 | 48% |
| 25 | 40.1 | 0.00% | 720 / 1000 / 1200 | 240 / 390 / 470 | 51% |
| 50 | 38.0 | 0.00% | 1500 / 2000 / 2200 | 670 / 1000 / 1200 | 55% |

### Audit chains after the run (1 worker)

86 of 86 sessions verified (6847 audit events). Broken chains: 0.

### PostgreSQL table scans (whole run, 1 worker)

| Table | Rows | Sequential scans | Rows read by them | Index scans |
|---|---:|---:|---:|---:|
| decisions | 6862 | 3 | 0 | 188626 |
| tools | 1 | 1 | 0 | 115303 |
| actions | 6859 | 3 | 0 | 32505 |
| sessions | 86 | 1766 | 151618 | 14546 |
| audit_heads | 86 | 10074 | 304198 | 3685 |
| intent_anchors | 86 | 5 | 0 | 9375 |
| policies | 0 | 6849 | 0 | 0 |
| audit_events | 6851 | 12 | 0 | 64 |
| alembic_version | 1 | 1 | 0 | 13 |
| approvals | 0 | 5 | 0 | 0 |
| intent_drafts | 0 | 3 | 0 | 1 |
| security_findings | 0 | 3 | 0 | 0 |
| risk_changes | 6859 | 3 | 0 | 0 |
| request_nonces | 0 | 3 | 0 | 0 |
| approval_backups | 0 | 3 | 0 | 0 |
| agents | 0 | 2 | 0 | 0 |
| browser_sessions | 0 | 2 | 0 | 0 |

## 4 uvicorn workers (`ASGP_WORKERS=4`)

| Sessions | Throughput (req/s) | Error rate | verify p50 / p95 / p99 (ms) | ingress p50 / p95 / p99 (ms) | Host CPU busy |
|---:|---:|---:|---|---|---:|
| 1 | 29.8 | 0.00% | 34 / 64 / 81 | 16 / 29 / 32 | 46% |
| 10 | 92.5 | 0.00% | 64 / 290 / 350 | 28 / 83 / 120 | 71% |
| 25 | 97.8 | 0.00% | 330 / 460 / 550 | 83 / 150 / 200 | 89% |
| 50 | 82.4 | 0.00% | 560 / 1600 / 2000 | 160 / 540 / 930 | 94% |

### Audit chains after the run (4 workers)

86 of 86 sessions verified (13407 audit events). Broken chains: 0.

### PostgreSQL table scans (whole run, 4 workers)

| Table | Rows | Sequential scans | Rows read by them | Index scans |
|---|---:|---:|---:|---:|
| decisions | 13399 | 3 | 0 | 606590 |
| tools | 1 | 1 | 0 | 454000 |
| actions | 13401 | 3 | 0 | 65541 |
| sessions | 86 | 3509 | 301516 | 28131 |
| audit_heads | 86 | 25406 | 1041289 | 1439 |
| intent_anchors | 86 | 5 | 0 | 18158 |
| policies | 0 | 13397 | 0 | 0 |
| audit_events | 13382 | 12 | 0 | 61 |
| alembic_version | 1 | 1 | 0 | 13 |
| approvals | 0 | 5 | 0 | 0 |
| intent_drafts | 0 | 3 | 0 | 1 |
| security_findings | 0 | 3 | 0 | 0 |
| risk_changes | 13400 | 3 | 0 | 0 |
| request_nonces | 0 | 3 | 0 | 0 |
| approval_backups | 0 | 3 | 0 | 0 |
| agents | 0 | 2 | 0 | 0 |
| browser_sessions | 0 | 2 | 0 | 0 |

Findings from these runs (missing indexes, single-worker vs multi-worker scaling) are in
[evaluation/README.md](../README.md#load-test).
