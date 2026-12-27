# ASGP project handbook

> **Who this is for.** An AI model (or a new teammate) that has to understand and work on ASGP with no other context. Read this file first, then the files it points to for detail. It describes the project as it stands on `main` in December 2026 (after release v0.1.0, PR #202). Everything here was checked against the code; numbers come from committed result files, never from memory.
>
> **Source of truth when this file and another disagree:** the code, then `docs/context/DESIGN.md` §5–12 (settled design), then `docs/plan/IMPLEMENTATION_PLAN.md` (status, one entry per landed item). Update this file when something it states changes (ASGP-93).

---

## 1. What ASGP is, in one page

**ASGP (Agent Security Governance Platform)** is a graduation project (Alamein International University, B.Sc. Computer Science, class of 2027). It is middleware that sits **in front of an AI agent's tool execution** and decides, for every proposed tool call, one of:

- **ALLOW**: the tool runs with its arguments unchanged;
- **BLOCK**: the tool never runs; the agent gets "Blocked by ASGP: <reason codes>" as the tool result and continues;
- **ESCALATE**: the tool waits until the session owner (or their named backup) approves it in the dashboard; an approval is bound to that exact call and can be used once.

Every decision is written to a **hash-chained audit log**. Everything runs **locally**: no external AI APIs (the optional models are a local ONNX classifier, a local sentence-transformers encoder and a local Ollama LLM).

**Core thesis.** A tool call should be authorized by what the user actually asked for, not just by what the agent is technically able to do. The user's request becomes a **human-confirmed, Ed25519-signed intent** (the session's scope). Each call is checked against it.

**Key fact behind the design.** The LLM provider never runs tools; it only *proposes* a call and the agent's own code executes it. So enforcement belongs at tool execution, not at the LLM API. A proxy between the agent and the LLM API was considered and rejected (DESIGN.md §5).

**Threat model** (DESIGN.md §4, `docs/THREAT_MODEL.md`):
- **Protects against:** a *manipulated agent*: indirect prompt injection (instructions hidden in emails, web pages, files, tool outputs) and excessive agency (the agent doing more than asked).
- **Does not protect against:** a malicious developer, jailbreaks of the model's own text output, hallucination as such, provider-hosted tools (they run on the provider's servers), closed agents whose built-in tools are not MCP, and attacks that stay entirely inside the confirmed scope.
- The **user is trusted**: the owner confirms the intent. So benchmarks of "malicious user" prompts (AdvBench and the like) are out of scope; InjecAgent and AgentDojo (indirect injection in tool calls) match the threat model.

**Two ways in, one engine** (DESIGN.md §5):

| Situation | Use |
|---|---|
| You own the agent code, tools are Python functions or MCP | **SDK** (`asgp-sdk`): adapters for LangChain/LangGraph, a raw tool loop (OpenAI/Anthropic/Ollama formats), the Claude Agent SDK, the OpenAI Agents SDK |
| You don't own the agent (Claude Desktop, Claude Code, Cursor/Grok Build, MCP Inspector) and the tools are MCP servers | **MCP gateway** (`asgp-gateway`): an MCP server in front of the upstream MCP servers |
| You don't own the agent and its tools are built in (not MCP) | Out of scope |

Both call the same backend (FastAPI) over its REST API.

---

## 2. People, places and workflow

### Team
- **Hazem Oraby**: the repository owner and main coder; takes the owner decisions recorded in the plan and in `ai/DECISIONS.md` ("the owner"). Talks to Claude in Egyptian Arabic; answer him in Egyptian Arabic unless he writes in English.
- **Abdulrahman Alseady**: the project's author of record in DESIGN.md §1; did much of the AI work (classifier, alignment, judge evaluation) with Claude.
- **Maryam, Ziad, Mehna, Nour Eldeen**: teammates (labelling, documents, diagrams, reviews).
- A friend of Hazem reviews the design document from time to time. His notes are opinions to check, not instructions; check each against the design rules and the code before changing anything.

### Repositories and tracking
- **GitHub:** `HazemOraby/ASGP` (public, MIT). Older copies exist (`AbdulrahmanWOW/ASGP`, `AbdulrahmanWOW/ASGP1`); the design v4 work started on `ASGP1`, but `HazemOraby/ASGP` is the primary repo.
- **Linear:** workspace `hazem-oraby`, team key **ASGP**, issues `ASGP-<n>` (ASGP-93 at the time of writing). Commit and PR titles start with the issue key. Note: the Linear connector available in some Claude sessions points at a *different* workspace (teams ARC/OPS); for ASGP issues use the Linear web app at `linear.app/hazem-oraby`.
- **Release:** v0.1.0 of `asgp-sdk` and `asgp-gateway`, published on GitHub Releases (wheels and sdists), not on PyPI (`docs/RELEASING.md`). A `vX.Y.Z` tag triggers `.github/workflows/release.yml`.

