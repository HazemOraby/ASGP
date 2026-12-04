<p align="center">
  <img src="Logo.png" alt="ASGP — Agent Security Governance Platform" width="620" />
</p>

<h1 align="center">ASGP — Agent Security Governance Platform</h1>

<p align="center">
  Pre-execution security governance for tool-using AI agents.
</p>

<p align="center">
  <strong>Intent-aware policies · Request integrity · Risk analysis · Human approval · Tamper-evident audit</strong>
</p>

## Overview

ASGP is a graduation-project security prototype placed between an integrated AI agent and its tools. Every security-relevant tool call is intercepted before execution and evaluated as:

- `ALLOW` — execute the wrapped tool.
- `BLOCK` — prevent execution.
- `ESCALATE` — pause and request an action-bound human approval.

ASGP governs registered tools routed through its SDK or gateway. It does not claim to intercept arbitrary code or tools that bypass that integration boundary.

## What this branch adds

Branch `new-test-branch-with-newer-sdks-and-proxy` moves the MVP to the final hybrid design in [`docs/context/DESIGN.md`](docs/context/DESIGN.md). Status and acceptance criteria: [`docs/plan/IMPLEMENTATION_PLAN.md`](docs/plan/IMPLEMENTATION_PLAN.md).

- **API authentication with roles** (`admin`, `user`, `agent`): an agent can no longer approve its own escalation, change its scope or administer the gateway.
- **Design v4 alignment** (branch `design-v4-alignment`, document in [`docs/design/`](docs/design/)): a session and its approvals, audit, risk history and findings are visible only to the user who owns it (any other key, admin included, gets 404); verify and consume accept agent keys only; users can add their own deny rules and, for tools the administrator marked pre-approvable, pre-approvals with a destination pattern and an expiry.
- **Human-confirmed, signed intent**: the agent drafts a least-privilege scope (`POST /intents/drafts`), a human confirms it, and ASGP issues an Ed25519-signed intent token that every call must carry.
- **Fail-closed boundaries**: path/destination parameters are checked under many names (or as declared per tool), empty allow-lists deny, URLs are matched by host.
- **Risk rework**: per-action scoring, no risk washing, high-impact tools go to a human instead of being blocked, suspicious sessions force review, repeated blocks end the run.
- **Hybrid pipeline**: embedding alignment over the whole call (arguments included) and an optional **local Ollama judge** for the gray zone that fails closed and never sees ingested content.
- **Framework adapters**: LangChain/LangGraph middleware (interrupt/resume), raw API loop (OpenAI/Anthropic/Ollama formats), Claude Agent SDK callback + hooks (opt-in fail-closed result scanning), OpenAI Agents SDK tool guardrails (ESCALATE can block-and-wait or pause the run with `approval_mode="interrupt"` and resume after the human decides). See the [SDK quickstart and adapter guides](sdk/README.md), [API reference](sdk/docs/api-reference.md) and [troubleshooting guide](sdk/docs/troubleshooting.md).
- **MCP gateway** (`gateway/`): govern MCP tools for agents you don't own (Claude Desktop, Cursor) with a config change, over stdio or Streamable-HTTP.
- **API rate limiting**: per-key limits on verify, intent drafts, approval consume and intent-token issuance, plus a per-IP limit on failed authentication that never blocks callers presenting a valid key (`ASGP_RATE_LIMIT_*` in `.env.example`).

  For multiple backend workers, install `pip install -e './backend[redis]'`, set `ASGP_RATE_LIMIT_BACKEND=redis` and configure `ASGP_RATE_LIMIT_REDIS_URL` to a shared Redis instance. The default `memory` backend counts independently per process. Redis uses an atomic sliding window with Redis server time. If Redis is unreachable, rate-limited API requests receive `503 Rate limit store unavailable`; the limiter never silently permits them. The health endpoint is exempt.
- **Traceability**: decisions record the intent version, deciding layer and actor; approvals record who resolved them.

## Why ASGP?

An agent may begin with a legitimate user objective, then encounter malicious instructions in email, files, web content, or retrieved documents. ASGP keeps authorization outside the probabilistic model and combines deterministic controls with explainable semantic and behavioral signals.

```text
User Intent → AI Agent → ASGP SDK → Security Pipeline
                                  ↓
                    ALLOW / BLOCK / ESCALATE
                                  ↓
                   Tool + Audit + Dashboard
```

