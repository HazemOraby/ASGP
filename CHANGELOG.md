# Changelog

All notable changes to the `asgp-sdk` and `asgp-gateway` packages. The format follows
[Keep a Changelog](https://keepachangelog.com/en/1.1.0/), and versions follow
[Semantic Versioning](https://semver.org/). Both packages are released together with the same
version. See [docs/RELEASING.md](docs/RELEASING.md) for how a release is made.

## [Unreleased]

### asgp-sdk

- `ASGPClient` and `AsyncASGPClient` wait 20 s by default instead of 5 s, longer than the backend's
  judge and classifier timeouts together. A slow judge no longer ends in `ASGP_UNAVAILABLE` while
  the backend still records a decision (ASGP-99).
- The Claude Agent SDK `PostToolUse` hook says that a tool output was quarantined, with the finding
  codes, instead of reporting a failed scan (ASGP-100).
- Fixed: the raw tool loop and the OpenAI Agents output guardrail scan the real characters of a
  structured tool result. They were scanned as `\uXXXX` codes, which hid invisible letters from
  the scanner.

### asgp-gateway

- `asgp.timeout_seconds` defaults to 20 s instead of 10 s (ASGP-99).
- A normal stdio disconnect no longer prints a `RuntimeError` traceback (ASGP-101), and closing an
  upstream works on Python 3.11 too (ASGP-102).

## [0.1.0] - 2026-12-12

First packaged release.

### asgp-sdk

- `ToolGuard`: verifies every tool call with ASGP before it runs and never edits arguments. It
  fails closed, caches decisions per call ID, stops the run after `max_blocks` blocked calls,
  waits for or polls human approvals, and can scan tool results through content ingress.
- `ASGPClient` for the ASGP HTTP API, with optional Ed25519 request signing and intent tokens.
  It reuses one HTTP connection, and retries connection errors, `5xx` and `429` (honouring
  `Retry-After`, capped) with backoff. Every retry is signed again.
- Outages are reported apart from policy blocks: `ASGP_UNAVAILABLE` and `ASGP_RATE_LIMITED` still
  block the call, but only `max_unavailable` consecutive outages end the run
  (`RUN_TERMINATED_ASGP_UNAVAILABLE`). They don't count toward `max_blocks`.
- Approval waits that end without approval give the model the reason: `APPROVAL_REJECTED`,
  `APPROVAL_EXPIRED`, `APPROVAL_TIMEOUT` or `ASGP_UNAVAILABLE`, with what to do next.
- Adapters: LangChain / LangGraph middleware and `ToolNode` wrapper (interrupt or wait mode); a
  raw tool loop for OpenAI, Anthropic and Ollama message formats; Claude Agent SDK permission
  callback, `PreToolUse` hook and optional `PostToolUse` result scanning; OpenAI Agents SDK tool
  guardrails, including native tool approval (`approval_mode="interrupt"`).
- `protect_tool` decorator and `guard_content` helper.
- Intent token providers: `ToolGuard` and `ASGPClient` accept a callable (or `IntentTokenFile`)
  as well as a fixed token. `INTENT_TOKEN_EXPIRED` / `INTENT_TOKEN_STALE` blocks tell the user to
  renew the token, are not counted toward `max_blocks` and are not cached, so a renewed token is
  picked up without a restart.
- OpenAI Agents adapter: the tool output guardrail now scans the whole output in overlapping 100,000-character chunks. It used to scan only the first 100,000 characters and then forward the whole output, so text past that point reached the model unscanned. It also withholds output whose scan changed the text, as the Claude hook does.

- `ASGPClient` and `AsyncASGPClient` now expose `create_intent_draft(IntentDraftRequest)`,
  `get_intent_draft(draft_id)`, and `get_intent_public_key()` with strict fail-closed Pydantic
  contracts (`IntentDraftRequest`, `IntentDraftResult`, `IntentPublicKeyResult`, `ScopeItemResult`,
  `DraftStatus`).
- Interrupt-mode approvals report how they ended. After a rejection or an expiry, LangGraph
  gives the model `APPROVAL_REJECTED` / `APPROVAL_EXPIRED` (not the original escalation reason)
  and `resolve_asgp_approvals` rejects the item with that message (no more
  `APPROVAL_NOT_GRANTED`).
- A lookup that fails because ASGP is unreachable no longer ends the approval: LangGraph pauses
  again, `resolve_asgp_approvals` leaves the item pending, and `ToolGuard.check_approval`
  returns status `unavailable`. `ASGPClient.wait_for_approval` tolerates
  `max_unavailable_polls` (default 5) failed lookups in a row.
- Type hints are checked with mypy in CI (the package ships `py.typed`). Fixed what it found: the
  OpenAI Agents output guardrail read a missing `code` attribute when a scanner raised
  `ContentQuarantined`; it now reports the finding codes.
- `ASGPClient.check_backend()` reads `/api/v1/health` and returns a `BackendInfo` (version, base
  URL); it raises the new `BackendIncompatible` when the answer is not an ASGP backend or its
  version is outside the supported range (`>=0.1.0, <1.0.0`).
- `ASGPClient.list_tool_names()` and `ASGPClient.register_tool()` read and write the tool
  registry with the client's retries and error types.
- `ToolGuard.check_approval(..., consume=False)` reports a granted approval as `granted`
  without using it up, and `ToolGuard.consume_approval` uses it up.

### asgp-gateway

- `asgp-gateway`: an MCP server in front of stdio or Streamable-HTTP MCP servers that routes
  every `tools/call` through ASGP. Serves MCP over stdio or Streamable-HTTP (with an optional
  bearer token, required off loopback).
- Advertises only tools registered in ASGP by default, and `asgp-gateway register` registers
  configured tools before an intent is drafted.
- `ASGP_INTENT_TOKEN_FILE` / `asgp.intent_token_file`: the intent token is read from a file on
  every call, so the session owner renews an expired or stale token without restarting the host.
- Upstream headers from environment variables, separate connect and call timeouts, and
  reconnection with backoff.
- With `scan_results`, `structuredContent` is scanned instead of dropped. Clean structured output
  and the tool's `outputSchema` pass through. A quarantined, unscannable or oversized structured
  result is withheld and marked `isError`.
- While a call waits for human approval, the gateway sends MCP progress notifications. Streamable
  HTTP now streams responses (SSE) by default, so they reach the client. The wait ends with a
  distinct `APPROVAL_*` reason.
- `asgp.max_retries`, `asgp.max_retry_after_seconds`, `asgp.max_unavailable` and
  `asgp.approval_poll_seconds` settings.
- Faster stdio start-up (ASGP-60): `initialize` is answered as soon as the ASGP backend check passes, while upstreams start and tools are discovered in the background. Requests wait for that, so no tool is listed before its checks pass. Tool metadata is scanned concurrently, and `uvicorn` and the OAuth verifier are imported only when needed. `gateway/benchmarks/startup.py` measures start-up.
- Security (ASGP-73): in per-client HTTP mode a guard is now keyed by session, intent token and OAuth client. Before, any authenticated client that knew another client's session ID could send a forged token with it, replacing that client's token, ending its run through blocks, or racing it for its valid token. A renewed token on the same MCP session keeps the guard.

- Upstream resources and prompts are proxied (`resources/list`, `resources/templates/list`,
  `resources/read`, `prompts/list`, `prompts/get`). Every resource read is checked by ASGP as
  the tool `read_resource` with `{"uri": ...}`, so reads stay blocked until an administrator
  registers it (list it under `tools` and run `asgp-gateway register`). The returned text is
  scanned like a tool result, and content that cannot be scanned (binary, images, audio) is
  withheld. Prompts are scanned, not checked.
- An upstream tool change (`notifications/tools/list_changed`, or a `subscriptions/listen`
  event on 2026-07-28) is picked up without a restart. The new tools get the same metadata
  scan and pin checks, and clients are told (`subscriptions/listen` or
  `notifications/tools/list_changed`). The stdio gateway now always advertises
  `tools.listChanged`.
- OAuth client authentication for Streamable-HTTP (`client_auth: "oauth"`). The gateway accepts
  JWT access tokens from an external authorization server and checks the signature against its
  published keys, plus the issuer, audience (`resource_url`), expiry and required scopes, on
  every request. It also serves the RFC 9728 protected resource metadata, and binds each MCP
  session to the token's principal. The static bearer token stays the default and is unchanged.
  New dependency: `pyjwt[crypto]`.
- **Upgrade step:** the gateway now scans upstream tool metadata (names, descriptions, schemas,
  annotations) before the model sees it, and pins each tool's definition in
  `<config>.lock.json` (ASGP-26). A tool that is unpinned, changed or flagged stays hidden and
  is blocked (`TOOL_DEFINITION_CHANGED`, `TOOL_METADATA_QUARANTINED`). If the scanner is
  unreachable, the tool is hidden as `TOOL_METADATA_UNAVAILABLE` and scanned again on the next
  listing or call. Existing setups have no lock file yet, so every tool is hidden until you run
  `asgp-gateway register --config ...` once with the admin key. `register` scans the tools
  too, and never registers or pins one that fails the scan.

- Start-up check: `asgp-gateway` and `asgp-gateway register` check the API key and the ASGP
  backend (reachable, an ASGP backend, a supported version) before any upstream starts, and
  stop with one readable error line otherwise. The backend version is logged at start-up.
- Registry reads and tool registration use the SDK client instead of raw `httpx` calls.

- The approval wait survives brief ASGP outages: up to `asgp.approval_max_unavailable_polls`
  (default 5) failed checks in a row, reported in the progress message, before it ends with
  `ASGP_UNAVAILABLE`.
- Type hints are checked with mypy in CI. Fixed what it found: a call to a tool the upstream no
  longer advertises failed with `TypeError` instead of "unavailable; the call was not sent", and
  `asgp-gateway register` built its discovery gateway without a guard (it now has one that
  blocks every call).
- Progress that the upstream reports for an allowed call is relayed to the client (numbers only,
  with the gateway's own message), continuing from the approval wait's progress.
- A cancelled call (`notifications/cancelled`) stops the approval wait without consuming the
  approval and is never sent upstream afterwards; a cancel during the upstream call cancels the
  upstream request. Every case is logged.
- Sampling, elicitation and roots requests from an upstream are refused by design, as their own
  requests and inside `InputRequiredResult`. The gateway offers none of these capabilities and
  refuses to connect if it would. Upstream log messages go to the gateway log, never to the
  model.

### Packaging

- MIT `LICENSE`, complete package metadata, `py.typed` in both packages, and the version
  defined once in each package's `__init__.py`.
- `asgp-gateway` installs without a repository checkout from the release wheels.
- CI tests Python 3.11, 3.12, 3.13 and 3.14, and builds, checks (`twine check`) and installs the
  wheels into clean virtual environments. A tag `vX.Y.Z` publishes them to a GitHub release.

[Unreleased]: https://github.com/HazemOraby/ASGP/compare/v0.1.0...HEAD
[0.1.0]: https://github.com/HazemOraby/ASGP/releases/tag/v0.1.0