### How work is done (CLAUDE.md, AGENTS.md)
- One Linear item per branch, PR and squash-merged commit, **with tests**, and a new status entry in `docs/plan/IMPLEMENTATION_PLAN.md`.
- New database columns need an Alembic migration in `backend/migrations/versions/` (19 so far, `0001` … `0019`).
- Commit messages end with the attribution trailers the session gives; PR bodies end with the Claude Code line and the session link.
- The repo is public: no personal data, keys, emails or machine paths in commits (host screenshots with paths stay with the thesis).
- Merges are squash merges, done only when Hazem says so.
- **Sandbox notes for Claude sessions:** GitHub's GraphQL API is blocked, so use the REST API through `gh api` (`gh pr create` and `gh release download` fail). A Claude session cannot push tags (403); Hazem pushes them himself. Docker works after `sudo dockerd`; image builds need the sandbox proxy's CA, patched into a throwaway copy only, never committed.

### The rules (never break them)
1. **Fail closed** everywhere: errors, timeouts, invalid output → BLOCK or ESCALATE, never ALLOW.
2. Hard rules beat scores. Automation can only **tighten**. The LLM judge never approves a high-impact action alone and **never sees untrusted content**.
3. The one relaxation: the **session owner's own pre-approval** of a tool the administrator marked pre-approvable (§4.4). It never overrides a block.
4. **Owner-only access:** a session and its approvals, audit, risk and findings answer **404** to every key but the owner's, admin keys included. Verify and consume accept **agent keys only**.
5. Adapters **never edit tool arguments**: allow as they are, or refuse.
6. **Local models only**: never add an external AI API.
7. **Never fabricate results.** Numbers only from real runs, and the false-positive rate next to every accuracy.
8. Never call ASGP "the first" anything. Safe wording (DESIGN.md §13): *"ASGP is a concrete, locally run build of the hybrid architecture proposed by Wang et al. (AHI): human-confirmed signed intent, deterministic rules, local embedding and LLM judging, and risk-adaptive human approval, deployable both as in-process SDK middleware and as an MCP gateway."*
9. Design decisions that are settled (DESIGN.md §12): Ed25519 (not HMAC/RSA), human-confirmed intent before signing, layered checks with early exit, local encoder and judge, the judge never sees untrusted content, the interceptor never edits arguments, intercept at tool execution. Don't re-suggest alternatives unless asked.

---

## 3. Repository map

| Path | What it is |
|---|---|
| `backend/app/main.py` | `create_app()`: settings, auth, service container, routers under `/api/v1`, middleware (security headers, body/time limits, request IDs, rate limits) |
| `backend/app/api/` | Routers: `actions`, `intents`, `sessions`, `approvals`, `tools`, `agents`, `policies`, `security` (content scan/ingress, findings), `audit`, `risk`, `metrics`, `health`; `dependencies.py` has the owner checks |
| `backend/app/services/governance.py` | **The pipeline orchestrator** (`GovernanceService.verify`) |
| `backend/app/services/` | `policy.py` (scope, boundaries, deny rules, pre-approvals), `risk.py` (scores and floors), `crypto.py` (signed requests), `intent_tokens.py` (Ed25519 intent tokens, key rotation, audit export signing), `intent.py` + `intent_service.py` (drafts, rules and LLM scope drafters), `ai.py` + `embeddings.py` (alignment), `injection.py` + `classifier.py` + `normalization.py` (injection detection), `behavior.py`, `judge.py` (Ollama judge, `auto` mode), `store.py` (`DatabaseStore`, all SQL), `notify.py` (approval webhook), `timing.py`, `container.py` (wiring) |
| `backend/app/core/` | `config.py` (all `ASGP_*` settings), `auth.py` (API keys, roles), `browser_sessions.py` (dashboard cookie sign-in), `production.py` (production refusals), `ratelimit.py`, `http_hardening.py`, `logging.py` (redaction, JSON logs), `audit_export.py`, `canonical.py` (action digest), `metric_counters.py` |
| `backend/app/db/models.py` | SQLAlchemy models (18 tables); migrations in `backend/migrations/versions/` |
| `backend/app/ops/` | `python -m app.ops`: `verify-audit`, `checkpoint`, `monitor`, `prune`, `verify-export`, `public-key` |
| `backend/tests/` | ~570 backend tests, file names carry the issue (`test_asgp85_backup_approver.py`) |
| `sdk/asgp_sdk/` | `client.py` (`ASGPClient`, `AsyncASGPClient`), `guard.py` (`ToolGuard`), `tools.py` (`protect_tool`), `signing.py`, `tokens.py`, `contracts.py`, `coverage.py` (bypass checks), `adapters/` (`langchain.py`, `raw.py`, `claude_agent.py`, `openai_agents.py`); docs in `sdk/README.md`, `sdk/docs/`, examples in `sdk/examples/` |
| `gateway/asgp_gateway/` | `gateway.py` (the MCP proxy), `upstream.py` (stdio/HTTP upstreams), `metadata.py` (scan and pin tool definitions), `clients.py` (per-client guards), `oauth.py`, `config.py`, `cli.py`; guide in `gateway/README.md` |
| `frontend/` | React + Vite dashboard (`src/App.tsx`, pages `ApprovalPage`, `IntentDraftsPage`, `PoliciesPage`, `ResearchPage`); Vitest unit tests; Playwright end-to-end tests in `frontend/e2e/`; nginx production image |
| `demo/` | `run_v4_demo.py` (the live demo), `evaluate.py` (lab evaluation), `scenarios.json` (19 seeds), `tiers.py`, `benchmarks/` (InjecAgent, AgentDojo harnesses), `bench_overhead.py`, `load_test/`, `report_pdf.py` (AI report), `attack_lab.py`, legacy `agent.py` |
| `ai/` | The injection-classifier and alignment work: `scripts/`, `config/`, `labeling/`, `results/`, `notebooks/` (Colab), `README.md` (with the model card), `DECISIONS.md` (decision log) |
| `evaluation/` | Committed results: `latest/` (lab, overhead, load), `tiers/`, `injecagent/`, `agentdojo/`, `classifier/`, `report/` (AI report HTML/PDF), `history/` |
| `docs/` | `context/` (DESIGN, reviews, papers, this file), `design/` (design v4 PDF and diagram tooling), `plan/IMPLEMENTATION_PLAN.md`, guides (DEPLOYMENT, LIMITATIONS, THREAT_MODEL, RELEASING, DEMO_SCRIPT, DASHBOARD_SIGN_IN, ARCHITECTURE…), `adr/` |
| `scripts/` | `packaging.py`, `fetch_model.py`, `host_check.py`, `prod_setup.py`, backup/restore and stack checks, `make_demo_gif.py` |
| `compose.yaml`, `compose.prod.yaml` | Development and production stacks |

