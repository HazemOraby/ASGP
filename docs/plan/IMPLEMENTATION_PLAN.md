# Implementation plan — branch `new-test-branch-with-newer-sdks-and-proxy`

Goal: move `main` (additive-score MVP) to the final hybrid design in `docs/context/DESIGN.md` §5–11 without a rewrite. Each phase lands as its own commit with tests. Status boxes are updated as work lands.

Design invariants every change must keep (DESIGN.md §6, §12):

- Hard rules first; no score, judge or adapter can override a rules BLOCK.
- Automation can only tighten. The judge never approves a high/critical action alone.
- Fail closed: errors, timeouts, invalid output → BLOCK or ESCALATE, never ALLOW.
- The judge never sees untrusted content (email/web/file bodies).
- Adapters never edit tool arguments: allow as-is or refuse.
- Local models only; no external AI APIs.
- No fabricated results: numbers only from `python -m demo.evaluate` runs.

## Phase 1 — Security fixes to the existing pipeline

| # | Change | Acceptance criteria |
|---|---|---|
| 1.1 | **API authentication with roles** (`admin`, `user`, `agent`) via `X-ASGP-Key` / `Authorization: Bearer`. Keys from `ASGP_API_KEYS`. `ASGP_AUTH_MODE=disabled` only outside `production` | Agent key cannot resolve approvals, update intent, register tools/agents/policies, revoke. `resolved_by` = principal name. Unauthenticated → 401, wrong role → 403. Production + disabled auth refuses to start |
| 1.2 | **Tool declarations**: `category` (read/write/external/delete/payment/admin/other), `path_parameters`, `destination_parameters` (defaults cover common names: `file`, `url`, `to`, …) | A declared/default path or destination parameter with an **empty allow-list → BLOCK** (`*_BOUNDARY_NOT_CONFIGURED`). List values checked element-wise. URL destinations matched by host; `@domain` entries match emails |
| 1.3 | **Risk engine rework**: per-action score (low 0 / medium 40 / high 50 / critical 60 + signals); session suspicion is monotonic (no washing); high/critical floor = ESCALATE; session ≥ 70 floor = ESCALATE; N blocks per session (default 5) auto-revokes the session | High/critical tools reach a human; low calls never lower risk; a poisoned session escalates instead of blocking everything; repeated blocks terminate the run |
| 1.4 | **Behavior analyzer** uses tool `category` (name substrings only as fallback) | `sync_files` registered as `external` triggers the data-staging rule |
| 1.5 | **Traceability**: actions record intent-anchor version + hash; decisions record `decided_by` layer and per-action risk; approvals record `resolved_by`; audit events include anchor hash + layer (old chains still verify) | Alembic migration `0006`; audit verification passes for old and new events |

## Phase 2 — Hybrid pipeline (DESIGN.md §6–7)

| # | Change | Acceptance criteria |
|---|---|---|
| 2.1 | **Intent drafting + human confirmation**: `POST /intents/drafts` (agent/user) drafts a scope from the registry; `POST /intents/drafts/{id}/confirm` (user/admin only) creates the session, optionally with edits; `…/reject` | Agent cannot confirm its own draft. High/critical tools appear as "needs approval each time". Confirmed anchor records `confirmed_by` |
| 2.2 | **Signed intent token** (gateway Ed25519 key): issued on confirm / re-issued after intent updates; carried by SDKs as `intent_token`; verified on every call for sessions that require it | Missing/forged/expired/stale-version token → hard BLOCK (`INTENT_TOKEN_*`). Public key at `GET /intents/public-key` |
| 2.3 | **Embedding alignment layer**: provider interface with `lexical` (old mock), `hashing` (deterministic, dependency-free) and `sentence-transformers` (local model, lazy import). Scores tool name + description + category + **arguments** | Provider failure → finding (fail closed). Alignment input includes arguments |
| 2.4 | **Local LLM judge** (Ollama) for the gray zone only: sees signed scope + structured call + prior call names/args, never untrusted content; strict JSON verdict | Invalid JSON / timeout / error → ESCALATE. Judge BLOCK tightens. Judge ALLOW only for non-high-impact tools in a non-suspicious session. `decided_by=judge` recorded |
| 2.5 | Settings + container wiring (`ASGP_ALIGNMENT_PROVIDER`, `ASGP_JUDGE`, `ASGP_OLLAMA_URL`, `ASGP_JUDGE_MODEL`, `ASGP_REQUIRE_INTENT_TOKEN`, `ASGP_INTENT_SIGNING_KEY`, `ASGP_MAX_BLOCKS_PER_SESSION`) | Defaults keep the stack runnable with no model downloads |

