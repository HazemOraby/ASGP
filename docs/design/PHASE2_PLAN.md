# ASGP Phase 2 plan — code changes for design v4

Repository `AbdulrahmanWOW/ASGP1`. Base: `new-test-branch-with-newer-sdks-and-proxy` at `ec8cc55`. New branch: `design-v4-alignment`.
**Status (15 Nov 2026): done.** The work below was carried out on `design-v4-alignment`, commits `df8a0c7` … `32424fb`, with the proposals of section 1
adopted (D1 – D5). Results: 195 tests pass (118 before), ruff clean. See `CHANGELOG_v3_to_v4.md` section 0, `GAP_REPORT.md` (0 open gaps) and §12 of the document.
The text below is the plan as it was sent for approval and is kept for the record.

Baseline measured at `ec8cc55` in this session: `python -m pytest -q` → **118 passed**; `ruff check` → clean.

Names below are the «planned» names in the v4 class diagrams (Figures 11 – 20). The line-level list is in `GAP_REPORT.md`, Part A.

---

## 1. Decisions I need before I start

| # | Decision | My proposal | If you choose otherwise |
|---|---|---|---|
| D1 | **Legacy rows**: sessions and policies that have no owner after migration 0008 | **Fail closed**, as you prefer (details in §2) | Backfill `sessions.owner` from the first anchor's `confirmed_by` (it holds the creating / confirming user's name since migration 0007) |
| D2 | **Authentication disabled** (`ASGP_AUTH_MODE=disabled`; used by 22 of the 27 test files and by `demo/evaluate.py`): every caller is the admin principal `auth-disabled` | Keep disabled mode working as a development-only mode: `require_agent` accepts that one built-in principal. Owner-only needs no exception (every session is then owned by `auth-disabled`). Production already refuses to start with authentication disabled. All new rules get their own tests **with real keys** | Convert the 22 files and the evaluation to real keys. Large rewrite of tests that do not encode the changed behaviour |
| D3 | **Agent keys and reads by id**: the agent must poll `GET /approvals/{id}` to wait (FR-9.2); the SDK and gateway never call `GET /sessions/{id}` | `GET /approvals/{id}`: agent keys keep access; user and admin keys only as owner (else 404). `GET /sessions/{id}`: owner only; agent keys get 404 | Keep agent access to `GET /sessions/{id}` |
| D4 | **Reach of pre-approvals**: the design allows them only for an ESCALATE decided by `high_impact`. In the code that happens only for a *low-sensitivity* tool in a high-impact category; a tool registered as medium or high sensitivity escalates by score (`RISK_THRESHOLD_ESCALATE`) first | Implement exactly the design. Then `send_email` registered as *high* can never be pre-approved; registered as *low* + category external it can | Also allow score-decided escalations whose only cause is the tool's base risk. That is a wider relaxation and needs a design decision |
| D5 | **Who may create which policy** | Admin key → global deny policies only (as today). User key → own deny rules and own pre-approvals. An admin acting for themselves is also a user, so an admin may create own rules by sending `"scope": "own"`; default for admin stays global | Admin can never create own rules |
| D6 | **FR-1.4 status** in the requirements (see change log A7) | After Phase 2 it becomes Implemented either way | — |

---

## 2. Legacy-row rule (D1), fail closed

**Rule**

1. Migration 0008 adds `sessions.owner` as nullable and leaves existing rows NULL. No backfill.
2. A session with `owner IS NULL` is treated as owned by nobody: every owner-checked endpoint returns 404 for every key (list, view, intent update, token re-issue, revoke, approvals list / resolve, audit list / verify, risk, findings).
3. The same migration **revokes every active unowned session** (`status = 'revoked'`, `status_reason = 'LEGACY_UNOWNED_SESSION'`). Without this an agent holding an old token could keep calling tools in a session that no human can see, approve or revoke.
4. `policies.owner IS NULL` means a global policy. Existing policies were all created by administrators through the admin-only endpoint, so they stay global and keep applying. This is not a relaxation: global policies only deny.
5. `tools.preapprovable` defaults to false for every existing tool.