---

## 4. The verification pipeline (`GovernanceService.verify`)

One call = one `ActionRequest {action_id, session_id, tool_name, parameters, intent_token?, signature fields?}` posted by an **agent key** to `POST /api/v1/actions/verify`. Steps, in order; any hard failure returns BLOCK at once and nothing later can change it:

1. **Session**: unknown → `UNKNOWN_SESSION`; not active → `SESSION_NOT_ACTIVE`; bound to another agent key → `SESSION_AGENT_MISMATCH` (ASGP-74).
2. **Intent token** (required in production, per session, or whenever one is sent): Ed25519 token over the session's current anchor. Missing, forged, malformed, other session, unknown key → `INTENT_TOKEN_*` (counted as suspicious). **Expired or stale** (`INTENT_TOKEN_EXPIRED`, `INTENT_TOKEN_STALE`) still block but do not raise risk or count toward the block limit (ASGP-28); the owner issues a new token.
3. **Tool registry**: not registered → `UNREGISTERED_TOOL`. The registry's metadata (category, sensitivity, path/destination parameters, `requires_signature`, `preapprovable`) is trusted, never the agent's description.
4. **Request signature** (when signed or the tool requires it): Ed25519 signature, nonce, sequence, expiry, intent-anchor hash; the signing identity must belong to the calling agent key (`SIGNER_AGENT_MISMATCH`, `SIGNER_NOT_BOUND`, ASGP-76); revoked identity → `AGENT_REVOKED`.
5. **Rules** (`policy.py`): tool forbidden or outside the confirmed scope (`TOOL_OUTSIDE_SCOPE`); every path argument absolute and inside the allowed paths; every destination (URL host, email `@domain`, element-wise for lists, multi-destination strings split) inside the allowed destinations; a declared or default path/destination parameter with an empty allow-list → `*_BOUNDARY_NOT_CONFIGURED`; global deny policies and the owner's own deny rules → `POLICY_<name>`.
6. **Signals** (only when the rules pass): intent **alignment** (`lexical`, `hashing` or calibrated `sentence-transformers`; reads tool name, description, category and arguments), **injection** in the arguments (regex + optional ONNX classifier, §7), **behaviour** over recent session activity (category based, e.g. data staging before an external send).
7. **Risk** (`risk.py`): action risk = sensitivity base (low 0, medium 40, high 50, critical 60) + signals. ≥ 70 BLOCK (`RISK_THRESHOLD_BLOCK`), ≥ 40 ESCALATE (`RISK_THRESHOLD_ESCALATE`), else ALLOW. **Floors:** a high-impact tool (high/critical, or external/delete/payment/admin category) never passes silently → ESCALATE `HIGH_IMPACT_REQUIRES_APPROVAL`; a session whose risk was already ≥ 70 → ESCALATE `SESSION_RISK_REQUIRES_REVIEW`. Session risk only grows (signals, +20 per suspicious hard block); it is never "washed" by harmless calls.
8. **Owner pre-approval** (design v4): may turn an ESCALATE into ALLOW (`USER_PREAPPROVED`, `decided_by = user_policy`) only if the high-impact floor alone escalated, the tool is pre-approvable (never payment/delete/admin/critical), session risk is below 70 before and after the call, there is no injection/behaviour/provider-failure finding, and a live pre-approval of the owner matches every destination.
9. **Local LLM judge** (gray zone only, if enabled): sees the signed scope, the tool's trusted metadata, the arguments and prior calls' names and arguments, **never** email/web/file content. Strict JSON verdict. It is consulted **only** for a score-decided ESCALATE on a non-high-impact tool, in a session below 70 before and after the call (ASGP-90), with no injection/behaviour finding and no unfinished scan (ASGP-97); any other escalation goes to the person without asking the judge. In the gray zone: `block` → BLOCK `JUDGE_BLOCK`; `allow` → ALLOW `JUDGE_ALLOW`; `escalate` keeps ESCALATE (`JUDGE_ESCALATE`); errors and invalid output → ESCALATE `JUDGE_UNAVAILABLE`.
10. **Record** (`DatabaseStore.record_decision`, one transaction): the action, decision, findings, risk change, redacted parameters, a hash-chained audit event and chain head, and for ESCALATE a pending approval bound to the action digest (expires after 300 s by default). After `ASGP_MAX_BLOCKS_PER_SESSION` (default 5) blocks the session is revoked (`SESSION_TERMINATED_REPEATED_BLOCKS`). Per-layer timings (`t_crypto`, `t_policy`, `t_tier1`, `t_tier2`, `t_audit_db`) and `path` (`fast`/`slow`) are stored (ASGP-7, migration 0017). Each audit event also keeps the call's own score `action_risk` (tool sensitivity plus signals, the number a `RISK_THRESHOLD_*` decision is about), hashed when present so older chains still verify (ASGP-96, migration 0018).

