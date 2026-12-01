# ASGP gap report — v4 class diagram vs. code

Code: `AbdulrahmanWOW/ASGP1`, branch `design-v4-alignment`, commit `32424fb` (the branch starts at `ec8cc55`). Diagram: Figures 8 – 20 of `ASGP_Analysis_and_Design_v4.pdf`.

How to read it: the class boxes in v4 are generated from a syntax-tree inventory of the code, so every drawn member exists in the code by construction. Part A is the list of gaps found at `ec8cc55`; every one is closed, and the row gives the commit and where the member is now (the generator fails if a listed member is not in the code). Part B lists every class in the diagrams with its file and line. `gap_report_members.csv` has one row per member.

## Summary

- Classes in the code (backend, SDK, MCP gateway): **139**, with **813** attributes and methods; all exist as drawn.
- Classes not drawn in a figure: **0**.
- Gaps found at `ec8cc55`: 16 missing, 15 differs, 1 documentation only. **Open gaps at `32424fb`: 0.**
- No drawn member is absent from the code, and no figure carries a «planned» member any more.

## Part A — the gaps of the first report, all closed at `32424fb`

| # | Diagram element | file:line now | Status | Serves | Commit | As built |
|---|---|---|---|---|---|---|
| 1 | `migration 0008` | `backend/migrations/versions/0008_owner_policies_preapproval.py` | **done (was missing)** | FR-3.2, FR-4.3, FR-6.3, FR-6.4, NFR-10 | `bb4a3ce` | sessions.owner String(120) null, indexed; policies.owner; policies.expires_at; tools.preapprovable not null default false. Active sessions without an owner are revoked (LEGACY_UNOWNED_SESSION). |
| 2 | `SessionRecord.owner` | `backend/app/db/models.py:23` | **done (was missing)** | FR-3.2, FR-3.3 | `bb4a3ce` | Mapped column, nullable, indexed. |
| 3 | `Session.owner` | `backend/app/domain/sessions.py:47` | **done (was missing)** | FR-3.2 | `bb4a3ce` | owner: str \| None = None; returned by the API. |
| 4 | `DatabaseStore.create_session(…, owner)` | `backend/app/services/store.py:60` | **done (was differs)** | FR-3.2 | `581553e` | Keyword owner; api/sessions.create_session and IntentService.confirm pass the caller's principal name. |
| 5 | `DatabaseStore.list_sessions(owner)` | `backend/app/services/store.py:111` | **done (was differs)** | FR-3.3 | `aaa7694` | owner is required (the draft showed it optional), so nobody can list every session by leaving it out. |
| 6 | `DatabaseStore.list_pending_approvals(owner)` | `backend/app/services/store.py:625` | **done (was differs)** | FR-10.1, FR-10.4 | `aaa7694` | Joins sessions and filters by owner; owner is required. |
| 7 | `owned_session(), OwnedSession` | `backend/app/api/dependencies.py:28` | **done (was missing)** | FR-2.7, FR-3.3, FR-12.2, FR-13.5, NFR-03 | `aaa7694` | Returns the session only to its owner; 404 otherwise, admin included; an unowned session is never returned. Helper is_owner() added. |
| 8 | `owned_approval(), OwnedApproval` | `backend/app/api/dependencies.py:36` | **done (was missing)** | FR-10.4 | `aaa7694` | Same owner rule through the approval's session. |
| 9 | `sessions router: get_session, update_intent, revoke_session, list_sessions` | `backend/app/api/sessions.py:22` | **done (was differs)** | FR-3.3, FR-2.8, FR-3.4 | `aaa7694` | OwnedSession / owner filter. get_session no longer accepts agent keys (403). |
| 10 | `intents router: issue_token` | `backend/app/api/intents.py:68` | **done (was differs)** | FR-2.7 | `aaa7694` | OwnedSession. |
| 11 | `approvals router: list_pending_approvals, resolve_approval` | `backend/app/api/approvals.py:33` | **done (was differs)** | FR-10.1, FR-10.4 | `aaa7694` | Owner filter on the list; OwnedApproval on resolve. get_approval stays open to agent keys; a human key sees it only as owner. |
| 12 | `audit router: list_audit_events, verify_audit_chain` | `backend/app/api/audit.py:10` | **done (was differs)** | FR-12.2, FR-12.3 | `aaa7694` | OwnedSession. |
| 13 | `risk router: list_risk_changes` | `backend/app/api/risk.py:10` | **done (was differs)** | FR-13.1, FR-13.5 | `aaa7694` | OwnedSession. |
| 14 | `security router: list_findings` | `backend/app/api/security.py:46` | **done (was differs)** | FR-13.2, FR-13.5 | `aaa7694` | OwnedSession. |
| 15 | `require_agent(), AgentOnly` | `backend/app/core/auth.py:138` | **done (was missing)** | FR-1.4, NFR-04 | `4669323` | Accepts Role.AGENT only, plus the built-in principal when auth_mode = disabled. AgentCaller was removed. |
| 16 | `actions router: verify_action guard` | `backend/app/api/actions.py:15` | **done (was differs)** | FR-1.4 | `4669323` | AgentOnly: user and admin keys get 403. |
| 17 | `approvals router: consume_approval guard` | `backend/app/api/approvals.py:49` | **done (was differs)** | FR-1.4 | `4669323` | AgentOnly. |
| 18 | `ToolRecord.preapprovable` | `backend/app/db/models.py:55` | **done (was missing)** | FR-4.3 | `bb4a3ce` | Mapped column, default False. |
| 19 | `ToolDefinition.preapprovable` | `backend/app/domain/tools.py:91` | **done (was missing)** | FR-4.3 | `e4a40ff` | Field (bb4a3ce) and validate_preapprovable(): true is refused (422) for payment, delete, admin and critical tools. Helper preapproval_permitted(); the store reads a stored flag as true only where the rule permits it. |
| 20 | `PolicyRecord.owner, PolicyRecord.expires_at` | `backend/app/db/models.py:90` | **done (was missing)** | FR-6.3, FR-6.4 | `bb4a3ce` | Both mapped columns, nullable; they are the source of truth when a policy is read back. |
| 21 | `Policy.owner` | `backend/app/domain/policies.py:109` | **done (was missing)** | FR-6.3 | `bb4a3ce` | owner: str \| None = None (None = global). Never taken from the request body. |
| 22 | `PolicyEffect.PREAPPROVE` | `backend/app/domain/policies.py:30` | **done (was missing)** | FR-6.4 | `bbd5ec1` | PREAPPROVE = 'preapprove'. |
| 23 | `PolicyCreate.destination_pattern, PolicyCreate.expires_at` | `backend/app/domain/policies.py:74` | **done (was missing)** | FR-6.4 | `bbd5ec1` | Both fields; validate_shape() requires tool_name, pattern and expiry for preapprove (no rules) and forbids them for deny; the pattern needs 3 characters besides '*'; the expiry must be time-zone aware and, at creation, in the future. |
| 24 | `DatabaseStore.create_policy(…, owner)` | `backend/app/services/store.py:416` | **done (was differs)** | FR-6.3, FR-6.4 | `1a71add` | Stores owner (1a71add) and expires_at (bbd5ec1). |
| 25 | `DatabaseStore.policies_for_session(session)` | `backend/app/services/store.py:444` | **done (was missing)** | FR-6.3, FR-7.4 | `1a71add` | Global policies plus the session owner's; GovernanceService.verify uses it. list_policies(owner) was added next to it. |
| 26 | `policies router: create_policy, list_policies` | `backend/app/api/policies.py:14` | **done (was differs)** | FR-6.2 – FR-6.4 | `1a71add` | HumanUser; query parameter scope (PolicyScope: global or own); a pre-approval is always the caller's own and 422 if the tool is not pre-approvable. list_policies: global + own. |
| 27 | `PermissionPolicy.preapproved()` | `backend/app/services/policy.py:122` | **done (was missing)** | FR-7.10 | `bbd5ec1` | First enabled, unexpired pre-approval of the session owner whose pattern matches every destination of the call. Matching in _pattern_matches() ('*' only, no regular expression). |
| 28 | `GovernanceService._apply_preapproval()` | `backend/app/services/governance.py:155` | **done (was missing)** | FR-7.1, FR-7.10 | `bbd5ec1` | After the risk floors, before the judge. Also stops on a provider-failure finding (tighter than the requirement text). |
| 29 | `DecisionLayer.USER_POLICY; reason USER_PREAPPROVED` | `backend/app/services/risk.py:27` | **done (was missing)** | FR-7.10, FR-7.12 | `bbd5ec1` | Constant 'user_policy'; recorded and audited like any other decision. |
| 30 | `DatabaseStore.consume_approval() expiry check` | `backend/app/services/store.py:685` | **done (was differs)** | FR-9.3 | `a9dd31e` | Refuses an expired approval with 409. |
| 31 | `DatabaseStore._refresh_approval()` | `backend/app/services/store.py:707` | **done (was differs)** | FR-9.3, FR-10.3 | `a9dd31e` | Approved, unconsumed approvals also expire after expires_at. |
| 32 | `VerificationResult.decided_by values (SDK mirror)` | `sdk/asgp_sdk/contracts.py:36` | **no change needed** | FR-7.12, FR-8.1 | `—` | No code change (decided_by is a string); the value user_policy is new. |

