# Changelog

All notable changes to the `asgp-sdk` and `asgp-gateway` packages. The format follows
[Keep a Changelog](https://keepachangelog.com/en/1.1.0/), and versions follow
[Semantic Versioning](https://semver.org/). Both packages are released together with the same
version. See [docs/RELEASING.md](docs/RELEASING.md) for how a release is made.

## [Unreleased]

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
- Intent token providers: `ToolGuard` and `ASGPClient` accept a callable (or `IntentTokenFile`)
  as well as a fixed token. `INTENT_TOKEN_EXPIRED` / `INTENT_TOKEN_STALE` blocks tell the user to
  renew the token, are not counted toward `max_blocks` and are not cached, so a renewed token is
  picked up without a restart.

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

### Packaging

- MIT `LICENSE`, complete package metadata, `py.typed` in both packages, and the version
  defined once in each package's `__init__.py`.
- `asgp-gateway` installs without a repository checkout from the release wheels.
- CI tests Python 3.11, 3.12 and 3.13, and builds, checks (`twine check`) and installs the
  wheels into clean virtual environments. A tag `vX.Y.Z` publishes them to a GitHub release.

[Unreleased]: https://github.com/HazemOraby/ASGP/compare/v0.1.0...HEAD
[0.1.0]: https://github.com/HazemOraby/ASGP/releases/tag/v0.1.0
