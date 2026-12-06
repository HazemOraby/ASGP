# ASGP SDK public API

These names are exported from `asgp_sdk`. Adapter helpers live under
`asgp_sdk.adapters`; see the [guide index](../README.md#guides-and-reference).

## Clients and runtime

| Name | Purpose |
| --- | --- |
| `ASGPClient` | Synchronous HTTP client. Pass the backend base URL (without `/api/v1`), an API key for the operation's role, and optional timeout, retry, intent-token and signer settings. Use as a context manager or call `close()`. |
| `AsyncASGPClient` | Async client for verification, ingress, approvals and intent draft helpers. Use with `async with` or `aclose()`. |
| `BackendInfo` | Backend `version` and `base_url` returned by the sync client's `check_backend()`. |
| `ToolGuard` | Per-run gate. Configure the verifier, `session_id`, optional `intent_token` and optional `content_guard`. Use `check` / `acheck`, `resolve_approval` / `aresolve_approval`, and `scan_result` / `ascan_result`. |
| `GuardDecision` | Result of a guard check with outcome, reason codes, action ID, optional approval ID and latency. Use `allowed` only for ALLOW. |
| `IntentCheck` | Result of `guard.check_intent(public_key)`, with `valid`, a reason code and whether the signature was checked. `require_intent` raises for an unusable token. |
| `CoverageReport` | Adapter configuration findings in `guarded`, `unguarded`, `unchecked` and `notes`. `ok` means nothing was flagged; `warn()` reports findings through logging. |
| `Verifier` | Protocol: `verify(ActionRequest) -> VerificationResult`. |
| `ContentGuard` | Protocol: `ingest_content(ContentIngressRequest) -> ContentIngressResult`. |
| `guard_content` | Synchronous helper that returns scanned text or raises when it cannot be returned safely. |
| `protect_tool` | Decorator for sync or async Python functions. Verifies bound arguments before invocation; use the same guard across tools. It does not scan results automatically. |

Both clients expose `verify`, `ingest_content`, `create_intent_draft`, `get_intent_draft`,
`get_intent_public_key`, `get_approval`, `consume_approval`, and `wait_for_approval`.
The synchronous client also exposes `check_backend`, `list_tool_names`, `register_tool`
and stateless `scan_content`. Backend compatibility and HTTP errors are reported as SDK
exceptions. Retries are bounded for transient connection failures, server errors and rate
limits. A read timeout or rejected request can still fail immediately.

`ToolGuard` accepts `on_decision` and `on_approval` hooks. Decisions include
`client_latency_ms` and `server_latency_ms`; approval outcomes can include `waited_ms`.
Hook exceptions are logged without changing the verdict.

## Credentials and signing

| Name | Purpose |
| --- | --- |
| `Ed25519KeyPair` | Generate a key pair with `generate()`; register `public_key_base64` with ASGP (`POST /api/v1/agents`, with the agent API key's name as `key_name`), and build a signer with `signer(agent_id)`. Keep the private key on the agent. |
| `ActionSigner` | Signs an action request against a specific confirmed intent anchor. Pass it to the client with `intent_anchor_hash` for tools that require request signatures. |
| `IntentTokenFile` | Callable that reads the current intent token from a file on each check. |
| `IntentTokenProvider` | Type alias for a callable returning the current intent token or `None`. |
| `IntentTokenSource` | Type alias for a fixed token string, provider, or `None`. |

## Request and response models

| Name | Purpose |
| --- | --- |
| `ActionRequest` | Session, tool name and parameters to verify, plus optional token and signing fields. |
| `VerificationResult` | Backend verdict with reason codes and action metadata, including an approval ID when applicable. |
| `DecisionOutcome` | Enum of `ALLOW`, `BLOCK` and `ESCALATE`. |
| `ApprovalResult` | Approval linked to a specific action and session, with state and timestamps. |
| `ApprovalState` | Pending, approved, rejected, expired or consumed. |
| `IntentDraftRequest` | Intent text, optional candidate tools and boundaries, and the human owner when creating as an agent. |
| `IntentDraftResult` | Proposed scope and status, with a session ID once confirmation has created a session. |
| `DraftStatus` | Pending, confirmed, rejected or expired. |
| `ScopeItemResult` | A tool recommendation with inclusion, approval requirement and reason. |
| `IntentPublicKeyResult` | Backend algorithm and public key used to validate intent-token signatures. |
| `ContentIngressRequest` | Session ID, source and text for the session-aware scanner. |
| `ContentIngressResult` | Content disposition, safe text if available and any security findings. |
| `ContentDisposition` | Whether content was accepted or quarantined. |
| `SecurityFindingResult` | An individual finding from ASGP, including its code and evidence. |

## Exceptions

| Name | Purpose |
| --- | --- |
| `ActionBlocked` | ASGP blocked execution; inspect `reason_codes`. |
| `ApprovalRequired` | The decorator could not obtain usable approval for the proposed action. |
| `BackendIncompatible` | A health response is not from a supported ASGP backend. |
| `ContentQuarantined` | Content cannot be forwarded safely; inspect `finding_codes`. |
| `IntentTokenUnavailable` | The configured token source could not supply a usable token. |
| `RateLimited` | Backend throttled the request; may include a retry delay. |
| `RequestRejected` | Backend rejected a request; inspect `status_code`. |
| `RunTerminated` | A run limit was reached or an initial intent check failed; inspect `reason_code`. |
| `VerificationUnavailable` | The client could not obtain a usable decision. This is the base class of `RateLimited` and `RequestRejected`. |