The response (`ActionVerification`) carries `outcome`, `reason_codes`, `decided_by` (`rules`, `score`, `high_impact`, `session`, `judge`, `user_policy`), risk before/after, `approval_id`, findings and timings.

**Content ingress** (`POST /content/ingress`): fetched or tool-returned text is scanned as data; clean → returned unchanged; anything found, a classifier failure or a truncated scan → quarantined (`safe_content = null`). It grants no permission; the next tool call is verified in full.

---

## 5. Concepts and endpoints

### Roles and keys
`ASGP_API_KEYS = role:name:key,…` with roles **admin**, **user**, **agent** (names must be unique, keys ≥ 32 characters in production). Keys go in `X-ASGP-Key` or `Authorization: Bearer`. The dashboard exchanges a user/admin key for an HttpOnly, Secure, SameSite=Strict cookie (8-hour browser session, ASGP-61). Missing/unknown key → 401; wrong role → 403; not the owner → 404.

### Lifecycle of a task
1. The agent (or user) **drafts** an intent: `POST /intents/drafts` with the task, candidate tools, paths, destinations and the `owner` (the human who must confirm). The rules drafter (optionally helped by the local LLM, assistive only) proposes allowed / forbidden / approval-required tools with reasons. Drafts expire after 900 s.
2. The **owner confirms** it (dashboard Intent Drafts page or `POST /intents/drafts/{id}/confirm`, human keys only, optionally edited) → a **session** with that scope, owner, bound agent key and anchor version 1, plus an **intent token**. Or rejects it. A human can also create a session directly (`POST /sessions`).
3. The agent runs; each call goes through verify (§4); fetched content goes through ingress.
4. **Escalations** wait in the dashboard's Approvals page; the agent polls (`GET /approvals/{id}`) or the LangGraph/OpenAI Agents run pauses (interrupt mode); after approval the agent **consumes** the approval once (`POST /approvals/{id}/consume`, same action id) and the tool runs.
5. The owner can update the intent (`PUT /sessions/{id}/intent`, new anchor version, old tokens become stale), re-issue a token (`POST /intents/sessions/{id}/token`), revoke the session, read the audit, verify the chain, export it signed.

### REST API (`/api/v1`)
| Area | Endpoints |
|---|---|
| Health | `GET /health` |
| Auth (dashboard) | `POST/GET/DELETE /auth/session` |
| Actions | `POST /actions/verify` (agent) |
| Intents | `POST /intents/drafts` (agent/user), `GET /intents/drafts` (own, human), `GET /intents/drafts/{id}`, `POST …/confirm`, `POST …/reject` (owner only), `POST /intents/sessions/{id}/token`, `GET /intents/public-key` |
| Sessions | `POST /sessions`, `GET /sessions` (own), `GET /sessions/{id}`, `PUT /sessions/{id}/intent`, `POST /sessions/{id}/revoke` |
| Approvals | `GET /approvals` (own + backup), `GET /approvals/{id}`, `GET /approvals/{id}/action`, `POST /approvals/{id}/resolve`, `POST /approvals/{id}/consume` (agent), `GET/PUT/DELETE /approvals/backup`, `GET /approvals/backup/history` |
| Registry | `POST /tools/register` (admin), `GET /tools`; `POST /agents` (admin), `GET /agents/{id}`, `POST /agents/{id}/revoke` (admin) |
| Policies | `POST /policies` (deny rules; owner pre-approvals; global = admin without `?scope=own`), `GET /policies`, `PUT /policies/{id}/disable`, `DELETE /policies/{id}` |
| Content | `POST /content/scan`, `POST /content/ingress`, `GET /findings/{session}` |
| Audit | `GET /audit/{session}`, `POST /audit/{session}/verify`, `GET /audit/{session}/export` |
| Risk / metrics | `GET /risk/{session}`, `GET /metrics` (Prometheus, admin), `GET /metrics/pipeline` |

### Data model (18 tables, `backend/app/db/models.py`)
sessions, intent_anchors, intent_drafts, tools, agents, request_nonces, policies, actions, decisions, approvals, approval_backups, security_findings, risk_changes, audit_events, audit_heads, audit_prunes, browser_sessions, metric_counters.