file:line is the member in the code at the commit above. The *As built* column says where the code is more specific than, or differs from, the first draft of the diagram; the diagram was updated to match.

## Part B — every class, by Level 1 package

| Package | Class | file:line | Status | Figure | Serves | Members |
|---|---|---|---|---|---|---|
| 1.1 | `UpstreamServer` | `gateway/asgp_gateway/config.py:11` | exists | 10 | FR-8.9, FR-11.3 | 6 |
| 1.1 | `ToolPolicy` | `gateway/asgp_gateway/config.py:29` | exists | 10 | FR-8.9, FR-11.3 | 5 |
| 1.1 | `ASGPConnection` | `gateway/asgp_gateway/config.py:41` | exists | 10 | FR-8.9, FR-11.3 | 10 |
| 1.1 | `GatewayConfig` | `gateway/asgp_gateway/config.py:61` | exists | 10 | FR-8.9, FR-11.3 | 7 |
| 1.1 | `UpstreamClient` | `gateway/asgp_gateway/gateway.py:31` | exists | 10 | FR-8.9, FR-11.3 | 2 |
| 1.1 | `Route` | `gateway/asgp_gateway/gateway.py:42` | exists | 10 | FR-8.9, FR-11.3 | 3 |
| 1.1 | `ASGPGateway` | `gateway/asgp_gateway/gateway.py:52` | exists | 10 | FR-8.9, FR-11.3 | 11 |
| 1.1 | `ASGPMiddleware` | `sdk/asgp_sdk/adapters/langchain.py:47` | exists | 10 | FR-8.6 – FR-8.8 | 9 |
| 1.1 | `GuardedToolbox` | `sdk/asgp_sdk/adapters/raw.py:28` | exists | 10 | FR-8.6 – FR-8.8 | 8 |
| 1.1 | `Verifier` | `sdk/asgp_sdk/client.py:20` | exists | 8 | FR-8.1 – FR-8.5, FR-9.2, FR-9.3 | 1 |
| 1.1 | `ContentGuard` | `sdk/asgp_sdk/client.py:24` | exists | 8 | FR-8.1 – FR-8.5, FR-9.2, FR-9.3 | 1 |
| 1.1 | `ASGPClient` | `sdk/asgp_sdk/client.py:28` | exists | 8 | FR-8.1 – FR-8.5, FR-9.2, FR-9.3 | 13 |
| 1.1 | `DecisionOutcome` | `sdk/asgp_sdk/contracts.py:9` | exists | 9 | FR-8.1 – FR-8.5, FR-9.2, FR-9.3 | 3 |
| 1.1 | `VerificationResult` | `sdk/asgp_sdk/contracts.py:15` | exists | 9 | FR-8.1 – FR-8.5, FR-9.2, FR-9.3 | 15 |
| 1.1 | `ActionRequest` | `sdk/asgp_sdk/contracts.py:48` | exists | 9, 15 | FR-8.1 – FR-8.5, FR-9.2, FR-9.3 | 13 |
| 1.1 | `ApprovalState` | `sdk/asgp_sdk/contracts.py:66` | exists | 9 | FR-8.1 – FR-8.5, FR-9.2, FR-9.3 | 5 |
| 1.1 | `ContentDisposition` | `sdk/asgp_sdk/contracts.py:74` | exists | 9, 17 | FR-8.1 – FR-8.5, FR-9.2, FR-9.3 | 2 |
| 1.1 | `ContentIngressRequest` | `sdk/asgp_sdk/contracts.py:79` | exists | 9, 17 | FR-8.1 – FR-8.5, FR-9.2, FR-9.3 | 3 |
| 1.1 | `ContentIngressResult` | `sdk/asgp_sdk/contracts.py:87` | exists | 9, 17 | FR-8.1 – FR-8.5, FR-9.2, FR-9.3 | 4 |
| 1.1 | `SecurityFindingResult` | `sdk/asgp_sdk/contracts.py:96` | exists | 9 | FR-8.1 – FR-8.5, FR-9.2, FR-9.3 | 6 |
| 1.1 | `ApprovalResult` | `sdk/asgp_sdk/contracts.py:111` | exists | 9 | FR-8.1 – FR-8.5, FR-9.2, FR-9.3 | 3 |
| 1.1 | `ASGPError` | `sdk/asgp_sdk/exceptions.py:1` | exists | 8 | FR-8.1 – FR-8.5, FR-9.2, FR-9.3 | 0 |
| 1.1 | `VerificationUnavailable` | `sdk/asgp_sdk/exceptions.py:5` | exists | 8 | FR-8.1 – FR-8.5, FR-9.2, FR-9.3 | 0 |
| 1.1 | `ActionBlocked` | `sdk/asgp_sdk/exceptions.py:9` | exists | 8 | FR-8.1 – FR-8.5, FR-9.2, FR-9.3 | 2 |
| 1.1 | `ApprovalRequired` | `sdk/asgp_sdk/exceptions.py:15` | exists | 8 | FR-8.1 – FR-8.5, FR-9.2, FR-9.3 | 0 |
| 1.1 | `ContentQuarantined` | `sdk/asgp_sdk/exceptions.py:19` | exists | 8 | FR-8.1 – FR-8.5, FR-9.2, FR-9.3 | 2 |
| 1.1 | `RunTerminated` | `sdk/asgp_sdk/guard.py:38` | exists | 8 | FR-8.1 – FR-8.5, FR-9.2, FR-9.3 | 0 |
| 1.1 | `ApprovalClient` | `sdk/asgp_sdk/guard.py:42` | exists | 8 | FR-8.1 – FR-8.5, FR-9.2, FR-9.3 | 3 |
| 1.1 | `GuardDecision` | `sdk/asgp_sdk/guard.py:53` | exists | 8 | FR-8.1 – FR-8.5, FR-9.2, FR-9.3 | 8 |
| 1.1 | `ToolGuard` | `sdk/asgp_sdk/guard.py:70` | exists | 8, 10 | FR-8.1 – FR-8.5, FR-9.2, FR-9.3 | 16 |
| 1.1 | `Ed25519KeyPair` | `sdk/asgp_sdk/signing.py:38` | exists | 8 | FR-7.3 | 5 |
| 1.1 | `ActionSigner` | `sdk/asgp_sdk/signing.py:62` | exists | 8 | FR-7.3 | 7 |
| 1.3 | `Role` | `backend/app/core/auth.py:32` | exists | 11 | FR-1.1 – FR-1.4 | 3 |
| 1.3 | `Principal` | `backend/app/core/auth.py:39` | exists | 11 | FR-1.1 – FR-1.4 | 2 |
| 1.3 | `AuthConfig` | `backend/app/core/auth.py:52` | exists | 11 | FR-1.1 – FR-1.4 | 5 |
| 1.4 | `HealthResponse` | `backend/app/api/health.py:7` | exists | 12 | FR-13.6 | 3 |
| 1.4 | `PublicKey` | `backend/app/api/intents.py:20` | exists | 12 | FR-2.1 – FR-2.7 | 2 |
| 1.4 | `Settings` | `backend/app/core/config.py:11` | exists | 11 | FR-1.5 | 20 |
| 1.4 | `ServiceContainer` | `backend/app/services/container.py:20` | exists | 11 | wiring (all) | 5 |
| 1.4 | `PipelineOptions` | `backend/app/services/container.py:29` | exists | 11 | wiring (all) | 9 |
| 1.5 | `DraftStatus` | `backend/app/domain/intents.py:10` | exists | 13 | FR-2.1 – FR-2.7 | 4 |
| 1.5 | `IntentDraftCreate` | `backend/app/domain/intents.py:17` | exists | 13 | FR-2.1 – FR-2.7 | 4 |
| 1.5 | `ScopeItem` | `backend/app/domain/intents.py:28` | exists | 13 | FR-2.1 – FR-2.7 | 4 |
| 1.5 | `IntentDraft` | `backend/app/domain/intents.py:37` | exists | 13 | FR-2.1 – FR-2.7 | 17 |
| 1.5 | `IntentDraftConfirm` | `backend/app/domain/intents.py:59` | exists | 13 | FR-2.1 – FR-2.7 | 4 |
| 1.5 | `IntentToken` | `backend/app/domain/intents.py:70` | exists | 13 | FR-2.1 – FR-2.7 | 6 |
| 1.5 | `ConfirmedIntent` | `backend/app/domain/intents.py:81` | exists | 13 | FR-2.1 – FR-2.7 | 2 |
| 1.5 | `SessionStatus` | `backend/app/domain/sessions.py:8` | exists | 13 | FR-3.1 – FR-3.5, FR-2.8 | 2 |
| 1.5 | `SessionCreate` | `backend/app/domain/sessions.py:13` | exists | 13 | FR-3.1 – FR-3.5, FR-2.8 | 6 |
| 1.5 | `Session` | `backend/app/domain/sessions.py:30` | exists | 13 | FR-3.1 – FR-3.5, FR-2.8 | 15 |
| 1.5 | `IntentAnchorUpdate` | `backend/app/domain/sessions.py:51` | exists | 13 | FR-3.1 – FR-3.5, FR-2.8 | 1 |
| 1.5 | `ScopeProposal` | `backend/app/services/intent.py:85` | exists | 13 | FR-2.1 – FR-2.5 | 5 |
| 1.5 | `ScopeDrafter` | `backend/app/services/intent.py:104` | exists | 13 | FR-2.1 – FR-2.5 | 1 |
| 1.5 | `RuleBasedScopeDrafter` | `backend/app/services/intent.py:110` | exists | 13 | FR-2.1 – FR-2.5 | 2 |
| 1.5 | `DraftNotFound` | `backend/app/services/intent_service.py:17` | exists | 13 | FR-2.1 – FR-2.5 | 0 |
| 1.5 | `IntentService` | `backend/app/services/intent_service.py:21` | exists | 13 | FR-2.1 – FR-2.5 | 9 |
| 1.5 | `TokenCheck` | `backend/app/services/intent_tokens.py:41` | exists | 13 | FR-2.6, FR-7.2 | 2 |
| 1.5 | `IntentTokenService` | `backend/app/services/intent_tokens.py:46` | exists | 13, 15 | FR-2.6, FR-7.2 | 7 |
| 1.6 | `ApprovalStatus` | `backend/app/domain/approvals.py:8` | exists | 14 | FR-9.1 – FR-9.3, FR-10.1 – FR-10.4 | 5 |
| 1.6 | `ApprovalResolution` | `backend/app/domain/approvals.py:16` | exists | 14 | FR-9.1 – FR-9.3, FR-10.1 – FR-10.4 | 2 |
| 1.6 | `ApprovalResolve` | `backend/app/domain/approvals.py:21` | exists | 14 | FR-9.1 – FR-9.3, FR-10.1 – FR-10.4 | 1 |
| 1.6 | `ApprovalConsume` | `backend/app/domain/approvals.py:27` | exists | 14 | FR-9.1 – FR-9.3, FR-10.1 – FR-10.4 | 1 |
| 1.6 | `Approval` | `backend/app/domain/approvals.py:33` | exists | 14 | FR-9.1 – FR-9.3, FR-10.1 – FR-10.4 | 10 |
| 1.7 | `ActionRequest` | `backend/app/domain/actions.py:10` | exists | 9, 15 | FR-7.1, FR-7.13 | 13 |
| 1.7 | `ActionVerification` | `backend/app/domain/actions.py:28` | exists | 15 | FR-7.1, FR-7.13 | 14 |
| 1.7 | `DecisionType` | `backend/app/domain/decisions.py:12` | exists | 15 | FR-7.8, FR-7.12 | 3 |
| 1.7 | `RiskLevel` | `backend/app/domain/decisions.py:18` | exists | 15 | FR-7.8, FR-7.12 | 4 |
| 1.7 | `DecisionReason` | `backend/app/domain/decisions.py:25` | exists | 15 | FR-7.8, FR-7.12 | 3 |
| 1.7 | `Decision` | `backend/app/domain/decisions.py:33` | exists | 15 | FR-7.8, FR-7.12 | 11 |
| 1.7 | `AlignmentResult` | `backend/app/services/ai.py:14` | exists | 16 | FR-7.5 | 3 |
| 1.7 | `AlignmentContext` | `backend/app/services/ai.py:23` | exists | 16 | FR-7.5 | 6 |
| 1.7 | `AIProvider` | `backend/app/services/ai.py:32` | exists | 16 | FR-7.5 | 1 |
| 1.7 | `MockProvider` | `backend/app/services/ai.py:36` | exists | 16 | FR-7.5 | 1 |
| 1.7 | `IntentAlignmentService` | `backend/app/services/ai.py:66` | exists | 15, 16 | FR-7.5 | 3 |
| 1.7 | `Activity` | `backend/app/services/behavior.py:12` | exists | 15 | FR-7.7 | 3 |
| 1.7 | `BehavioralAnalyzer` | `backend/app/services/behavior.py:34` | exists | 15 | FR-7.7 | 1 |
| 1.7 | `CryptoResult` | `backend/app/services/crypto.py:18` | exists | 15 | FR-7.3 | 2 |
| 1.7 | `RequestCryptoVerifier` | `backend/app/services/crypto.py:23` | exists | 15 | FR-7.3 | 5 |
| 1.7 | `Encoder` | `backend/app/services/embeddings.py:36` | exists | 16 | FR-7.5 | 1 |
| 1.7 | `HashingEncoder` | `backend/app/services/embeddings.py:40` | exists | 16 | FR-7.5 | 4 |
| 1.7 | `SentenceTransformerEncoder` | `backend/app/services/embeddings.py:60` | exists | 16 | FR-7.5 | 4 |
| 1.7 | `EmbeddingAlignmentProvider` | `backend/app/services/embeddings.py:122` | exists | 16 | FR-7.5 | 8 |
| 1.7 | `GovernanceService` | `backend/app/services/governance.py:30` | exists | 12, 15, 17, 18 | FR-7.1, FR-7.11 – FR-7.13, FR-3.5 | 19 |
| 1.7 | `PolicyResult` | `backend/app/services/policy.py:16` | exists | 15 | FR-7.4, FR-6.3, FR-7.10 | 3 |
| 1.7 | `PermissionPolicy` | `backend/app/services/policy.py:91` | exists | 14, 15 | FR-7.4, FR-6.3, FR-7.10 | 6 |
| 1.7 | `DecisionLayer` | `backend/app/services/risk.py:20` | exists | 15 | FR-7.8, FR-7.9 | 6 |
| 1.7 | `RiskAssessment` | `backend/app/services/risk.py:31` | exists | 15 | FR-7.8, FR-7.9 | 8 |
| 1.7 | `RiskEngine` | `backend/app/services/risk.py:46` | exists | 15 | FR-7.8, FR-7.9 | 7 |
| 1.7 | `PipelineTimer` | `backend/app/services/timing.py:5` | exists | 15 | FR-7.12 | 5 |
| 1.7 / 1.5 | `JudgeVerdict` | `backend/app/services/judge.py:43` | exists | 16 | FR-7.11, FR-2.2 | 2 |
| 1.7 / 1.5 | `JudgeRequest` | `backend/app/services/judge.py:51` | exists | 16 | FR-7.11, FR-2.2 | 5 |
| 1.7 / 1.5 | `Judge` | `backend/app/services/judge.py:59` | exists | 15, 16 | FR-7.11, FR-2.2 | 2 |
| 1.7 / 1.5 | `OllamaJudge` | `backend/app/services/judge.py:103` | exists | 13, 16 | FR-7.11, FR-2.2 | 6 |
| 1.7 / 1.5 | `DraftedTools` | `backend/app/services/judge.py:154` | exists | 13 | FR-7.11, FR-2.2 | 1 |
| 1.7 / 1.5 | `OllamaScopeDrafter` | `backend/app/services/judge.py:160` | exists | 13 | FR-7.11, FR-2.2 | 4 |
| 1.8 | `FindingKind` | `backend/app/domain/security.py:7` | exists | 17 | FR-11.1 – FR-11.4, FR-13.2 | 5 |
| 1.8 | `FindingSeverity` | `backend/app/domain/security.py:15` | exists | 17 | FR-11.1 – FR-11.4, FR-13.2 | 4 |
| 1.8 | `SecurityFinding` | `backend/app/domain/security.py:22` | exists | 17, 18 | FR-11.1 – FR-11.4, FR-13.2 | 7 |
| 1.8 | `ContentScanRequest` | `backend/app/domain/security.py:34` | exists | 17 | FR-11.1 – FR-11.4, FR-13.2 | 2 |
| 1.8 | `ContentScanResult` | `backend/app/domain/security.py:41` | exists | 17 | FR-11.1 – FR-11.4, FR-13.2 | 3 |
| 1.8 | `ContentDisposition` | `backend/app/domain/security.py:49` | exists | 9, 17 | FR-11.1 – FR-11.4, FR-13.2 | 2 |
| 1.8 | `ContentIngressRequest` | `backend/app/domain/security.py:54` | exists | 9, 17 | FR-11.1 – FR-11.4, FR-13.2 | 1 |
| 1.8 | `ContentIngressResult` | `backend/app/domain/security.py:58` | exists | 9, 17 | FR-11.1 – FR-11.4, FR-13.2 | 4 |
| 1.8 | `InjectionDetector` | `backend/app/services/injection.py:12` | exists | 12, 15, 17 | FR-7.6, FR-11.1, FR-11.2 | 3 |
| 1.9 | `AgentStatus` | `backend/app/domain/agents.py:9` | exists | 14 | FR-5.1 – FR-5.3 | 2 |
| 1.9 | `AgentCreate` | `backend/app/domain/agents.py:14` | exists | 14 | FR-5.1 – FR-5.3 | 3 |
| 1.9 | `AgentIdentity` | `backend/app/domain/agents.py:32` | exists | 14 | FR-5.1 – FR-5.3 | 4 |
| 1.9 | `PolicyOperator` | `backend/app/domain/policies.py:16` | exists | 14 | FR-6.1 – FR-6.4 | 8 |
| 1.9 | `PolicyEffect` | `backend/app/domain/policies.py:27` | exists | 14 | FR-6.1 – FR-6.4 | 2 |
| 1.9 | `PolicyScope` | `backend/app/domain/policies.py:33` | exists | 14 | FR-6.1 – FR-6.4 | 2 |
| 1.9 | `PolicyRule` | `backend/app/domain/policies.py:40` | exists | 14 | FR-6.1 – FR-6.4 | 4 |
| 1.9 | `PolicyCreate` | `backend/app/domain/policies.py:63` | exists | 14 | FR-6.1 – FR-6.4 | 9 |
| 1.9 | `Policy` | `backend/app/domain/policies.py:106` | exists | 14 | FR-6.1 – FR-6.4 | 2 |
| 1.9 | `ToolSensitivity` | `backend/app/domain/tools.py:42` | exists | 14 | FR-4.1 – FR-4.4 | 4 |
| 1.9 | `ToolCategory` | `backend/app/domain/tools.py:49` | exists | 14 | FR-4.1 – FR-4.4 | 7 |
| 1.9 | `ToolDefinition` | `backend/app/domain/tools.py:79` | exists | 14 | FR-4.1 – FR-4.4 | 13 |
| 1.10 | `AuditEvent` | `backend/app/domain/audit.py:10` | exists | 18 | FR-12.1 – FR-12.3 | 18 |
| 1.10 | `AuditVerification` | `backend/app/domain/audit.py:33` | exists | 18 | FR-12.1 – FR-12.3 | 5 |
| 1.10 | `RiskChange` | `backend/app/domain/risk.py:7` | exists | 18 | FR-13.1 | 7 |
| 1.11 | `Base` | `backend/app/db/models.py:8` | exists | 19 | NFR-10; all persistence | 0 |
| 1.11 | `SessionRecord` | `backend/app/db/models.py:12` | exists | 19 | NFR-10; all persistence | 8 |
| 1.11 | `IntentAnchorRecord` | `backend/app/db/models.py:26` | exists | 19 | NFR-10; all persistence | 13 |
| 1.11 | `ToolRecord` | `backend/app/db/models.py:45` | exists | 19 | NFR-10; all persistence | 9 |
| 1.11 | `AgentRecord` | `backend/app/db/models.py:58` | exists | 19 | NFR-10; all persistence | 7 |
| 1.11 | `NonceRecord` | `backend/app/db/models.py:69` | exists | 19 | NFR-10; all persistence | 7 |
| 1.11 | `PolicyRecord` | `backend/app/db/models.py:82` | exists | 19 | NFR-10; all persistence | 7 |
| 1.11 | `ActionRecord` | `backend/app/db/models.py:94` | exists | 19 | NFR-10; all persistence | 9 |
| 1.11 | `DecisionRecord` | `backend/app/db/models.py:107` | exists | 19 | NFR-10; all persistence | 15 |
| 1.11 | `AuditRecord` | `backend/app/db/models.py:128` | exists | 19 | NFR-10; all persistence | 20 |
| 1.11 | `AuditHeadRecord` | `backend/app/db/models.py:152` | exists | 19 | NFR-10; all persistence | 5 |
| 1.11 | `SecurityFindingRecord` | `backend/app/db/models.py:161` | exists | 19 | NFR-10; all persistence | 11 |
| 1.11 | `RiskChangeRecord` | `backend/app/db/models.py:176` | exists | 19 | NFR-10; all persistence | 9 |
| 1.11 | `ApprovalRecord` | `backend/app/db/models.py:189` | exists | 19 | NFR-10; all persistence | 12 |
| 1.11 | `IntentDraftRecord` | `backend/app/db/models.py:205` | exists | 19 | NFR-10; all persistence | 12 |
| 1.11 | `Database` | `backend/app/db/session.py:8` | exists | 20 | NFR-10; all persistence | 5 |
| 1.11 | `VersionConflictError` | `backend/app/services/store.py:44` | exists | 20 | all persistence; see method groups in Figure 20 | 0 |
| 1.11 | `SessionNotFoundError` | `backend/app/services/store.py:48` | exists | 20 | all persistence; see method groups in Figure 20 | 0 |
| 1.11 | `ReplayError` | `backend/app/services/store.py:52` | exists | 20 | all persistence; see method groups in Figure 20 | 0 |
| 1.11 | `DatabaseStore` | `backend/app/services/store.py:56` | exists | 12, 13, 14, 15, 18, 20 | all persistence; see method groups in Figure 20 | 47 |

1.2 Web Dashboard has no classes (React function components); it is drawn as a package box with a note in Figure 10.