**What this breaks**

- **Existing databases** (the Compose volume `asgp_postgres_data`, any demo database): every session created before the upgrade disappears from the dashboard and stops working (`SESSION_NOT_ACTIVE`). Their audit rows stay in the database but no API key can read them. Pending approvals on those sessions can no longer be resolved.
- **Demo**: `demo/run_agent.py` creates a new session on each run with the user key, so it keeps working. The dashboard must be opened with **the same user key** that created the session (Compose default: `reviewer`). Opened with the admin key, the dashboard shows no sessions; that is the intended behaviour, and the key form's hint text should say so.
- **Tests**: tests build a fresh database, so no legacy rows exist there. One new migration test covers rules 1 – 5. The tests that change are caused by owner-only and agent-only, not by the legacy rule (see §4).
- **Evaluation**: runs on a fresh in-memory database; not affected by the legacy rule.
- **Downgrade**: `downgrade()` drops the four columns; sessions revoked by rule 3 stay revoked (not reversible). I will say so in the migration docstring.

---

## 3. Ordered commits

Each item is one commit with its tests; pytest and ruff run before each commit.

| # | Commit | Content | Tests added |
|---|---|---|---|
| 1 | `docs: add design v4 (PDF, diagram sources, change log)` | `docs/design/`: v4 PDF, `diagrams/` sources, `CHANGELOG_v3_to_v4.md`, `GAP_REPORT.md`, this plan | — |
| 2 | `db: migration 0008 and models for owner, policy expiry, preapprovable` | Migration 0008 (four columns + legacy rule); `SessionRecord.owner`, `PolicyRecord.owner`, `PolicyRecord.expires_at`, `ToolRecord.preapprovable`; Pydantic `Session.owner`, `Policy.owner`, `ToolDefinition.preapprovable`; `DatabaseStore` reads and writes them. No behaviour change yet | Migration up / down on SQLite; legacy rows revoked; defaults |
| 3 | `sessions: record the owner on creation and on draft confirmation` | `DatabaseStore.create_session(…, owner)`; `api/sessions.create_session` and `IntentService.confirm` pass the caller's name (FR-3.2) | Owner recorded on both paths |
| 4 | `auth: owner-only access to sessions, approvals, audit, risk and findings` | `owned_session`, `owned_approval` (+ `OwnedSession`, `OwnedApproval`) in `api/dependencies.py`; owner filters in `list_sessions`, `list_pending_approvals`; applied to sessions list / view / intent update / revoke, token re-issue, approvals list / resolve, audit list / verify, risk, findings. Non-owner, admin included → 404. Pipeline metrics stay aggregate (FR-2.7, FR-3.3, FR-10.4, FR-12.2, FR-13.5, NFR-03) | Two users + admin against each endpoint; unowned session → 404 |
| 5 | `auth: refuse human keys on agent-only endpoints` | `require_agent`, `AgentOnly` in `core/auth.py`; `verify_action` and `consume_approval` use it (FR-1.4, NFR-04). Development exception from D2 | User key and admin key → 403 on verify and consume; agent key works |
| 6 | `tools: preapprovable flag` | `ToolDefinition.preapprovable` validator: true → 422 for category payment, delete or admin, or sensitivity critical; admin-only as the endpoint already is (FR-4.3) | 422 cases; flag stored and listed |
| 7 | `policies: per-user deny rules` | `create_policy` open to user keys; owner taken from the caller's key, never from the body; `DatabaseStore.create_policy(…, owner)`, `policies_for_session(session)`; `GovernanceService.verify` evaluates global + the session owner's rules; `list_policies` returns global + own (FR-6.3) | Own rule blocks only in own sessions; cannot weaken a global deny; another user's rule is invisible |
| 8 | `pipeline: user pre-approvals` | `PolicyEffect.PREAPPROVE`, `PolicyCreate.destination_pattern`, `expires_at` with validators; 422 when the tool is not preapprovable; `PermissionPolicy.preapproved()`; `GovernanceService._apply_preapproval()` after the floors and before the judge; `DecisionLayer.USER_POLICY`, reason `USER_PREAPPROVED`; audited like every decision (FR-6.4, FR-7.1, FR-7.10) | Each condition on its own: not preapprovable, destination mismatch, expired, session risk ≥ 70, injection finding, behaviour finding, score-decided escalation, hard block never overridden; positive case records `decided_by = user_policy` |
| 9 | `approvals: expire approved approvals and check expiry on consume` | `_refresh_approval` expires approved, unconsumed approvals; `consume_approval` refuses after `expires_at` (FR-9.3; matches v4 Figure 31) | Approve, let it expire, consume → 409; status `expired` |
| 10 | `docs: update DESIGN, LIMITATIONS and plan status` | "automation only tightens" wording (users relax only through pre-approvals within administrator limits); LIMITATIONS; `docs/plan/IMPLEMENTATION_PLAN.md` | — |
| 11 | `eval: seeds for owner-only access and pre-approvals` (only if useful) | New seeds, `python -m demo.evaluate`, real output reported. The report will say these seeds were written by the implementer after the change, so they are not an independent test | — |