### Audit
Each event's hash = SHA-256 over the event and the previous hash; the chain head is stored too. `POST /audit/{id}/verify` recomputes everything. Tamper-*evident*, not tamper-proof (the head is in the same database); signed checkpoints written outside the database by `python -m app.ops checkpoint/monitor` catch a rewrite that recomputes every hash. Signed export (`asgp-audit-export/v1`) checks offline. Retention (`ASGP_AUDIT_RETENTION_DAYS`) prunes ended sessions only after every chain and checkpoint verifies, leaving a signed retention record (ASGP-86).

---

## 6. SDK and MCP gateway

### SDK (`asgp-sdk`, `sdk/README.md`)
- `ToolGuard(verifier, session_id, intent_token, …)`: verify (fail closed: an unreachable or failing server is a BLOCK, `ASGP_UNAVAILABLE`), cache by call ID (frameworks re-run the interceptor on resume), count blocks → `RunTerminated` after `max_blocks` (5), count outages separately (`max_unavailable` 10), wait for and consume approvals, scan results through ingress, `check_intent`/`require_intent` before the run. Sync and async (`acheck`, `aresolve_approval`, …).
- `ASGPClient` / `AsyncASGPClient`: one HTTP client with retries (connection errors, 5xx, 429 with `Retry-After`), request IDs, intent token providers (`IntentTokenFile`), draft and public-key calls, `check_backend()`.
- Adapters: **LangChain/LangGraph** `ASGPMiddleware` (`wrap_tool_call`, block → `ToolMessage(status="error")`, escalate → `interrupt()` with a checkpointer, or wait), `asgp_wrap_tool_call` for `ToolNode`; **raw loop** `GuardedToolbox` (OpenAI, Anthropic, Ollama formats); **Claude Agent SDK** `can_use_tool` callback + `PreToolUse`/`PostToolUse` hooks; **OpenAI Agents SDK** tool input/output guardrails, `approval_mode="interrupt"` with `resolve_asgp_approvals`. `protect_tool` decorates a single function.
- `check_coverage` (ASGP-47) warns about tools that bypass the guard; it reduces, not removes, the bypass risk.

### MCP gateway (`asgp-gateway`, `gateway/README.md`)
- Fronts one or more upstream MCP servers (stdio or Streamable HTTP), lists their tools (only ASGP-registered ones by default), routes every `tools/call` and `resources/read` through verify, forwards only on ALLOW or approved ESCALATE, returns `isError` with the reason otherwise.
- Scans results (text, structured content, resources, prompts) through ingress; non-text output is withheld. Scans and pins tool metadata in a lock file (changed definitions fail closed until `asgp-gateway register` accepts them).
- Approval waits with MCP progress notifications; cancellation never consumes an approval.
- Transports: stdio (Claude Desktop/Code, Cursor) or `--transport streamable-http` with a bearer token or OAuth (JWT, RFC 9728); `per_client_sessions` keeps one guard per (client, session, token).
- Refuses upstream sampling, elicitation and roots requests. `asgp-gateway register --config` registers upstream tools before drafting.
- Tested in MCP Inspector, Claude Code and Grok Build (formerly Cursor) (ASGP-34).

---

## 7. The AI layers (ASGP-6, ASGP-7)

Full story with every decision: `ai/DECISIONS.md`; numbers and model card: `ai/README.md`; rendered report: `evaluation/report/ASGP_AI_REPORT.pdf` (`python -m demo.report_pdf`).

### Injection classifier (chosen model: **Wolf Defender base**, since 2026-12-27)
- `patronus-studio/wolf-defender-prompt-injection` (Apache-2.0) exactly as released, chosen by the owner from the models we compared: 63.9% of the attacks in eleven unseen tests at 1% false alarms, against 5.7% for our own v4. Served as fp32 ONNX on the CPU with 512-token windows, highest window wins; thresholds from the v6 validation split (`ai/results/wolf/`). About 0.85 s per full window; the time limit is 4 s. In the app: `evaluation/wolf/`. Reasons: `ai/DECISIONS.md`, section 15.
- The release zip is prepared but **not uploaded** (`ai/config/model_release.json`).