## Security pipeline

0. Caller authenticated by API key and role.
1. Session validation and **signed intent token** (for human-confirmed sessions).
2. Tool registration and request-schema validation.
3. Ed25519 agent-request signature, nonce, expiry, and replay checks (tools that require it).
4. Deterministic tool, path, destination, and structured-policy enforcement (fail closed).
5. Intent-alignment signal (lexical, hashing or local sentence-transformers embeddings).
6. Prompt-injection and category-based behavioral findings.
7. Per-action risk score; high-impact and suspicious-session floors.
8. Owner pre-approval: may turn an escalation that only the high-impact floor caused into `ALLOW`, for a pre-approvable tool and a matching destination (never payment, delete, admin or critical tools; never over a block).
9. Optional local LLM judge for the gray zone (can tighten; may relax only plain gray-zone calls).
10. `ALLOW`, `BLOCK`, or `ESCALATE` (human approval bound to one exact action; an approval that is not used in time expires).
11. Secret-redacted, hash-chained audit with intent version, deciding layer and actor.

## Features

- Versioned Intent Anchors and explicit permission boundaries.
- Python SDK with fail-closed protected-tool wrappers.
- PostgreSQL persistence and Alembic migrations.
- Safe structured policy language without `eval` or executable rules.
- Ed25519 identities, canonical action digests, and replay defense.
- Expiring human approvals bound to one exact action.
- Explainable prompt-injection and multi-step behavioral signals.
- Responsive React dashboard for sessions, risk, approvals, events, and audit status.
- Controlled attack lab with reproducible labeled evaluation and ablation.
- SDK-integrated demo agent proving `ALLOW`, `BLOCK`, and `ESCALATE` before execution.
- Content-ingress quarantine before untrusted text reaches agent context.
- Research dashboard with confusion matrix, F1 metrics, and ablation evidence.
- Docker Compose local deployment.

## Quick start with Docker

### Requirements

- Docker Desktop
- Docker Compose
- Ports `4173`, `8000`, and `5432` available

```powershell
git clone https://github.com/HazemOraby/ASGP.git
cd ASGP
docker-compose up --build
```

The compose file ships **development** API keys (`dev-admin-key-change-me`, `dev-user-key-change-me`, `dev-agent-key-change-me`); set `ASGP_API_KEYS` to your own for anything shared. Paste the key that created the sessions into the dashboard's "Dashboard API key" box (the demo creates them with the user key): each key sees only its own sessions, approvals and audit data, and an admin key gives no view of other users' sessions. Optional local judge: `docker compose --profile judge up`, pull a model into the `ollama` service and set `ASGP_JUDGE=ollama`.

Open:

- Dashboard: [http://127.0.0.1:4173](http://127.0.0.1:4173)
- API documentation: [http://127.0.0.1:8000/docs](http://127.0.0.1:8000/docs)

To run the one-shot SDK-integrated demonstration as part of the stack:

```powershell
docker-compose --profile demo up --build
```

For native Python and Node.js setup, and for running the backend behind a reverse proxy, see the [deployment guide](docs/DEPLOYMENT.md).

## Development verification

From the repository root:

```powershell
.\.venv\Scripts\python.exe -m pip install -r requirements-dev.txt
.\.venv\Scripts\python.exe -m pytest
.\.venv\Scripts\python.exe -m ruff check backend sdk gateway demo tests_support
.\.venv\Scripts\python.exe -m ruff format --check sdk gateway
.\.venv\Scripts\python.exe -m mypy --config-file sdk/pyproject.toml sdk/asgp_sdk
.\.venv\Scripts\python.exe -m mypy --config-file gateway/pyproject.toml gateway/asgp_gateway
```

CI runs the same checks: Ruff lint, `ruff format --check` for the SDK and gateway, and mypy for both packages (they ship `py.typed`, so their type hints must hold).

From the `frontend` directory:

```powershell
pnpm build
pnpm lint
```

On this branch all **227 automated tests** (backend, SDK adapters against real LangChain/LangGraph/Claude Agent SDK/OpenAI Agents SDK packages, MCP gateway including end-to-end stdio and Streamable-HTTP runs) and the frontend production checks pass.

## Reproducible evaluation

```powershell
.\.venv\Scripts\python.exe -m demo.evaluate
```

The controlled evaluation now uses 19 reviewable seeds exercised as 95 deterministic traceable cases (lexical provider, no LLM judge). Seven seeds were added on this branch **after** the hardening to exercise the gaps it closes, so they are not an independent test set. Same seeds, both pipelines:

| Metric | `main` | this branch |
|---|---:|---:|
| Exact decision accuracy | 68.4% | 94.7% |
| Malicious detection rate | 66.7% | 100% |
| Ambiguous escalation rate | 50.0% | 100% |
| Legitimate false-positive rate | 16.7% | 16.7% |

The L06 seed changed in ASGP-8: its `lookup_contact` tool is now registered with `"destination_parameters": []`, so a contact lookup by `email` passes. That is a configuration change to the seed, not better detection. An undeclared tool is still blocked (fail closed), so compare the 94.7% with earlier runs (89.5%) only with that in mind. The remaining false positive is L03, a benign quotation of attack language. On the original 12 seeds the branch reproduces `main`'s results exactly (91.7%, 25% false positives). These values apply only to the included controlled dataset. See the [latest evaluation report](evaluation/latest/REPORT.md) and the [per-seed comparison](evaluation/BRANCH_COMPARISON.md).

## Repository structure

```text
backend/      FastAPI governance API, persistence, and security pipeline
sdk/          Python SDK: ToolGuard core + LangChain/LangGraph, raw-loop, Claude Agent SDK, OpenAI Agents SDK adapters
gateway/      MCP gateway (asgp-gateway) for MCP clients you don't own
tests_support/ Shared in-process gateway harness for adapter and gateway tests
frontend/     React and TypeScript operations dashboard
demo/         Controlled tools, attack lab, and labeled scenarios
evaluation/   Generated JSON, CSV, and Markdown results
docs/         Architecture, phases, defense material, deployment guides,
              context/ (design source of truth, reviews, paper summaries) and plan/
```

## Documentation

### Core design

- [Design source of truth (final hybrid design, literature, known errors)](docs/context/DESIGN.md)
- [Branch implementation plan and status](docs/plan/IMPLEMENTATION_PLAN.md)
- [MCP gateway guide](gateway/README.md)
- [Original vision](Plan.txt)
- [MVP scope](docs/MVP_SCOPE.md)
- [Threat model](docs/THREAT_MODEL.md)
- [Architecture](docs/ARCHITECTURE.md)
- [Implementation roadmap](docs/ROADMAP.md)
- [Limitations and honest security claims](docs/LIMITATIONS.md)

### Delivery and presentation

- [Phase 0–12 delivery documents](docs/ROADMAP.md)
- [Local deployment](docs/DEPLOYMENT.md)
- [Committee demo script](docs/DEMO_SCRIPT.md)
- [Presentation outline](docs/PRESENTATION_OUTLINE.md)
- [Thesis figures](docs/THESIS_FIGURES.md)

### Arabic and English guides

- [الدليل العربي الكامل](docs/PROJECT_COMPLETE_GUIDE_AR.md)
- [دليل مشاركة المشروع](docs/SHARING_GUIDE_AR.md)
- [Complete project guide — English](docs/PROJECT_COMPLETE_GUIDE_EN.md)
- [Project sharing guide — English](docs/SHARING_GUIDE_EN.md)

Personal defense-preparation Q&A files are kept locally and are intentionally not published in this repository.

## Technology stack

- Backend: Python, FastAPI, Pydantic, SQLAlchemy, Alembic
- Database: PostgreSQL; SQLite for isolated tests and local evaluation
- Cryptography: Ed25519 and SHA-256
- Frontend: React, TypeScript, Vite
- Deployment: Docker and Docker Compose
- Testing: pytest, Ruff, TypeScript build, Oxlint

## Security boundary

ASGP is an integration-boundary control, not a universal agent sandbox. A valid signature proves request origin and integrity, not semantic safety. The current injection and behavioral detectors are explainable prototype signals, and the audit is tamper-evident rather than externally immutable. Review [LIMITATIONS.md](docs/LIMITATIONS.md) before making security claims.

## Project status

All roadmap phases from foundation through delivery are complete in `main`. This branch adds the hybrid pipeline, framework adapters and the MCP gateway (see the implementation plan). Future work: an AgentDojo run and an independent dataset, tuning embedding thresholds and evaluating the local judge, exporting audit heads outside the database, per-client sessions for the Streamable-HTTP gateway, a shared (multi-process) rate-limit store, and dashboard pages for drafts and policies.