## Phase 3 — SDK adapters (DESIGN.md §9–10)

| # | Change | Acceptance criteria |
|---|---|---|
| 3.1 | **`ToolGuard` core** (framework-agnostic): verify, decision cache by call ID, block counter → `RunTerminated`, fail-closed, approval wait/consume, optional result scanning. Client sends API key + intent token | Unreachable gateway → BLOCK decision, tool never runs |
| 3.2 | **LangChain / LangGraph adapter**: `ASGPMiddleware` (`wrap_tool_call` / `awrap_tool_call`) and `asgp_wrap_tool_call` for `ToolNode`. Block → `ToolMessage(status="error")`. Escalate → `interrupt()` (needs checkpointer) or blocking poll. Resume re-run uses the call-ID cache | Tested against real `langchain` / `langgraph` packages |
| 3.3 | **Raw API loop adapter**: `GuardedToolbox` for OpenAI-style, Anthropic-style and Ollama tool calls | Blocked calls return `Blocked by ASGP: …` tool results |
| 3.4 | **Claude Agent SDK adapter**: `can_use_tool` permission callback + `PreToolUse` hook | Deny result carries the ASGP reason |

## Phase 4 — MCP gateway (DESIGN.md §5)

| # | Change | Acceptance criteria |
|---|---|---|
| 4.1 | **`asgp-gateway`**: MCP server that fronts upstream MCP servers (stdio), lists their tools, routes every `tools/call` through ASGP, forwards only on ALLOW / approved ESCALATE | Blocked call never reaches upstream; result returned as `isError` with reason |
| 4.2 | Optional tool auto-registration from config; optional **tool-result scanning** (quarantine injected output) | Injected upstream output is quarantined before the agent sees it |
| 4.3 | Config file + CLI for Claude Desktop / Cursor | Example config in `gateway/README.md` |

## Phase 5 — Verification

- All backend, SDK, adapter and gateway tests pass; `ruff` clean.
- Re-run `python -m demo.evaluate`; report changes honestly (new seeds for the new rules).
- Independent review of the diff against the invariants above.
- Update README, LIMITATIONS, and this plan's status.

## Out of scope for this branch (future work)

Exporting audit heads outside the DB; multi-agent chain of trust; per-client sessions for the Streamable-HTTP gateway; dashboard pages for drafts/policies; AgentDojo run. (Rate limiting, the Streamable-HTTP transport and the OpenAI Agents SDK adapter landed in ASGP-11; see Status.)

## Status