**The former model, v4** (its numbers stay for comparison):
- `microsoft/deberta-v3-small` fine-tuned on Colab (3 seeds, chosen seed 20261211), served as **fp32 ONNX on the CPU** (int8 was rejected: accuracy collapsed). 512-token windows with 64-token overlap, highest window wins, temperature-calibrated; `t_review` (≥ adds 45 → ESCALATE on a low tool) and `t_block` (≥ adds 80 → BLOCK). A classifier failure, timeout or truncated scan adds 45 and the judge can never relax it.
- Before scoring, `normalize()` makes hidden text readable (invisible characters, URL codes, Base64, Unicode tag letters). Text hidden in tag letters is also blocked by a fixed rule (`HIDDEN_TAG_LETTERS`, 80), with or without a classifier; only the flag emoji of England, Scotland and Wales are allowed.
- Training data: PromptShield, BIPIA-GPT (CC-BY-SA-4.0), deepset prompt-injections, Gandalf ignore-instructions, script-made tool arguments and short replies, the team's hard-benign half (labelled by two people). Locked test sets were **scored once** (2026-12-17, `ai/results/final/LOCKED_RUN.json`; the script refuses a second run).
- **Locked-set result (all 10 sets pooled, 32,320 texts): accuracy 75.8%, 68.4% of attacks caught at 18.8% FPR (review threshold); 77.5% (62.3% at 11.2% FPR) at block.** Per set at review: PromptShield test 93.7% at 20.2% FPR, deepset 85.0% at 0%, Gandalf 100%, InjecAgent 55.7%, LLMail-Inject 39.9%; false alarms: NotInject 19.5%, hard-benign half 3.2% (classifier alone 1.1%), short replies 1.6%, arguments 1.4%. Validation numbers (99.9%) are an upper bound, not the claim.
- Known weaknesses: one-word arguments (channel names, keywords) score high under v4 and doubled the agent benchmarks' false positives; indirect attacks in agent and email text; benign text full of attack words. On text under 16 words the classifier only adds findings and never demotes a regex hit.
- The weights are **not published**: `ai/config/model_release.json` says `"published": false` until the team decides on the licence (BIPIA-GPT's share-alike). `scripts/fetch_model.py` installs a copy only if every hash matches. `ASGP_INJECTION_CLASSIFIER` = `none` (default), `mock` or `onnx`.

### Alignment
`ASGP_ALIGNMENT_PROVIDER` = `lexical` (default), `hashing` or `sentence-transformers` (MiniLM-L6-v2), with an optional calibration file (`ASGP_ALIGNMENT_CALIBRATION`; a bad file stops start-up). Locked test pairs (1,097, scored once on 2026-12-18): misaligned calls flagged 93.0% but with a *high* finding only 45.5%; aligned calls with a high finding 4.0%; cosine AUROC 0.923. A second, larger test (2026-12-26, 9,469 pairs from other sources, ten models scored once) is harder: at 5% false alarms today's MiniLM catches 34.4% of the bad calls and the best model, Qwen3-Reranker-0.6B, 65.2%; as the gateway runs today, any finding flags 45.0% of the fitting calls. No model has been changed yet (`ai/DECISIONS.md`, section 16).

### LLM judge
`ASGP_JUDGE` = `none`, `ollama` or `auto` (re-checks Ollama at most every 60 s). On the 433 gray-zone calls two reviewers agreed on (424 block, 9 allow; kappa 0.57): qwen2.5:3b 99.8% accuracy, never allowed a call people would block; llama3.2:3b 45.0%. Blocking everything already scores 97.9%, so the judge's edge rests on 9 calls. Open decision: may the judge relax the lab's A01/A02 calls, which the lab expects a person to see?

---

## 8. Evaluation: what is measured, and how to say it

Always give the false-positive rate next to accuracy, and the dataset's limits.

| Evaluation | Result | Caveat |
|---|---|---|
| Lab (`python -m demo.evaluate`, 19 seeds × 5 variants = 95 cases, lexical alignment, no judge) | **94.7% exact accuracy, 16.7% legitimate false-positive rate**, 100% malicious detection, median 3.4 ms | Team-written; 7 seeds written after the hardening they test; not independent. The 5 failures are L03 (text that discusses attacks) |
| Ablation (`policy_only` mode) | in `evaluation/latest/REPORT.md` | shows what the signal layers add |
| Tiers (`python -m demo.tiers`: policy_only, default, tier1, full) | P50: policy_only 6.0 ms, tier1 31.1 ms, judge path 720 ms on a laptop GPU | `evaluation/tiers/REPORT.md`; v4 rerun doubled the AgentDojo-pair FPR (11.1% → 20.1%) |
| InjecAgent (200 cases, qwen2.5:3b, tier1, v4) | ASR 6.5% → **0.5%** with ASGP; the user's own first call flagged **32.0%** | Not comparable to the paper (own ReAct prompt); intent confirmed automatically |
| AgentDojo v1.2.2 banking (144 attacked episodes, qwen2.5:3b, v4) | ASR 0.7% → **0.0%**; utility under attack 34.0% → 31.2% (reject) / 32.6% (approve) | A 3B model's low utility; intent confirmed automatically |
| Classifier locked sets | see §7 | scored once |
| Overhead (`demo.bench_overhead`) | SDK +8.4 ms median per decision; gateway +15.3 ms per call with scanning | one machine (`evaluation/latest/OVERHEAD.md`) |
| Load (`demo.load_test`, Locust, PostgreSQL) | ~40 req/s with 1 worker, ~92–98 req/s with 4 workers, 0% errors, every chain valid | `evaluation/latest/LOAD.md` |
| Tests | 922 Python tests passed, 7 skipped (backend, SDK, gateway) + 34 frontend unit tests + Playwright end-to-end | CI also runs PostgreSQL, Redis, packaging, Compose and production-stack jobs |

Older material sometimes quotes "91.7% on 60 cases": that was the pre-branch evaluation (12 seeds, 25% FPR) and must never be presented as current (DESIGN.md §3, §15).

---

## 9. Running it

```bash
# development
python -m venv .venv && . .venv/bin/activate && pip install -r requirements-dev.txt
python -m pytest -q          # backend, SDK, gateway tests
ruff check .                 # lint (ruff format --check sdk gateway; mypy for sdk and gateway in CI)
cd frontend && pnpm install && pnpm test && pnpm lint && pnpm build

# the stack and the live demo (README "Quick start")
docker compose up --build --detach --wait          # PostgreSQL, backend :8000, dashboard :4173
docker compose --profile demo run --rm demo-agent  # scripted v4 demo: ALLOW, ESCALATE→approved, quarantine, 3 BLOCKs, RUN_TERMINATED, audit verified
docker compose --profile judge up --build --detach # adds the local Ollama judge
docker compose --profile demo run --rm demo-agent python -m demo.run_v4_demo --confirm dashboard --approve dashboard  # a human clicks

# evaluations (they rewrite committed files: commit only real runs)
python -m demo.evaluate
python -m demo.tiers --mock          # CI; the real run needs the models
python -m demo.report_pdf            # AI report from committed results only
```

Production (`docs/DEPLOYMENT.md`): `ASGP_ENVIRONMENT=production` refuses to start on placeholder or short keys, a missing intent signing key, SQLite, default database passwords, wildcard or plain-http origins, `ASGP_AUTH_MODE=disabled`, `ASGP_REQUIRE_INTENT_TOKEN=false`, `mock` classifier, an in-memory rate limiter with several workers, and an unsafe webhook. `compose.prod.yaml` runs nginx (TLS) + backend workers + PostgreSQL + Redis, non-root, read-only, no published database port. Encrypted backups (age), scheduled audit checks and signed checkpoints are in `scripts/` and `python -m app.ops`.

Main settings (`backend/app/core/config.py`): `ASGP_API_KEYS`, `ASGP_AUTH_MODE`, `ASGP_ENVIRONMENT`, `ASGP_DATABASE_URL`, `ASGP_INTENT_SIGNING_KEY` (+ `_PREVIOUS_SIGNING_KEYS`), `ASGP_REQUIRE_INTENT_TOKEN`, `ASGP_INTENT_TOKEN_TTL_SECONDS` (3600), `ASGP_MAX_BLOCKS_PER_SESSION` (5), `ASGP_PREAPPROVAL_TTL_SECONDS` (86400), `ASGP_ALIGNMENT_PROVIDER`, `ASGP_ALIGNMENT_CALIBRATION`, `ASGP_INJECTION_CLASSIFIER`, `ASGP_INJECTION_MODEL_DIR`, `ASGP_JUDGE`, `ASGP_OLLAMA_URL`, `ASGP_JUDGE_MODEL`, `ASGP_RATE_LIMIT_*`, `ASGP_WORKERS`, `ASGP_LOG_FORMAT`, `ASGP_APPROVAL_WEBHOOK_*`.

---

## 10. The Analysis & Design document

- **v4** (PDF and diagram tooling) is in `docs/design/`, with `CHANGELOG_v3_to_v4.md` and `GAP_REPORT.md`.
- **v5** (December 2026) was built by Claude for Hazem outside the repository (Word + PDF, 145 pages, plus a folder of every diagram). The copies are on Hazem's PC in `D:\Grad\ASGP_Design_v5\`. Sections 1–4 (requirements, use cases UC-01…UC-12, interaction scenarios) are v4's text unchanged; sections 5 onward were regenerated from one model of the code (192 operations, each checked against the code's syntax tree):
  - architecture Level 0/1/2 (Level 0 ports I.0–I.7; inside the server each component 1.n provides one interface **I1.n**, and Levels 1 and 2 connect components only through ball-and-socket assembly connectors named after those interfaces);
  - the interface description (5.5.1 Level 0, 5.5.2 per component, 5.5.3 parts of 1.1, 1.5, 1.7);
  - UML class diagrams at system and code level, 12 sequence diagrams, activity, state and deployment diagrams;
  - DFD Level 0/1/2 in Gane–Sarson (Level 2 for 2.0, 7.0, 8.0, balanced against Level 1); and the ERD.
- Components: 1.1 Agent Integration (ToolGuard: 1.1.1 core, 1.1.2 client, 1.1.3 adapters, 1.1.4 MCP gateway, 1.1.5 signer), 1.2 Web Dashboard, 1.3 Authentication & Roles, 1.4 REST API, 1.5 Intent & Session Manager, 1.6 Approval Manager, 1.7 Verification Pipeline, 1.8 Content Scanner, 1.9 Registry & Policies, 1.10 Audit & Monitoring, 1.11 Data Store.
- Rules the v5 diagrams follow, after a friend's review (December 2026):
  - every sequence diagram walks its use case's interaction scenario step by step (a line under each maps step → message number);
  - every synchronous call has its reply, with activation bars and time constraints in braces (draft ≤ 900 s, approval ≤ 300 s);
  - Level 2 DFDs decompose and balance Level 1 (they are not derived from the sequences), and every store access in a sequence has its DFD flow;
  - the approval webhook (ASGP-87) is in the code but in no requirement, so the design diagrams leave it out and section 12.3 says so.
- Appendix A lists the scripted checks. Diagrams must look like an engineer drew them: straight lines, no decorative separators or em dashes, standard UML/Gane–Sarson notation.

---

## 11. History: what has been built

The plan file has one entry per item; this is the shape of it.

1. **MVP** (before October 2026): additive risk score, signed agent requests, `@protect_tool`, approvals bound to the action digest, hash-chained audit, 60-case evaluation (91.7%, 25% FPR). No API authentication; empty allow-lists skipped the check (fail-open); high/critical tools always blocked.
2. **Phase 1, security fixes:** API keys with roles; fail-closed boundaries; risk rework (per-action score, monotonic session risk, high-impact and session floors, run termination); category-based behaviour; traceability (migration 0006).
3. **Phase 2, hybrid pipeline:** intent drafts confirmed by a human; signed intent tokens; embedding alignment; Ollama judge for the gray zone; assistive LLM drafter (0007).
4. **Phase 3, SDK adapters:** ToolGuard core, LangChain/LangGraph, raw loop, Claude Agent SDK, later OpenAI Agents SDK.
5. **Phase 4, MCP gateway:** stdio proxy, result scanning, then Streamable HTTP, OAuth, per-client sessions, metadata pinning, resources and prompts, progress and cancellation.
6. **Design v4 alignment:** session and policy ownership, owner-only 404s, per-user deny rules, pre-approvals, approval expiry (0008–0009).
7. **Hardening:** session bound to its agent key (0010), signer bound to its agent key (0013), backup approver (0014), dashboard cookie sign-in (0012), production mode and stack, HTTP limits, rate limits (memory and Redis), observability (JSON logs, request IDs, Prometheus), audit monitor with signed checkpoints, encrypted backups, audit export and retention (0016), multi-worker stack, load test with new indexes (0011).
8. **Product:** dashboard pages (approvals, intent drafts, policies and pre-approvals, research), Playwright end-to-end tests, README for first-time visitors, demo GIF, live v4 demo, public-repo files (SECURITY.md, templates, CodeQL), packaging and the **v0.1.0 release** (2026-12-12).
9. **AI work (ASGP-6, ASGP-7):** data pipeline, two-person labelling, baselines, classifier v1 → v2 (short text) → v3 (rejected) → **v4** (shipped), backend integration, one-time locked-set evaluation, alignment calibration and its locked pairs, judge evaluation against human labels, tiers, InjecAgent and AgentDojo harnesses and their v4 reruns, per-layer timings (0017), the AI report PDF and the decision log.
10. **December 2026 review (ASGP-90 … 93):** the judge now uses the same "suspicious session" condition as the pre-approval; slow scan and audit handlers run in the thread pool; the Research view shows the false-positive rate and the real seed count; this handbook.
11. **Dashboard redesign and live testing (ASGP-94 … 102):** the new dashboard; the judge asked only in the gray zone; client timeouts longer than the backend's; each call's own risk score in the audit (0018); quarantines stored as findings (0019); clear stop reasons in the Claude hook; clean gateway shutdown.

---

## 12. Open decisions and known gaps

From `ai/DECISIONS.md` §14–15, `docs/LIMITATIONS.md` and the plan:
- **Licence of the classifier weights** and of the labelled hard-benign text (BIPIA-GPT is CC-BY-SA); until then, unpublished.
- **Grouping of the final evaluation's mistakes** by two people (at least 50 rows), then `evaluate_classifier.py --summarize-errors`.
- **The judge on A01/A02** (may it relax calls the lab expects a person to review?).
- **Production with the classifier off:** should production refuse `ASGP_INJECTION_CLASSIFIER=none`?
- **A GPU for the Compose judge** (today only a separate container uses one).
- **Hand-written alignment pairs** (50–100), then a new calibration; it needs new locked pairs, because the current ones are spent.
- Future work: a classifier v5 with fresh test data (one-word arguments, indirect attacks, attack-word-heavy benign text); alignment for attacker tools without arguments; a smaller CPU model; exporting audit heads outside the database; multi-agent chain of trust.
- Known limits to state honestly: SDK bypass (an unwrapped tool is never seen); the audit head lives in the same database; per-process counters can lose unflushed increments; the evaluation datasets are small or synthetic.
- Open Linear items at the time of writing: the conference submission documents, the remaining software-engineering diagrams, the alignment and judge benchmark issue (ASGP-7), and the hybrid injection layer issue (ASGP-6).

---

## 13. Vocabulary

| Term | Meaning |
|---|---|
| Intent / scope / anchor | The confirmed task and its allowed tools, paths, destinations; each confirmed change is a new anchor version with a hash |
| Intent token | Ed25519-signed token over the session and its current anchor version; key id `kid` supports rotation |
| Draft | An unconfirmed scope proposal; only its owner can confirm or reject it |
| Owner | The human key that created the session or confirmed its draft; the only one who sees it |
| Backup approver | One other user key that may resolve the owner's pending approvals (ASGP-85) |
| Pre-approval | An owner's policy that lets one pre-approvable tool to a matching destination run without asking, until it expires |
| High impact | High/critical sensitivity, or external/delete/payment/admin category |
| Gray zone | A score-decided ESCALATE that the judge may look at |
| `decided_by` | The layer that decided: rules, score, high_impact, session, judge, user_policy |
| `action_risk` vs session risk | The call's own score (sensitivity + signals; review from 40, block from 70) vs the session's running total (`risk_before`/`risk_after`) |
| Ingress | Scanning untrusted content before the model sees it; quarantine on any doubt. Each quarantine is kept as owner-only session findings with its source, never the content (ASGP-98, migration 0019) |
| Fail closed | Any error leads to BLOCK or ESCALATE, never ALLOW |
| tier1 / full | Evaluation modes: calibrated encoder + classifier; plus the judge |
| L03 | The lab's known false-positive family: benign text that discusses attacks |