**Changes to the order you gave**

- Your order is kept. Item 2 is split so that the schema commit changes no behaviour and the owner is recorded in its own commit (your items 2 and 3).
- The dashboard needs one small change in commit 4: `frontend/src/types.ts` gains `owner`, and the key hint explains that an admin key shows only the admin's own sessions. No new pages.

---

## 4. Existing tests I expect to change

A test changes only where it encodes behaviour this design deliberately changes. The final list, with the reason for each, goes in the final report.

- `backend/tests/test_auth.py` (5 tests, real keys): any assertion that an admin key can verify an action, consume an approval or act on another user's session.
- `backend/tests/test_phase14_hybrid_pipeline.py` (17 tests, real keys via `tests_support/harness.py`): the harness creates sessions and resolves approvals with the same user key and verifies with the agent key, so most should pass unchanged; any step that uses the admin key on a session it does not own changes to the owner's key.
- `sdk/tests/test_guard_and_adapters.py`, `gateway/tests/test_gateway.py`, `gateway/tests/test_end_to_end_stdio.py` (16 tests, real keys): same pattern.
- The 22 files that run with authentication disabled: expected to pass unchanged under D2.
- Any test that consumes an approval after its expiry on purpose (none found by reading; to be confirmed by running).

---

## 5. Rules I will follow

- Names follow the class diagram. If the code has to differ, I update the diagram and note why.
- Working, tested behaviour is not deleted to match a drawing; a disagreement is reported and the wrong side is fixed.
- No security invariant of v4 §3.1 is weakened; everything fails closed; no external AI API in the backend.
- `git remote -v` is checked before any git operation. Only `design-v4-alignment` is pushed. No PR, merge or force-push; `main`, PR #1, the base branch and `judge-release-injection-signal` are not touched.
- No secrets are committed; the development defaults in `compose.yaml` stay as they are.

## 6. Not in this run (follow-ups)

- Dashboard pages for intent drafts and policies.
- False-positive fixes for L03 and L06.
- Anything in `judge-release-injection-signal`.
- An SDK call for requesting a draft (today the agent's own code posts `/intents/drafts`).
- More injection patterns (an instruction that matches none of the five passes as clean).

## 7. Phase 3 after the push

- v4 statuses: only items implemented **and** covered by tests become "Implemented".
- NFR-11 gets the real test count. NFR-08 and NFR-09 change only if the evaluation is re-run, with the commit named.
- The cover names the final commit; the PDF is rebuilt, committed to `docs/design/` and sent to you.