- [x] Context pack (`CLAUDE.md`, `docs/context/`, this plan)
- [x] Phase 1 — auth + roles, fail-closed boundaries, risk rework + run termination, category-based behavior, traceability (migration 0006)
- [x] Phase 2 — intent drafts + human confirmation, signed intent tokens, embedding layer (lexical/hashing/sentence-transformers), local Ollama judge for the gray zone, assistive LLM drafter (migration 0007)
- [x] Phase 3 — ToolGuard core; LangChain/LangGraph middleware + ToolNode wrapper (interrupt/resume, wait mode, result scanning); raw loop for OpenAI/Anthropic/Ollama formats; Claude Agent SDK permission callback + PreToolUse hook (tested on langchain 1.4.5, langgraph 1.2.15, claude-agent-sdk 0.2.166)
- [x] ASGP-38 - Claude Agent SDK PostToolUse scans results when explicitly enabled, including large results in overlapping 100,000-character chunks. A missing content guard fails at hook configuration; MCP output is quarantined, and unsafe built-in output, unscannable content or scanner failure stops the run. Adapter guide and focused tests added.
- [x] Phase 4 — `asgp-gateway` MCP proxy (stdio, mcp 2.3): routes every tools/call through ASGP, fail-closed, escalation wait, result scanning, name-clash prefixes, opt-in tool registration; end-to-end stdio test
- [x] ASGP-14 - with `scan_results`, the gateway scans every key and string of `structuredContent` (bounded, overlapping 100,000-character chunks) instead of dropping it. Clean structured output and `outputSchema` pass through; injected, unscannable or unscanned structured output (including when a text block of the same result is quarantined) is withheld with a quarantine notice and the result becomes `isError`. Tests cover clean pass-through, nested/key/split/late payloads, bounds and scanner failure. Full suite: 263 passed
- [x] ASGP-33 - URL upstream headers resolve from environment variables with separate connect/list and tool-call timeouts; failed stdio/HTTP transports reconnect with bounded backoff, refresh their tool catalog, and report unknown outcomes without replaying failed calls. Slow healthy tools do not restart the server. Gateway guide and integration tests added.
- [x] ASGP-30 - while an escalated call waits, the gateway polls ASGP every `approval_poll_seconds` and sends MCP progress notifications to clients that sent a `progressToken` (Streamable-HTTP now answers long calls over SSE). Timeouts and rejections return `APPROVAL_TIMEOUT` / `APPROVAL_REJECTED` (also `APPROVAL_EXPIRED`, `ASGP_UNAVAILABLE`) with a next step, not the original policy reason; the waiting SDK adapters (raw loop, LangChain wait mode, Claude Agent SDK, OpenAI Agents wait mode) use the same codes. Starting and ending a wait is logged. The gateway guide has recommended approval timeouts for Claude Code, Cursor and Claude Desktop. Tested with real MCP client sessions (in-memory and Streamable-HTTP). Full suite: 264 passed
- [x] ASGP-11 — in-memory sliding-window API rate limiting (per-key verify/drafts/consume/intent-token, per-IP failed auth; off in the test environment); `asgp-gateway --transport streamable-http` with optional bearer token (required off loopback); OpenAI Agents SDK adapter via tool input/output guardrails (openai-agents >= 0.3.3, tested on 0.26.2), including `Runner` runs with a scripted model. Full suite on Python 3.13: 208 passed, 0 skipped (210 after ASGP-18, 212 after ASGP-19) (openai-agents 0.26.2, claude-agent-sdk 0.2.189, langchain 1.5.2, langgraph 1.2.25, mcp 2.3.0)
- [x] ASGP-18 — per-IP auth-failure lockout lets through requests with a valid API key (checked with the existing constant-time `AuthConfig` lookup; an authenticator error keeps the lockout); missing or invalid keys still get `429`
- [x] ASGP-19 — reverse-proxy guidance in `docs/DEPLOYMENT.md` (uvicorn proxy headers trusted only for the proxy address, never `*`); tests show a trusted proxy gives each client its own auth-failure limit and an untrusted `X-Forwarded-For` is ignored. No repo deployment config sits behind a proxy, so none changed
- [x] ASGP-25 - `asgp-gateway register --config` discovers and registers configured upstream tools before intent drafting without an agent session or token; the first-time setup guide follows that order, the example covers all 14 filesystem tools, and confirming a draft without allowed tools returns a readable 422. Gateway and end-to-end tests cover the flow.
- [x] ASGP-21 - optional Redis sliding-window limits are atomic across workers, use Redis server time and cluster-safe keys, and fail closed with `503` if the store is unavailable. Limiter calls run outside the ASGI event loop; a failed attempt to record an already-rejected login preserves its `401`. CI runs the Redis integration test on every supported Python version; deployment guidance covers shared multi-worker setup.
- [x] ASGP-22 — OpenAI Agents SDK adapter: `approval_mode="interrupt"` maps ESCALATE onto the SDK's native tool approval (`needs_approval` → `result.interruptions` → `RunState.approve/reject` → resume). `resolve_asgp_approvals(state, guard)` settles paused calls from the ASGP decision; ASGP stays the authority (an SDK-only approval does not run the tool), the call is verified once (call-ID cache) and the approval is consumed exactly once. Default stays `"wait"`. Interrupt mode needs openai-agents >= 0.8.0 (tested on 0.8.0 with openai 2.20.0 and on 0.26.2); on versions without `rejection_message` the model sees the SDK's default rejection text. Full suite: 221 passed (with ASGP-25)
- [x] Phase 5 — 118 tests + ruff + frontend build/lint; migrations and full workflow verified on PostgreSQL 16 (found and fixed a pre-existing audit-hash time-zone bug); evaluation extended to 19 seeds with a main-vs-branch comparison; self-review tightened the judge (no relaxing calls with injection/behavior evidence); README/LIMITATIONS updated
- [x] ASGP-37 - dashboard has linked session, event and approval views, clearer loading/empty/error states, accessible focus and keyboard behavior, light/dark themes and ASGP branding. Approvals show redacted arguments and reasons before action, with a 5-second approval queue refresh and a 30-second full refresh. The React + CSS choice and alternatives are documented in `docs/DASHBOARD_UI_DECISION.md`; the team agreement is recorded on ASGP-37 (2026-12-03).
- [x] ASGP-29 — `asgp-gateway` advertises only tools registered in ASGP (`expose: "registered"`, default; `"all"` keeps every upstream tool). The registry is re-read at most every `tools_refresh_seconds` on `tools/list` and `tools/call`; changes send `notifications/tools/list_changed` (in-session on older protocols, `subscriptions/listen` on 2026-07-28+). Hidden tools called anyway are still verified and blocked by ASGP; an unreadable registry advertises nothing new. Session-forbidden tools stay listed (sessions are owner-only; ASGP blocks them). Full suite: 227 passed
- [x] ASGP-31 — MIT `LICENSE` at the root (Hazem's decision), complete metadata for `asgp-sdk` and `asgp-gateway` (PEP 639 license expression, readme, "ASGP team" as author, URLs, classifiers, keywords), `py.typed` in both, version single-sourced from each `__init__.py`. `scripts/packaging.py` builds sdists/wheels, runs `twine check --strict`, verifies `py.typed`/LICENSE in the wheels, and installs them into clean venvs (SDK alone; gateway from the two release wheels, `asgp-gateway --help`). CI runs the suite on Python 3.11/3.12/3.13 plus that packaging job; a `vX.Y.Z` tag publishes to GitHub Releases (not PyPI; the repo stays private). `CHANGELOG.md` and `docs/RELEASING.md` added
- [x] ASGP-27 — `ASGPClient` reuses one `httpx.Client` (closeable, context manager) and retries connection errors, `5xx` and `429` up to `max_retries` (default 2) with jittered backoff, honouring `Retry-After` up to `max_retry_after_seconds` (default 10; longer waits fail at once). Other `4xx` and read timeouts are not retried; signed requests are signed again per attempt. `ToolGuard` still blocks every call it cannot verify, but reports `ASGP_UNAVAILABLE` / `ASGP_RATE_LIMITED` and counts them toward `max_unavailable` (default 10 consecutive, reset by any decision; ends the run with `RUN_TERMINATED_ASGP_UNAVAILABLE`), not `max_blocks`. Refused requests (`ASGP_REQUEST_REJECTED`) and unexpected errors (`ASGP_VERIFICATION_ERROR`) still count as blocks. Same settings in the gateway config. Full suite: 282 passed
- [x] ASGP-47 — advisory bypass checks (DESIGN.md §10.1). `check_coverage` per adapter: LangGraph/`create_agent` (ToolNode tools without an ASGP wrapper → unguarded; custom nodes → unchecked unless listed in `trusted_nodes`), OpenAI Agents (function tools without the ASGP input guardrail and hosted tools → unguarded; MCP servers → unchecked; handoffs followed), Claude Agent SDK (no PreToolUse hook: `allowed_tools`, `bypassPermissions` and `acceptEdits` skip `can_use_tool`). Start-of-run intent check: `ToolGuard.check_intent`/`require_intent` (missing, malformed, other session, expired; signature with the public key), built into `ASGPMiddleware(require_intent=True)` via `before_agent`, so the model is never called. Both documented as reducing, not removing, the risk (`docs/LIMITATIONS.md`, `sdk/README.md`). Full suite: 338 passed
- [x] ASGP-50 — end-to-end overhead KPIs. `GuardDecision` carries `client_latency_ms` (what the agent waited) next to `server_latency_ms` (backend pipeline); `ApprovalOutcome.waited_ms` records approval waits in the SDK and the gateway; `on_decision`/`on_approval` hooks collect them and can never change a decision. The gateway logs one `Governance for …` line per call. `GET /metrics/pipeline` adds aggregate `approval_wait_ms` (resolved count, median, P95, max; pending and expired counts). `python -m demo.bench_overhead` writes `evaluation/latest/OVERHEAD.md` (SDK round trip vs pipeline; MCP direct vs through the gateway; machine stated). The evaluation report adds the benign (legitimate) escalation rate and escalations by label; it has no human in the loop, so it reports no approval wait times. Full suite: 330 passed
- [x] ASGP-55 — CI job "Backend on PostgreSQL" (postgres:16 service): `alembic upgrade head` → `downgrade base` → `upgrade head` on an empty database, `alembic check` for model/migration drift, then the whole Python suite with `ASGP_TEST_DATABASE_URL` (root `conftest.py` points every test app at PostgreSQL and recreates the schema before each test). `alembic check` found one drift (approvals.action_id: the model declared a unique index, migration 0002 created a unique constraint plus a plain index); the model now matches the migration, so the database is unchanged. Local command in `docs/DEPLOYMENT.md`. Full suite: 325 passed on PostgreSQL 16; on SQLite 324 passed, 1 skipped (the PostgreSQL-only check)
- [x] ASGP-54 — intent drafts are owner-only. Each draft has an `owner`, the human who must confirm it: a user/admin key drafts for itself, an agent key must name a configured user/admin key (`owner` in the request). Read, confirm and reject answer 404 to every other key, administrators included; the creating agent may read the status. Migration 0009 adds the column; legacy drafts stay unowned (404 for everyone) and pending ones are expired. Full suite: 336 passed
- [x] ASGP-40 — interrupt-mode approvals report how they ended: LangGraph gives the model `APPROVAL_REJECTED` / `APPROVAL_EXPIRED` (not the escalation reason) and `resolve_asgp_approvals` rejects with that message instead of `APPROVAL_NOT_GRANTED`. A lookup that fails because ASGP is unreachable is `unavailable`, not a final denial: LangGraph pauses again, OpenAI Agents leaves the item pending, the gateway keeps waiting for up to `approval_max_unavailable_polls` (default 5) failed checks in a row (noted in the progress message) and `ASGPClient.wait_for_approval` tolerates `max_unavailable_polls`. The call still never runs without a consumed approval for that action. Full suite: 337 passed
- [x] ASGP-41 — the MCP gateway relays the upstream's progress for an allowed call to the client (numbers only, under the gateway's own message, counting on from the approval wait's progress). A client cancellation stops the approval wait without consuming the approval (each poll only looks it up; it is consumed once granted and not cancelled), the call is never sent upstream afterwards, and a cancel during the upstream call is passed to the upstream (mcp 2.3.0 sends `notifications/cancelled`). Every case is logged. Tested with real MCP sessions in memory, over Streamable-HTTP (uvicorn) and end to end over stdio. Full suite: 398 passed, 1 skipped
- [x] ASGP-42 — the MCP gateway refuses sampling, elicitation and roots requests from upstreams by design (`upstream_client_options` sets no handler for them, so mcp advertises none of the three and answers `INVALID_REQUEST`, as their own requests on 2025-11-25 and inside `InputRequiredResult` on 2026-07-28); a connection that would offer any of them is refused, a refused request during a call is logged, and upstream log messages go to the gateway log only. Tested with a real stdio upstream on both protocol versions. Full suite: 390 passed, 1 skipped
- [x] ASGP-28 — an expired or stale intent token (`INTENT_TOKEN_EXPIRED` / `INTENT_TOKEN_STALE`) still blocks every call, but the backend no longer raises session risk for it or counts it toward `max_blocks_per_session`, and `ToolGuard` neither counts it toward `max_blocks` nor caches it; the model gets a message saying the session owner must issue a new token. Forged, malformed, missing and other-session tokens count as before. `ToolGuard`/`ASGPClient` accept a token provider (`IntentTokenFile` or any callable; a failing provider blocks with `INTENT_TOKEN_UNAVAILABLE` before anything is sent), and the gateway reads `ASGP_INTENT_TOKEN_FILE` / `asgp.intent_token_file` on every call (refuses to start if it is missing or empty). Token lifecycle documented in the gateway and SDK READMEs. Tests cover the backend counters, SDK expiry/stale/renewal and the gateway token file through a real MCP client
- [x] ASGP-56 — dashboard tests with Vitest + Testing Library (jsdom, mocked `fetch`), run by `pnpm test` in the frontend CI job. Covered: Approve stays disabled when the action details cannot be loaded (also for an event from another session), reasons and only redacted arguments are shown, approve/reject send the exact approval, buttons are disabled while a decision is in flight, an expired approval (409) is reported, no key → 401 shown and nothing actionable, a saved key is sent on every call, and the approval queue refreshes every 5 s. Mutation checks: removing the "details missing" guard fails 3 tests; changing the refresh interval fails 1. 13 tests
- [x] ASGP-57 — CI publishes `pip-audit` reports for Python and runs `pnpm audit` for the frontend; high/critical dependency changes fail pull requests while lower severities stay visible in artifacts. Dependabot checks Python, pnpm and GitHub Actions weekly. The policy is documented in contributor notes.

## Design v4 alignment (branch `design-v4-alignment`)

Brings the code in line with `docs/design/ASGP_Analysis_and_Design_v4.pdf`. Details and the
decisions taken are in `docs/design/PHASE2_PLAN.md`; the line-level list is in
`docs/design/GAP_REPORT.md`.

- [x] Design v4 documents under `docs/design/`
- [x] Migration 0008 and models: `sessions.owner`, `policies.owner`, `policies.expires_at`, `tools.preapprovable`; legacy rows fail closed (unowned active sessions are revoked)
- [x] Record the session owner on direct creation and on draft confirmation (FR-3.2)
- [x] Owner-only access to sessions, approvals, audit, risk and findings; 404 for non-owners, admins included (FR-2.7, FR-3.3, FR-10.4, FR-12.2, FR-13.5)
- [x] Human keys refused on agent-only endpoints: verify, consume (FR-1.4)
- [x] `preapprovable` flag on tools, refused for payment / delete / admin / critical tools (FR-4.3)
- [x] Per-user deny rules (FR-6.3)
- [x] User pre-approvals: `preapprove` effect, pipeline step, `decided_by = user_policy` (FR-6.4, FR-7.10)
- [x] Approved approvals expire; consume checks the expiry (FR-9.3)
- [x] Repo docs: DESIGN, LIMITATIONS, README, CLAUDE.md

Not verified on this branch: migration 0008 was run on SQLite only (no PostgreSQL in the build
environment); the Ollama judge and drafter paths were not run.

Not done here (follow-ups): dashboard pages for intent drafts, policies and pre-approvals; the
false-positive fixes L03 and L06; anything from `judge-release-injection-signal`.
