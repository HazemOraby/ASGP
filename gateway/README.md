# ASGP MCP gateway

An MCP server that sits between an MCP client (Claude Desktop, Cursor, any agent framework that speaks MCP) and the real MCP servers. Every `tools/call` goes through ASGP first:

| ASGP decision | What the agent sees | Upstream tool runs? |
|---|---|---|
| ALLOW | the upstream result (scanned by content ingress if `scan_results`) | yes |
| BLOCK | `isError: true`, `Blocked by ASGP: <reasons>` | **no** |
| ESCALATE | waits for the human in the ASGP dashboard (`approval_timeout_seconds`), then ALLOW or BLOCK | only if approved |
| ASGP unreachable or `5xx` (after retries) | `Blocked by ASGP: ASGP_UNAVAILABLE` (fail closed) | **no** |
| ASGP rate limit `429` (after retries) | `Blocked by ASGP: ASGP_RATE_LIMITED` (fail closed) | **no** |
| ASGP refuses the request (other `4xx`) | `Blocked by ASGP: ASGP_REQUEST_REJECTED` | **no** |
| too many blocks (`asgp.max_blocks`, default 5) | `Blocked by ASGP: RUN_TERMINATED` | **no** |
| ASGP unavailable for `asgp.max_unavailable` calls in a row (default 10) | `Blocked by ASGP: RUN_TERMINATED_ASGP_UNAVAILABLE` | **no** |

Connection errors, `5xx` and `429` are retried `asgp.max_retries` times (default 2) with backoff; a `429` waits for `Retry-After` up to `asgp.max_retry_after_seconds` (default 10). Outages and rate limits are not counted as policy blocks: they stop the run only after `max_unavailable` failures in a row, and one successful verification resets that count.

Use the gateway when you **don't own the agent code** but its tools are MCP servers (see `docs/context/DESIGN.md` §5). It is bypass-resistant only if the upstream servers can be reached **only** through the gateway — e.g. the gateway launches them over stdio, as below.

## Install

From a [GitHub release](https://github.com/HazemOraby/ASGP/releases), without a checkout. The gateway needs the `asgp-sdk` wheel from the same release, which is not on PyPI. The repository is private, so `gh` must be signed in with an account that can read it:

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

Set `ASGP_ADMIN_KEY`, then connect to the upstream and register every configured tool:

```bash
ASGP_ADMIN_KEY=<admin-key> asgp-gateway register --config gateway/example.gateway.json
```

This command does not require `ASGP_SESSION_ID`, `ASGP_INTENT_TOKEN`, or an agent key. Only tools present in both the config and the upstream's `tools/list` are registered. Set the filesystem root in the example config to a real directory first.

## 2. Confirm the intent (human)

```bash
# agent/app drafts a scope
curl -s -X POST $ASGP/api/v1/intents/drafts -H "X-ASGP-Key: $AGENT_KEY" \
     -H 'Content-Type: application/json' -d '{"intent": "Read my project notes"}'
# the human reviews the summary and confirms (user key)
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

## Behaviour notes

- Name clashes across upstreams are exposed as `<upstream>__<tool>`; register that name in ASGP.
- With `scan_results` (default on), text results pass through content ingress; quarantined output is replaced and non-text output is withheld.
- `structuredContent` is scanned too: every object key and string value is extracted (document order, joined so a payload split across fields is still seen) and scanned in overlapping 100,000-character chunks. Clean structured output and the tool's `outputSchema` pass through unchanged. If any part is quarantined, a text block of the same result is quarantined, the scanner fails, or the output is past the bounds (depth 32, 10,000 strings, 1,000,000 characters) or not plain JSON, `structuredContent` is withheld, `[ASGP quarantined this structured tool output]` is appended and the result is marked `isError`, so clients do not expect output matching the schema.
- Upstream exceptions become `isError` results and never leak stack traces.
- Transport: `stdio` (default) or `streamable-http` (`asgp-gateway --config gateway.json --transport streamable-http --host 127.0.0.1 --port 8090 --path /mcp`).
- For Streamable-HTTP deployments reachable beyond a trusted local network, set `ASGP_GATEWAY_BEARER_TOKEN`; the gateway then requires that bearer token on every MCP request. The gateway refuses to bind to a non-loopback host without it.
- All MCP clients of one gateway process share its single ASGP session, intent token and block counter, so repeated blocks from any client end the run for all of them. Run one gateway per governed agent session; per-client sessions are future work.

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

`gateway/tests/test_gateway.py` runs real in-memory MCP servers against the real ASGP pipeline; `test_expose_registered.py` covers `expose` (registered-only listing, hidden tools still blocked, refresh and `tools/list_changed` on both protocol eras, an unreadable registry); `test_end_to_end_stdio.py` runs the CLI as a subprocess against an HTTP backend and a stdio upstream; `test_streamable_http.py` drives the Streamable-HTTP app with a real MCP client (bearer auth, ALLOW and BLOCK).
