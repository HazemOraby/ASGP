# Changelog

All notable changes to the `asgp-sdk` and `asgp-gateway` packages. The format follows
[Keep a Changelog](https://keepachangelog.com/en/1.1.0/), and versions follow
[Semantic Versioning](https://semver.org/). Both packages are released together with the same
version. See [docs/RELEASING.md](docs/RELEASING.md) for how a release is made.

## [Unreleased]

### asgp-sdk

- Interrupt-mode approvals report how they ended. After a rejection or an expiry, LangGraph
  gives the model `APPROVAL_REJECTED` / `APPROVAL_EXPIRED` (not the original escalation reason)
  and `resolve_asgp_approvals` rejects the item with that message (no more
  `APPROVAL_NOT_GRANTED`).
- A lookup that fails because ASGP is unreachable no longer ends the approval: LangGraph pauses
  again, `resolve_asgp_approvals` leaves the item pending, and `ToolGuard.check_approval`
  returns status `unavailable`. `ASGPClient.wait_for_approval` tolerates
  `max_unavailable_polls` (default 5) failed lookups in a row.

### asgp-gateway

- The approval wait survives brief ASGP outages: up to `asgp.approval_max_unavailable_polls`
  (default 5) failed checks in a row, reported in the progress message, before it ends with
  `ASGP_UNAVAILABLE`.

## [0.1.0] - not yet released

First packaged release.

### asgp-sdk

- `ToolGuard`: verifies every tool call with ASGP before it runs and never edits arguments. It
  fails closed, caches decisions per call ID, stops the run after `max_blocks` blocked calls,
  waits for or polls human approvals, and can scan tool results through content ingress.
- `ASGPClient` for the ASGP HTTP API, with optional Ed25519 request signing and intent tokens.
- Adapters: LangChain / LangGraph middleware and `ToolNode` wrapper (interrupt or wait mode); a
  raw tool loop for OpenAI, Anthropic and Ollama message formats; Claude Agent SDK permission
  callback, `PreToolUse` hook and optional `PostToolUse` result scanning; OpenAI Agents SDK tool
  guardrails, including native tool approval (`approval_mode="interrupt"`).
- `protect_tool` decorator and `guard_content` helper.

### asgp-gateway

- `asgp-gateway`: an MCP server in front of stdio or Streamable-HTTP MCP servers that routes
  every `tools/call` through ASGP. Serves MCP over stdio or Streamable-HTTP (with an optional
  bearer token, required off loopback).
- Advertises only tools registered in ASGP by default, and `asgp-gateway register` registers
  configured tools before an intent is drafted.
- Upstream headers from environment variables, separate connect and call timeouts, and
  reconnection with backoff.

### Packaging

- MIT `LICENSE`, complete package metadata, `py.typed` in both packages, and the version
  defined once in each package's `__init__.py`.
- `asgp-gateway` installs without a repository checkout from the release wheels.
- CI tests Python 3.11, 3.12 and 3.13, and builds, checks (`twine check`) and installs the
  wheels into clean virtual environments. A tag `vX.Y.Z` publishes them to a GitHub release.

[Unreleased]: https://github.com/HazemOraby/ASGP/compare/v0.1.0...HEAD
[0.1.0]: https://github.com/HazemOraby/ASGP/releases/tag/v0.1.0
