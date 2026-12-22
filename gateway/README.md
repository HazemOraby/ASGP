# ASGP MCP gateway

An MCP server that sits between an MCP client (Claude Desktop, Cursor, any agent framework that speaks MCP) and the real MCP servers. Every `tools/call` goes through ASGP first:

| ASGP decision | What the agent sees | Upstream tool runs? |
|---|---|---|
| ALLOW | the upstream result (scanned by content ingress if `scan_results`) | yes |
| BLOCK | `isError: true`, `Blocked by ASGP: <reasons>` | **no** |
| ESCALATE | waits for the human in the ASGP dashboard (`approval_timeout_seconds`), with progress notifications; then the result, or `APPROVAL_REJECTED` / `APPROVAL_TIMEOUT` (see [Waiting for human approval](#waiting-for-human-approval-escalate)) | only if approved |
| ASGP unreachable or `5xx` (after retries) | `Blocked by ASGP: ASGP_UNAVAILABLE` (fail closed) | **no** |
| ASGP rate limit `429` (after retries) | `Blocked by ASGP: ASGP_RATE_LIMITED` (fail closed) | **no** |
| ASGP refuses the request (other `4xx`) | `Blocked by ASGP: ASGP_REQUEST_REJECTED` | **no** |
| too many blocks (`asgp.max_blocks`, default 5) | `Blocked by ASGP: RUN_TERMINATED` | **no** |
| ASGP unavailable for `asgp.max_unavailable` calls in a row (default 10) | `Blocked by ASGP: RUN_TERMINATED_ASGP_UNAVAILABLE` | **no** |

Each ASGP request may take up to `asgp.timeout_seconds` (default 20, longer than the backend's 10 s judge timeout; see `docs/DEPLOYMENT.md`). Connection errors, `5xx` and `429` are retried `asgp.max_retries` times (default 2) with backoff; a `429` waits for `Retry-After` up to `asgp.max_retry_after_seconds` (default 10). Outages and rate limits are not counted as policy blocks: they stop the run only after `max_unavailable` failures in a row, and one successful verification resets that count.

Use the gateway when you **don't own the agent code** but its tools are MCP servers (see `docs/context/DESIGN.md` §5). It is bypass-resistant only if the upstream servers can be reached **only** through the gateway — e.g. the gateway launches them over stdio, as below.

## Install

From a [GitHub release](https://github.com/HazemOraby/ASGP/releases), without a checkout. The gateway needs the `asgp-sdk` wheel from the same release, which is not on PyPI. With the GitHub CLI (or download the two `.whl` files from the release page):

```bash
gh release download v0.1.0 -R HazemOraby/ASGP -p "*.whl" -D asgp-wheels
pip install asgp-wheels/asgp_sdk-0.1.0-py3-none-any.whl asgp-wheels/asgp_gateway-0.1.0-py3-none-any.whl
asgp-gateway --help
```

Name both wheel files: pip then takes `asgp-sdk` from the release, never from a package index. Other dependencies come from PyPI.

From a checkout, for development:

```bash
pip install -e ./sdk -e ./gateway
```

## 1. Register tools (admin, before drafting)

The gateway scans the complete model-visible definition — name, title, description, input/output schemas and annotations (including permission hints) — through ASGP's content scan (`POST /api/v1/content/scan`, with the agent key, or the admin key during `register`) before advertising tools. A suspicious definition hides the tool and blocks direct calls with `TOOL_METADATA_QUARANTINED`. If the scanner can't be reached, the tool is hidden as `TOOL_METADATA_UNAVAILABLE` and scanned again on the next listing or call, so a short outage never hides it for good. The definition is joined and scanned together (so a payload split across fields is still caught). Only a definite answer is cached, by the definition's fingerprint, until the definition changes.

Registration pins a SHA-256 hash of that full definition in `<config path>.lock.json` after successful registration. Keep the lock file with the config across restarts and replicas. On a first run there is no lock file, so every tool is intentionally hidden with `TOOL_DEFINITION_CHANGED`; run `asgp-gateway register --config ...` with the admin key to create the accepted pins. The same command is how to accept an intentional upstream definition change. Changes are logged by tool name without recording untrusted descriptions. Set `tool_lock_file` in the config to choose a persistent path.

Set `ASGP_ADMIN_KEY`, then connect to the upstream and register every configured tool:

```bash
ASGP_ADMIN_KEY=<admin-key> asgp-gateway register --config gateway/example.gateway.json
```

This command does not require `ASGP_SESSION_ID`, `ASGP_INTENT_TOKEN`, or an agent key. Only tools present in both the config and the upstream's `tools/list` are registered. Set the filesystem root in the example config to a real directory first.

## 2. Confirm the intent (human)

```bash
# agent/app drafts a scope; "owner" names the user key that must confirm it
curl -s -X POST $ASGP/api/v1/intents/drafts -H "X-ASGP-Key: $AGENT_KEY" \
     -H 'Content-Type: application/json' -d '{"intent": "Read my project notes", "owner": "alice"}'
# the owner reviews the summary and confirms with their own user key (any other key gets 404)
curl -s -X POST $ASGP/api/v1/intents/drafts/<draft_id>/confirm -H "X-ASGP-Key: $USER_KEY" \
     -H 'Content-Type: application/json' -d '{"allowed_paths": ["/home/me/projects/demo"]}'
# -> session.session_id and intent_token.token
```

## 3. Configure

`example.gateway.json` fronts the reference filesystem server. The `register` command registers the tools listed under `tools`; the example sets `register_tools` to false to avoid registering again when the session starts. Anything else stays unregistered and is blocked (`UNREGISTERED_TOOL`). Tool names must match what the upstream server publishes - check them with `tools/list`.

### Which tools the client sees (`expose`)

| `expose` | `tools/list` returns |
|---|---|
| `"registered"` (default) | only upstream tools registered in ASGP, read from `GET /api/v1/tools` with the agent key |
| `"all"` | every upstream tool, registered or not |

With `"registered"` the model is not offered tools that ASGP would always block, so it does not waste calls (and blocks) on them. The list is re-read at most every `tools_refresh_seconds` (default 30) when the client lists or calls tools, so a tool registered later appears without a restart. When the list changes during a call, the gateway sends `notifications/tools/list_changed`: in-session on older MCP protocol versions, and on `subscriptions/listen` streams on 2026-07-28+. If the registry cannot be read, the last known list is kept (nothing is advertised if it was never read).

Hiding a tool does not replace ASGP: a client that calls a hidden tool anyway is still verified, blocked while the tool is unregistered, and audited. Tools that the confirmed session forbids are not hidden, because sessions are owner-only and the gateway's agent key cannot read them; ASGP blocks those calls (`TOOL_FORBIDDEN`).

Secrets come from the environment:

| Variable | Purpose |
|---|---|
| `ASGP_AGENT_KEY` | agent-role API key used for verification |
| `ASGP_SESSION_ID` | the confirmed session |
| `ASGP_INTENT_TOKEN` | the signed intent token from step 2 |
| `ASGP_INTENT_TOKEN_FILE` | optional, instead of `ASGP_INTENT_TOKEN`: a file holding the token, read on every call so the token can be renewed without a restart (see [Renewing the intent token](#renewing-the-intent-token)); also settable as `asgp.intent_token_file` |
| `ASGP_ADMIN_KEY` | required by the one-time `register` command, or automatic registration if `register_tools` is true |

## 4. Point the MCP client at the gateway

Claude Desktop (`claude_desktop_config.json`):

```json
{
  "mcpServers": {
    "governed-filesystem": {
      "command": "asgp-gateway",
      "args": ["--config", "/path/to/gateway.json"],
      "env": {
        "ASGP_AGENT_KEY": "…",
        "ASGP_SESSION_ID": "…",
        "ASGP_INTENT_TOKEN": "…"
      }
    }
  }
}
```

Remove the direct entry for the upstream server so the agent has no ungoverned path to it.

## Tested hosts

Checked on 2026-12-04 with the gateway installed from the 0.1.0 wheels into a clean virtual environment outside the checkout. No GitHub release existed yet, so the wheels were built with `python scripts/packaging.py build`, the same build the release workflow runs. Other versions: Windows 11, Python 3.13.2, `mcp` 2.3.0, Node 22.14.0. The backend ran natively (uvicorn, SQLite, the development keys from `compose.yaml`). The upstream was `@modelcontextprotocol/server-filesystem` 1.0.0, which reports protocol 2025-11-25. Its 14 tools were registered with `asgp-gateway register`, and the intent was drafted with the agent key and confirmed with the user key, as in steps 1 and 2.

The session allowed `read_text_file`, `list_directory`, `list_allowed_directories`, `get_file_info` and `create_directory` inside one folder, and forbade `write_file`, `edit_file` and `move_file`.

| Host | Version | Transport | Tools listed | Allowed call | Blocked call | Escalation, approved, then ran |
|---|---|---|---|---|---|---|
| MCP Inspector (CLI) | 1.0.7 | stdio | 14 | `read_text_file` in the folder | outside the folder: `Blocked by ASGP: PATH_OUTSIDE_BOUNDARY`; `write_file`: `Blocked by ASGP: TOOL_EXPLICITLY_FORBIDDEN` | `create_directory` |
| MCP Inspector (CLI) | 1.0.7 | `streamable-http`, bearer token | 14 (without the token: refused) | `read_text_file` | `PATH_OUTSIDE_BOUNDARY` | `create_directory` |
| Claude Code (`claude -p`) | 2.1.101 | stdio | 14 | `read_text_file` | `PATH_OUTSIDE_BOUNDARY` | `create_directory` |

The escalations were approved through the API the dashboard uses: `POST /api/v1/approvals/{id}/resolve` with the session owner's key. The dashboard button itself was not clicked. The backend audit for the Claude Code run records the three calls as ALLOW, ESCALATE and BLOCK.

**Checked again on 2026-12-10** against `main` at 9cda833, on Linux (Python 3.13.18, Node 22.23.5, `mcp` 2.3.0, the same upstream 1.0.0), with the gateway installed from freshly built 0.1.0 wheels into a clean venv, the backend run natively on SQLite with migrations applied, and the same allowed, forbidden and escalating tools:

| Host | Version | Transport | Tools listed | Allowed call | Blocked call | Escalation, approved, then ran |
|---|---|---|---|---|---|---|
| MCP Inspector (CLI) | 1.0.7 | stdio | 14 | `read_text_file` | `PATH_OUTSIDE_BOUNDARY`; `write_file`: `TOOL_EXPLICITLY_FORBIDDEN` | `create_directory` |
| MCP Inspector (CLI) | 1.0.7 | `streamable-http`, bearer token | 14 (without the token: `Missing or invalid bearer token`) | `read_text_file` | `PATH_OUTSIDE_BOUNDARY` | `create_directory` |
| MCP Inspector (CLI) | 2.18.0 | stdio | 14 | `read_text_file` | `PATH_OUTSIDE_BOUNDARY` | `create_directory` |
| MCP Inspector (web UI) | 1.0.7 | stdio | 14 | `read_text_file` | `PATH_OUTSIDE_BOUNDARY` | `create_directory`, **approved by clicking Approve once in the dashboard** |
| Grok Build (the Cursor desktop app, after the SpaceX rebrand of 30 Nov 2026) | desktop app, agent model Grok 4.7 | stdio | 14 | `read_text_file` returned the file's text | `read_text_file` outside the folder: `PATH_OUTSIDE_BOUNDARY`, and the agent reported the contents were withheld | `create_directory`, **approved by clicking Approve once in the dashboard** |

The Inspector web UI and the dashboard were driven in Chrome by Playwright; those screenshots are in [`docs/assets/gateway-hosts/`](../docs/assets/gateway-hosts/): tools listed, the allowed call, the blocked call, the escalation waiting, the dashboard approval, and the escalated call completing.

Grok Build is a real desktop MCP host a person uses by hand. It was set up from the published install path with `python scripts/host_check.py` (below): the `governed-filesystem` server showed up with its 14 tools and a green "connected" dot, and in an agent chat (Grok 4.7) the three checks ran — the allowed read returned the file, the out-of-folder read came back `Blocked by ASGP: PATH_OUTSIDE_BOUNDARY` so the agent did not get the contents, and `create_directory` waited until it was approved by clicking **Approve once** in the dashboard, then created the folder. Those screenshots carry the operator's own machine paths and user name, so they are kept with the thesis rather than committed here.

Every session's audit chain verified afterwards. One thing to know when testing by hand: after several blocks in a row ASGP ends the session (`SESSION_TERMINATED_REPEATED_BLOCKS`, then every call is `SESSION_NOT_ACTIVE`). That is the intended behaviour; start a new session to go on.

**Claude Desktop** takes the very same `claude_desktop_config.json` entry and loads the same gateway (the config and the loaded tools were confirmed), but a full in-app run was not captured separately: the operator runs Claude Desktop as their day-to-day assistant, and the identical flow is already shown in Grok Build and the Inspector.

`python scripts/host_check.py`, run from the repository root on that machine, prepares everything with the development keys: it builds the wheels and installs them into a clean venv outside the checkout, installs the upstream once (started with `node`), makes a demo folder and a folder outside it, starts a local backend (SQLite, migrations applied), registers the tools, confirms a session, writes `mcp.json` and prints the exact config to paste into each host with its file location. It needs Python 3.11+ with the backend and `requirements-dev.txt` installed, and Node. `python scripts/host_check.py session` (in a second terminal) gives a fresh session when one has ended. Checklist for each host:

1. Add the server with the config below, and remove any direct entry for the upstream.
2. The governed tools are listed.
3. `read_text_file` on a file inside the allowed folder returns its text.
4. `read_text_file` outside the folder shows `Blocked by ASGP: PATH_OUTSIDE_BOUNDARY`.
5. `create_directory` waits; approve it in the dashboard (Approvals, with the owner's user key), and the folder is created.
6. Note the host's version, and save a screenshot of each step.

The configs used. They are the same for every host that reads `mcpServers`: Inspector `--config`, Claude Code `--mcp-config`, and Claude Desktop.

```json
{
  "mcpServers": {
    "governed-filesystem": {
      "command": "C:/path/to/venv/Scripts/asgp-gateway.exe",
      "args": ["--config", "C:/path/to/gateway.json"],
      "env": {
        "ASGP_AGENT_KEY": "…",
        "ASGP_SESSION_ID": "…",
        "ASGP_INTENT_TOKEN": "…"
      }
    }
  }
}
```

```bash
# MCP Inspector, stdio
npx -y @modelcontextprotocol/inspector@1.0.7 --cli --config mcp.json --server governed-filesystem --method tools/list
npx -y @modelcontextprotocol/inspector@1.0.7 --cli --config mcp.json --server governed-filesystem --method tools/call --tool-name read_text_file --tool-arg path=C:/path/to/demo/notes.txt
# MCP Inspector, Streamable-HTTP (gateway started with ASGP_GATEWAY_BEARER_TOKEN set)
asgp-gateway --config gateway.json --transport streamable-http --host 127.0.0.1 --port 8090 --path /mcp
npx -y @modelcontextprotocol/inspector@1.0.7 --cli http://127.0.0.1:8090/mcp --transport http --header "Authorization: Bearer <token>" --method tools/list
# Claude Code, headless
claude -p "<task>" --mcp-config mcp.json --strict-mcp-config --allowedTools "mcp__governed-filesystem__read_text_file,mcp__governed-filesystem__create_directory"
```

What we learned:

- **Start-up time (ASGP-60).** Over stdio, the gateway now answers `initialize` as soon as the ASGP backend check has passed. Starting the upstreams, discovering their tools and scanning the tools' metadata (concurrently) then continue in the background, and every request (`tools/list`, `tools/call`, resources, prompts) waits until that has finished, so no tool is listed or called before its checks pass. Measured with `gateway/benchmarks/startup.py` (Windows 11, Python 3.13, Node 22.14, backend on the same machine, median of 5 runs):

  | Upstream started with | `initialize` before → after | `tools/list` before → after |
  |---|---|---|
  | `npx -y @modelcontextprotocol/server-filesystem` | 6.77 s → 2.92 s | 6.78 s → 6.52 s |
  | `node <dir>/.../dist/index.js` (installed once) | 4.22 s → 2.96 s | 4.23 s → 3.76 s |

  Headless Claude Code (`claude -p`, 2.1.101) waits 5 s for an MCP server's tools, not only for `initialize`. With `npx` the tools still arrive too late (the server stays `pending`). npx alone takes about 3.3 s to start the upstream here (with or without `--prefer-offline`), on top of about 2 s of Python start-up. Starting the upstream earlier would mean starting it before the backend check, which the gateway never does. **For hosts that wait a fixed time, install the upstream once and start it with `node`**: `npm install --prefix <dir> @modelcontextprotocol/server-filesystem`, then `"command": "node", "args": ["<dir>/node_modules/@modelcontextprotocol/server-filesystem/dist/index.js", "<root>"]`. With that config, headless Claude Code connected and had the governed tools. Interactive hosts and hosts that wait longer work with `npx`.
- **Git Bash on Windows** rewrites `--path /mcp` into a Windows path (`C:/Program Files/Git/mcp`), and the gateway then answers 404. Set `MSYS_NO_PATHCONV=1`, or start the gateway from PowerShell or cmd.
- **Escalation demo.** `example.gateway.json` marks `move_file` as high sensitivity and `delete`. Even when the session allows it, its risk score reaches the block threshold, so ASGP blocks it (`RISK_THRESHOLD_BLOCK`) rather than escalating. A medium-sensitivity tool such as `create_directory` shows the approval flow.

## Behaviour notes

- Start-up check: before any upstream server is started, the gateway (and `asgp-gateway register`) reads `GET /api/v1/health` with the SDK client and logs `ASGP backend <version> at <url>`. It refuses to start, with one error line on stderr and nothing served, when the API key is missing (reported before any request is sent), when the backend is unreachable after the SDK's usual retries, when the key is refused, or when the backend is not ASGP or its version is outside the range this SDK supports (`>=0.1.0, <1.0.0`). Registry reads (`expose: "registered"`) and tool registration go through `ASGPClient.list_tool_names` / `register_tool`, so they get the same retries and errors as every other ASGP call.
- Name clashes across upstreams are exposed as `<upstream>__<tool>`; register that name in ASGP.
- With `scan_results` (default on), text results pass through content ingress; quarantined output is replaced and non-text output is withheld.
- `structuredContent` is scanned too: every object key and string value is extracted (document order, joined so a payload split across fields is still seen) and scanned in overlapping 100,000-character chunks. Clean structured output and the tool's `outputSchema` pass through unchanged. If any part is quarantined, a text block of the same result is quarantined, the scanner fails, or the output is past the bounds (depth 32, 10,000 strings, 1,000,000 characters) or not plain JSON, `structuredContent` is withheld, `[ASGP quarantined this structured tool output]` is appended and the result is marked `isError`, so clients do not expect output matching the schema.
- Upstream exceptions become `isError` results and never leak stack traces.
- **Requests from an upstream back to the client are refused.** Sampling (asking the host's LLM), elicitation (asking the user) and roots (asking which folders the client exposes) would let an upstream reach the model or the user without going through ASGP, and a sampling answer is untrusted content. The gateway offers none of these capabilities to an upstream, and refuses each request with `INVALID_REQUEST`, whether it comes as its own request (protocol 2025-11-25 and older) or inside an `InputRequiredResult` (2026-07-28). A tool call that needs one fails closed and is logged (`Upstream <name> asked for sampling during <tool>; refused`). Passing any of these through would need its own design.
- Upstream log messages go to the gateway log (`asgp_gateway.upstream`, from level `info`, truncated to 2,000 characters), never to the model.
- Transport: `stdio` (default) or `streamable-http` (`asgp-gateway --config gateway.json --transport streamable-http --host 127.0.0.1 --port 8090 --path /mcp`).
- Streamable-HTTP clients authenticate in one of two ways (`client_auth`); see [Client authentication](#client-authentication-streamable-http).
- By default all MCP clients of one gateway process share its single ASGP session, intent token and block counter, so repeated blocks from any client end the run for all of them. Over Streamable-HTTP, `per_client_sessions` gives each client its own session (next section).

### Client authentication (Streamable-HTTP)

| `client_auth` | Clients send | Checked |
|---|---|---|
| `"static"` (default) | `Authorization: Bearer <ASGP_GATEWAY_BEARER_TOKEN>` | the one shared secret, when it is set. The gateway refuses to bind to a non-loopback host without it. |
| `"oauth"` | `Authorization: Bearer <access token>` from your OAuth / OpenID Connect authorization server | a JWT access token checked locally on every request: signature against the server's published keys, issuer, audience (this gateway), expiry and required scopes |

**Static token.** Every client shares one secret, so the gateway cannot tell clients apart, and access can't be expired or revoked for one client. Fine on a trusted network.

**OAuth.** The gateway is an OAuth 2.1 resource server, as the MCP authorization specification describes. Tokens come from any authorization server that issues JWT access tokens (Keycloak, Microsoft Entra ID, Auth0, Okta …). The gateway never issues tokens. The design and its trade-offs are in [docs/design/GATEWAY_OAUTH.md](../docs/design/GATEWAY_OAUTH.md).

```json
{
  "transport": "streamable-http",
  "host": "0.0.0.0",
  "client_auth": "oauth",
  "oauth": {
    "issuer": "https://auth.example.com/realms/asgp",
    "jwks_url": "https://auth.example.com/realms/asgp/protocol/openid-connect/certs",
    "resource_url": "https://gateway.example.com/mcp",
    "required_scopes": ["mcp:tools"]
  }
}
```

- **Configure the token's audience.** `resource_url` is the gateway's public MCP URL. The authorization server must put it in the token's `aud` claim (the RFC 8707 `resource` parameter, or an audience mapper), so a token issued for another service is refused.
- **Optional settings:**
  - `algorithms` (default `RS256`, `ES256`; asymmetric only, never `none` or HMAC);
  - `leeway_seconds` (30), the clock skew allowed;
  - `jwks_cache_seconds` (300);
  - `authorization_servers` (default `[issuer]`).
  - `jwks_url` must be `https`, except on a loopback host.
- **What clients get.** A missing, invalid, expired or wrong-audience token gets `401`, and a token without a required scope gets `403`. Both carry `WWW-Authenticate: Bearer … resource_metadata="…"`. That URL is the protected resource metadata (RFC 9728), served at `/.well-known/oauth-protected-resource<path>`; MCP clients use it to find the authorization server.
- **Keys and expiry.**
  - The keys are cached. A token signed with a new key makes the gateway fetch them again, at most every 30 s, so key rotation needs no restart.
  - If the keys cannot be fetched, every token is refused (fail closed).
  - Expiry is checked on every request.
  - To cut off one client, revoke it at the authorization server and keep token lifetimes short. Ending the ASGP session stops it at once either way.
- **A token is not an ASGP permission.** It only says who the client is. What the client may do is still decided by ASGP: through the gateway's agent key, and against the human-confirmed session (shared, or per client with `per_client_sessions`). Each MCP session is bound to the token's principal, so another user's token cannot take over that session.
- **Choose one mode.** With `"oauth"`, leave `ASGP_GATEWAY_BEARER_TOKEN` unset: the gateway refuses to start with both. OAuth only applies to `streamable-http`; with stdio, the host that starts the process is the client.

### One gateway, several clients (`per_client_sessions`)

With `"transport": "streamable-http"` and `"per_client_sessions": true`, each MCP client brings its own ASGP session, confirmed by a human for that client, in two headers it sends with every request:

| Header | Value |
|---|---|
| `X-ASGP-Session` | the ASGP session ID |
| `X-ASGP-Intent-Token` | that session's intent token |

The gateway keeps one guard per client: per ASGP session, intent token and, with OAuth, authenticated client. Each client has its own block counter, run termination, approvals and audit trail, and a client that sends another token for the same session ID (for example a forged one) gets a separate guard: it can't change, exhaust or borrow the guard of the client that holds the real token. `ASGP_SESSION_ID` and `ASGP_INTENT_TOKEN` are not used in this mode; the agent key (`ASGP_AGENT_KEY`) and, off loopback, the bearer token are shared.

| The request | The client sees |
|---|---|
| no `X-ASGP-Session` | `Blocked by ASGP: ASGP_CLIENT_SESSION_MISSING` |
| a session that is not a UUID | `Blocked by ASGP: ASGP_CLIENT_SESSION_INVALID` |
| no `X-ASGP-Intent-Token` | `Blocked by ASGP: INTENT_TOKEN_MISSING` |
| a token that can't be read, or belongs to another session | `Blocked by ASGP: INTENT_TOKEN_MALFORMED` / `INTENT_TOKEN_SESSION_MISMATCH` |
| another ASGP session on an MCP session already bound to one | `Blocked by ASGP: ASGP_CLIENT_SESSION_CHANGED` |

These are checked by the gateway before anything is sent to ASGP or the upstream. The token's signature, expiry and match with the current intent are still checked by ASGP on every call. A client renews an expired or stale token by sending the new one in the header on its MCP session; it doesn't need to reconnect, and its guard (with its block counter) moves to the new token. Without MCP sessions (the 2026-07-28 protocol, or stateless HTTP) a renewed token starts a new guard.

A client's guard is released when its MCP session ends (`DELETE`, 2025 protocol versions), after `client_session_idle_seconds` (default 1800) without a tool call, or, beyond `max_client_sessions` (default 1000), least recently used first. The 2026-07-28 protocol has no MCP sessions, so there only the idle timeout and the cap apply. A released guard starts a fresh block counter if the client comes back; ASGP's own per-session block limit (`ASGP_MAX_BLOCKS_PER_SESSION`) is not affected.

### Renewing the intent token

An intent token is valid for `ASGP_INTENT_TOKEN_TTL_SECONDS` (default 3600), and it goes stale as
soon as the user changes the session's intent (`PUT /api/v1/sessions/{id}/intent`). From then on
ASGP blocks every call:

| Situation | The client sees | Counts toward `max_blocks` / ends the session |
|---|---|---|
| token expired | `Blocked by ASGP: INTENT_TOKEN_EXPIRED. The intent token for this session has expired … the session owner must issue a new intent token …` | no |
| intent changed | `Blocked by ASGP: INTENT_TOKEN_STALE. The user changed this session's intent …` | no |
| token file missing, unreadable or empty | `Blocked by ASGP: INTENT_TOKEN_UNAVAILABLE …` (nothing is sent to ASGP) | no |
| forged, malformed, missing or another session's token | `Blocked by ASGP: INTENT_TOKEN_…` | **yes**, as any block |

Expired and stale tokens also do not raise the session's risk score: they come from time passing
or the user's own change, not from anything the agent tried. Only the session owner can issue a
new token, so the agent can never renew its own:

```bash
curl -X POST "$ASGP/api/v1/intents/sessions/$ASGP_SESSION_ID/token" -H "X-ASGP-Key: $USER_KEY"
# -> {"token": "v1....", "expires_at": "..."}
```

With `ASGP_INTENT_TOKEN` the new token only takes effect after the MCP host restarts the gateway.
With a token file it takes effect on the next call: set `ASGP_INTENT_TOKEN_FILE` (or
`asgp.intent_token_file`) instead of `ASGP_INTENT_TOKEN`, and replace the file's content with the
new token. Replace it atomically, so a call never reads half a token:

```bash
printf '%s' "$NEW_TOKEN" > token.new && mv token.new /path/to/intent-token
```

The file is a secret: restrict its permissions to the user running the gateway. The gateway
refuses to start if the configured file is missing or empty, and the file wins if both it and
`ASGP_INTENT_TOKEN` are set.

### Waiting for human approval (ESCALATE)

An escalated call is held while the gateway checks the approval every `asgp.approval_poll_seconds` (default 2) for up to `asgp.approval_timeout_seconds` (default 120). If the client sent a `progressToken` with the call, every check also sends an MCP progress notification. Its `progress` is the seconds waited, `total` is the timeout, and the message says the call is waiting for human approval in the ASGP dashboard and includes the approval id. Over Streamable-HTTP the gateway answers with SSE when a call runs long, so the notifications and keep-alive pings reach the client. Quick calls still get a plain JSON reply. With `--log-level INFO` the gateway logs when a call starts and stops waiting.

| How the wait ends | What the agent sees | Tool runs? |
|---|---|---|
| approved in the dashboard | the tool result | yes, once |
| rejected | `Blocked by ASGP: APPROVAL_REJECTED. A human rejected this call …` | no |
| nobody decided in time | `Blocked by ASGP: APPROVAL_TIMEOUT. A human approval was requested, but nobody approved it within 120 s … Open Approvals in the ASGP dashboard, retry the call, and approve the new request while it waits.` | no |
| the approval expired in ASGP | `Blocked by ASGP: APPROVAL_EXPIRED. …` | no |
| ASGP could not be reached for `asgp.approval_max_unavailable_polls` checks in a row (default 5) | `Blocked by ASGP: ASGP_UNAVAILABLE. ASGP could not be reached to check the human approval, so the call did not run. Retry the call once ASGP is reachable.` | no |

A check that fails because ASGP is unreachable does not end the wait at once: the gateway keeps checking, logs a warning, and adds `(ASGP is unreachable right now, still waiting)` to the progress message. One answered check resets the count. If ASGP stays unreachable until the timeout, the call ends with `APPROVAL_TIMEOUT`.

The SDK adapters that wait (raw loop, LangChain `approval_mode="wait"`, Claude Agent SDK, OpenAI Agents `approval_mode="wait"`) return the same reason codes and messages.

**Choosing `approval_timeout_seconds`.** Keep it below the time your MCP host allows for one tool call, leaving room for verification and the tool itself. Otherwise the host gives up first and the agent never sees why.

- **Claude Code** (documented in [Claude Code MCP docs](https://code.claude.com/docs/en/mcp)): `MCP_TOOL_TIMEOUT` (milliseconds, default about 28 hours), or a per-server `"timeout"` in `.mcp.json`, is a hard limit that progress notifications do not extend. A separate idle timeout (`CLAUDE_CODE_MCP_TOOL_IDLE_TIMEOUT`, default 5 minutes for HTTP servers and 30 minutes for stdio) aborts a call that sends no response and no progress. The gateway's progress notifications every 2 s keep that idle timer from firing. The default 120 s works. If you raise it, set the server's `"timeout"` above it.
- **Cursor** (from a [Cursor forum thread](https://forum.cursor.com/t/agent-acp-mcp-tools-call-times-out-at-60s-with-no-way-to-configure-it/163925); not tested by us): Cursor staff confirmed that the `agent` CLI / ACP path stops `tools/call` after a fixed 60 s, and progress notifications do not extend it. Use `"approval_timeout_seconds": 45` there. The same reply gives the IDE about 60 minutes, so the default 120 s fits the IDE.
- **Claude Desktop** (not tested by us): a [user report](https://github.com/anthropics/claude-code/issues/63379), now closed, said Desktop cancelled stdio tool calls at about 60 s. Until this host is tested (ASGP-34), use `"approval_timeout_seconds": 45` with it.

### Progress and cancellation

- **Upstream progress.** When the client sends a `progressToken` with a call, progress that the upstream tool reports for an allowed call is relayed to the client, so a host whose timeout is reset by progress does not give up on a slow tool. Only the numbers are relayed. The upstream's message text is untrusted, so the gateway replaces it with its own (`Upstream tool <name> is running`). After an approval wait, the upstream's values count on from where the wait's progress stopped, because MCP requires every value to be larger than the last.
- **Client cancellation** (`notifications/cancelled`, or a dropped Streamable-HTTP request):

  | When the client cancels | What happens |
  |---|---|
  | during verification | the call is never sent upstream |
  | while waiting for a human approval | polling stops; the approval is not consumed, and the call is never sent upstream, even if the human approves later |
  | just as the approval is being consumed | the call is never sent upstream; the approval may already be used up |
  | during the upstream call | the gateway cancels the upstream request too; the tool may already have taken effect |

  Each case is logged as a warning that names the tool or the approval. Tested over stdio and Streamable-HTTP.

### Resources and prompts

The gateway also proxies upstream resources (`resources/list`, `resources/templates/list`, `resources/read`) and prompts (`prompts/list`, `prompts/get`), so a host keeps them when a server is routed through ASGP.

- **Every resource read is checked by ASGP** as a call to the tool `read_resource` with arguments `{"uri": "<uri>"}`. It is blocked (`UNREGISTERED_TOOL`) until an administrator registers that tool, so out of the box no resource is read. To allow reads, register it like any other tool (`asgp-gateway register` does this when it is listed under `tools`):

  ```json
  "tools": {"read_resource": {"sensitivity": "low", "category": "read"}}
  ```

  A read can then be allowed, blocked or escalated for a human approval, and every read is audited. A refusal is an MCP error starting with `Blocked by ASGP`; the upstream is never asked for that resource.
- **Prompts are not checked by ASGP** (the user picks them in the host), but like resources their text reaches the model, so it is scanned.
- **Returned text is scanned** by content ingress before the client sees it, as for tool results (with `scan_results`, the default). Injected content is replaced by `[ASGP quarantined …]`. Binary resource content, and prompt content that is not text (images, audio, binary resources, links), is withheld because it cannot be scanned.
- Reads are routed by URI: to the upstream that listed it, else to the upstream whose resource template matches it (longest prefix), else to the only upstream that offers resources. Otherwise the read fails with `UNKNOWN_RESOURCE`. Prompt names offered by several upstreams are exposed as `<upstream>__<name>`.

### Upstream tool changes

When an upstream changes its tools (`notifications/tools/list_changed` on older protocol versions, a `subscriptions/listen` event on 2026-07-28), the gateway reads its tools again and runs the same checks as at start-up: the metadata scan, and the pins if `tool_lock_file` is set. A new or changed tool stays hidden until it passes them. If what clients can see changed, they are told without a restart: on their `subscriptions/listen` stream (2026-07-28 clients) or with `notifications/tools/list_changed` (older clients). The registry filter (`expose`) still applies.

### Measuring the gateway's overhead

With `--log-level INFO` the gateway logs one line per tool call: how long the governance step held it, split into the ASGP round trip, the backend pipeline and (for ESCALATE) the approval wait, for example `Governance for read_email: ALLOW in 9.8 ms (ASGP round trip 9.1 ms, backend pipeline 5.0 ms)`. `python -m demo.bench_overhead` measures the same tool directly against the upstream and through the gateway and writes `evaluation/latest/OVERHEAD.md` (median, P95, P99, with the machine it ran on).

### Authenticated HTTP upstream and recovery

For a Streamable-HTTP upstream, map each HTTP header to an environment variable in the
upstream configuration. The config never contains the credential itself:

```json
{
  "upstreams": [
    {
      "name": "remote",
      "url": "https://mcp.example.org/mcp",
      "headers": {"Authorization": "Bearer ${REMOTE_MCP_TOKEN}"},
      "timeout_seconds": 10,
      "call_timeout_seconds": 300
    }
  ]
}
```

Set `REMOTE_MCP_TOKEN` in the gateway process environment before starting it. A missing
variable leaves that upstream unavailable; do not place the token in the JSON file.
The same syntax supports other headers, e.g. `"X-API-Key": "${REMOTE_API_KEY}"`.
Each upstream has `timeout_seconds` for connection and tool discovery (10 seconds by default,
up to 120) and `call_timeout_seconds` for tool execution (300 seconds by default, up to 3600).

When an upstream drops or its stdio process crashes, that call returns an error saying its
outcome is unknown; check the upstream before retrying an action. A failed call is
**never replayed** (it might already have executed). The gateway reconnects after genuine
transport failures and re-discovers tools. A tool execution timeout does not restart a
still-live server. A call blocked before transmission reports that it was not sent.
Unhealthy upstreams retry with bounded backoff so `tools/list` stays responsive;
`tools/list` refreshes the published catalog. Healthy upstreams continue to
work while one is down. Health and failure logs contain the upstream name and error type,
not credentials or response bodies.

## Tests

`gateway/tests/test_gateway.py` runs real in-memory MCP servers against the real ASGP pipeline; `test_expose_registered.py` covers `expose` (registered-only listing, hidden tools still blocked, refresh and `tools/list_changed` on both protocol eras, an unreadable registry); `test_end_to_end_stdio.py` runs the CLI as a subprocess against an HTTP backend and a stdio upstream; `test_streamable_http.py` drives the Streamable-HTTP app with a real MCP client (bearer auth, ALLOW and BLOCK); `test_resources_and_prompts.py` covers resources and prompts (reads checked as `read_resource`, injected and binary content withheld, routing, name clashes) and an upstream tool change reaching both kinds of client over stdio, on both upstream protocol eras; `test_oauth.py` covers OAuth mode (valid, expired, not-yet-valid, wrong-audience, wrong-issuer, forged, `alg: none`, HMAC and garbage tokens; key rotation; unreachable keys; the 401/403 answers and metadata; a session reused by another principal; and a real MCP client end to end).
