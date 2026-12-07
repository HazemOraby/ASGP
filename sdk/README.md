# ASGP Python SDK

ASGP checks an agent's proposed tool call against the user's confirmed intent before the tool
runs. Use the SDK when you own the agent code and can route tool calls through an adapter.

## Install

Use Python 3.11 or later (tested in CI on Python 3.11–3.14). Download the SDK wheel from an
[ASGP GitHub release](https://github.com/HazemOraby/ASGP/releases) that you can access and install
it with `python -m pip install path/to/asgp_sdk-<version>-py3-none-any.whl`. Use the actual
filename. Add `[langchain]`, `[openai]`, or `[claude]` after the wheel filename for the
corresponding adapter, quoting the full requirement. The raw adapter and `protect_tool` need
no extra. The project distributes release wheels on GitHub, and the SDK includes `py.typed`.

To work from a checkout, install the SDK with `python -m pip install -e ./sdk`. For all examples
on this page and in the guides, install the backend and adapter dependencies in a virtual
environment with `python -m pip install -r requirements-dev.txt` from the repository root.

## Quickstart: Draft → Confirm → ToolGuard

Run `python sdk/examples/quickstart.py` from the repository root. The
[complete example](https://github.com/HazemOraby/ASGP/blob/main/sdk/examples/quickstart.py) starts
a disposable in-process ASGP backend, sets up an inbox tool, and makes a signed call using
`GuardedToolbox`. It uses no model, real inbox, or external service. CI also runs this exact
script against an installed SDK release wheel, outside the checkout.

1. The administrator registers the tool and, for tools that require signed requests, the
   agent's Ed25519 public key.
2. The agent calls `ASGPClient.create_intent_draft(IntentDraftRequest(...))` with the intended
   task and `owner` naming the configured human. A draft does not authorize tools.
3. The human reviews and confirms in the dashboard. Confirmation creates a **session** with
   approved tools and boundaries and issues a signed **intent token** tied to that session and
   its current intent. The example simulates this step with a separate human key. In a real
   integration the agent holds only its own API key and receives the confirmed session details
   and token through a trusted channel. `get_intent_draft` can follow the draft status; it does
   not return the token.
4. Configure one `ToolGuard` per run with the session ID, token and verifier. When request
   signing is required, configure the client with an `ActionSigner` and the session's
   `intent_anchor_hash`. The agent request signature and the human's intent token serve
   separate roles. Call `require_intent` with the public key from a trusted backend to catch
   missing, invalid or expired tokens before the model runs. The backend still checks the
   current intent and session state on every call.

## Decisions and failures

| Outcome | What happens |
| --- | --- |
| **ALLOW** | The adapter may execute the exact call that was checked. |
| **BLOCK** | The adapter withholds the call and reports why. A verification failure also blocks the call. |
| **ESCALATE** | A human must approve in ASGP. The adapter either waits or pauses the run, depending on the integration. The approval must be consumed for this action before execution. |

`ToolGuard` tracks blocks across tools in the same run and stops later calls with
`RunTerminated` after `max_blocks` policy blocks or `max_unavailable` consecutive availability
failures, with defaults of 5 and 10. Use the adapters' error and termination handling to stop
the run cleanly. Missing or invalid tokens can block a call. An expired or stale token, or an
unreadable token provider, has a dedicated recovery path and does not increment the normal
policy block count.

**Result scanning** is a separate control. Configure `content_guard=client` and enable
`scan_results` in the adapter when supported. Without a content guard, the general guard's
scanning methods pass text through. The Claude hook rejects that configuration when scanning
is enabled. Use `guard_content` for external text in your own result handling. Do not forward
the original result if scanning fails. Check the adapter guide for handling of large results.

For async integrations use `AsyncASGPClient` and the guard's async methods. Use
`IntentTokenFile` or another token provider for long-running processes. It reads the current
token on each check, so the owner can issue a new token after expiry or an intent update.
For signed actions, update the client's anchor hash too if the confirmed intent changed.

## Guides and reference

- [LangChain and LangGraph](https://github.com/HazemOraby/ASGP/blob/main/sdk/docs/langchain.md)
- [OpenAI Agents SDK](https://github.com/HazemOraby/ASGP/blob/main/sdk/docs/openai-agents.md)
- [Claude Agent SDK](https://github.com/HazemOraby/ASGP/blob/main/sdk/docs/claude-agent.md)
- [Raw OpenAI, Anthropic, and Ollama loops](https://github.com/HazemOraby/ASGP/blob/main/sdk/docs/raw-loop.md)
- [Wrapping a function with protect_tool](https://github.com/HazemOraby/ASGP/blob/main/sdk/docs/protect-tool.md)
- [Public API reference](https://github.com/HazemOraby/ASGP/blob/main/sdk/docs/api-reference.md)
- [Troubleshooting and reason codes](https://github.com/HazemOraby/ASGP/blob/main/sdk/docs/troubleshooting.md)

ASGP covers tools routed through the SDK. Provider-hosted tools and direct calls around the
adapter are outside this boundary. See the project's
[limitations](https://github.com/HazemOraby/ASGP/blob/main/docs/LIMITATIONS.md).
