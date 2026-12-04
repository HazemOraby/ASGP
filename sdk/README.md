# ASGP SDK adapters

## Install

From a [GitHub release](https://github.com/HazemOraby/ASGP/releases). The package is not on PyPI, and the repository is private, so `gh` must be signed in with an account that can read it:

```bash
gh release download v0.1.0 -R HazemOraby/ASGP -p "asgp_sdk-*.whl" -D asgp-wheels
pip install "asgp-wheels/asgp_sdk-0.1.0-py3-none-any.whl[langchain]"   # extras: langchain, claude, openai
```

From a checkout, for development: `pip install -e ./sdk`. The package ships `py.typed`.

## Quickstart: Design v4 flow (Draft → Confirm → ToolGuard)

In Design v4, an agent drafts a least-privilege intent scope for a named human (`owner`), the
human confirms it in ASGP, and the runtime configures `ToolGuard` with the returned session,
signed intent token, and optional Ed25519 request signer:

```python
from asgp_sdk import (
    ASGPClient,
    DraftStatus,
    Ed25519KeyPair,
    IntentDraftRequest,
    ToolGuard,
)

# 1. Agent drafts a scope (owner must name the human user who will confirm it).
agent_client = ASGPClient("http://127.0.0.1:8000", api_key=agent_key)
draft = agent_client.create_intent_draft(
    IntentDraftRequest(
        intent="Read my emails and reply to the reviewer",
        allowed_destinations=("reviewer@example.test",),
        owner="alice",
    )
)

# 2. The human confirms the draft (POST /api/v1/intents/drafts/{id}/confirm or dashboard)
#    and passes back `session_id`, `intent_anchor_hash`, and `intent_token`.
confirmed = agent_client.get_intent_draft(draft.draft_id)
assert confirmed.status is DraftStatus.CONFIRMED and confirmed.session_id is not None

# 3. Fetch the gateway's intent public key and build the signed client + ToolGuard.
pub = agent_client.get_intent_public_key()
signed_client = ASGPClient(
    "http://127.0.0.1:8000",
    api_key=agent_key,
    signer=keys.signer(agent_id),  # Ed25519KeyPair registered with ASGP
    intent_anchor_hash=intent_anchor_hash,
    intent_token=intent_token,
)
guard = ToolGuard(signed_client, session_id=confirmed.session_id, intent_token=intent_token)
guard.require_intent(pub.public_key)  # fails closed before the model starts
```

`AsyncASGPClient` provides the exact same `create_intent_draft`, `get_intent_draft`, and
`get_intent_public_key` methods as coroutines.

## Human approval in interrupt mode

LangGraph (`ASGPMiddleware(guard, approval_mode="interrupt")`) and the OpenAI Agents SDK
(`guard_tools(..., approval_mode="interrupt")` with `resolve_asgp_approvals`) pause the run on
ESCALATE and check the ASGP approval when the run resumes:

| ASGP says | LangGraph | OpenAI Agents (`resolve_asgp_approvals`) |
|---|---|---|
| approved | the tool runs once | `approved`; the tool runs once on `Runner.run` |
| still pending | pauses again | left in `pending` |
| unreachable (outage) | pauses again | left in `pending`; call it again later |
| rejected / expired / already used | the model gets `Blocked by ASGP: APPROVAL_REJECTED` / `APPROVAL_EXPIRED` / `APPROVAL_CONSUMED` with what to do next | rejected with that same message |

The call never runs without an approval that ASGP granted and consumed for this exact action.
`ToolGuard.check_approval` reports an unreachable ASGP as status `unavailable` (reason
`ASGP_UNAVAILABLE`), separate from a final `denied`. In wait mode, `ASGPClient.wait_for_approval`
tolerates up to `max_unavailable_polls` (default 5) failed lookups in a row before it fails
closed; a refused (`4xx`) lookup ends the wait at once.
## Intent tokens: expiry and renewal

`ToolGuard` and `ASGPClient` take the intent token as a fixed string or as a *provider*: any
callable that returns the current token, called before every verification. `IntentTokenFile`
reads it from a file each time:

```python
from asgp_sdk import ASGPClient, IntentTokenFile, ToolGuard

guard = ToolGuard(
    ASGPClient("http://127.0.0.1:8000", api_key=agent_key),
    session_id=session_id,
    intent_token=IntentTokenFile("/run/asgp/intent-token"),  # or a str, or any callable
)
```

A token expires after `ASGP_INTENT_TOKEN_TTL_SECONDS` (default 3600) and goes stale when the user
changes the session's intent. ASGP then blocks every call with `INTENT_TOKEN_EXPIRED` or
`INTENT_TOKEN_STALE`. The model gets a message telling the user that the session owner must
issue a new token (`POST /api/v1/intents/sessions/{id}/token`, owner only). These blocks
(`decision.needs_new_token`) are not counted toward `max_blocks`, not cached per call ID, do not
raise session risk and do not end the session. As soon as the provider returns the new token
(for example, the owner replaced the file atomically), the next call goes through. A provider that
fails or returns nothing usable blocks the call with `INTENT_TOKEN_UNAVAILABLE` before anything is
sent. Every other token failure (forged, malformed, another session's token) is a normal block.

## Claude Agent SDK

The Claude Agent SDK adapter offers a `can_use_tool` callback and a `PreToolUse` hook to
authorize calls before execution. Enable result scanning separately:

```python
from claude_agent_sdk import ClaudeAgentOptions
from asgp_sdk.adapters.claude_agent import asgp_can_use_tool, asgp_hooks

# guard is a ToolGuard configured with an ASGPClient as content_guard.
options = ClaudeAgentOptions(
    can_use_tool=asgp_can_use_tool(guard),
    hooks=asgp_hooks(guard, scan_results=True),
)
```

`scan_results` defaults to `False` for existing integrations. When enabled, every
`PostToolUse` result is serialized to text and scanned by `guard.scan_result` in overlapping
chunks of at most 100,000 characters. A clean
result passes unchanged. A flagged MCP result is replaced with a short ASGP notice
before the model receives it. Built-in tools have tool-specific result schemas, so a
flagged result stops the run rather than risking a rejected replacement that leaves
the original visible. A missing content guard raises `ValueError` while configuring the
hook; scanner failures and unscannable results stop the run. The hook declares `on_failure="block"` so SDK
callback failures do not silently pass the result through.

As with all adapters, only tools routed through this integration are protected.

## Checking the backend before a run

`ASGPClient.check_backend()` reads `/api/v1/health` (with the usual retries) and returns the
backend's version. Call it at start-up to fail early with a clear message instead of on the
first tool call:

```python
from asgp_sdk import ASGPClient, BackendIncompatible, VerificationUnavailable

client = ASGPClient("http://127.0.0.1:8000", api_key=agent_key)
try:
    info = client.check_backend()  # BackendInfo(version="0.1.0", base_url=...)
except BackendIncompatible as error:  # not ASGP, or a version this SDK does not support
    raise SystemExit(str(error))
except VerificationUnavailable:  # unreachable after the retries
    raise SystemExit("ASGP is not running")
```

`list_tool_names()` and `register_tool(definition)` read and write the tool registry with the
same retries and errors as the other calls (the gateway uses them).

## Checking for bypass and for a usable intent before a run

An adapter protects only the calls that pass through it. Two advisory checks help you notice
when that isn't the case. They reduce the bypass risk; they don't remove it.

**`check_coverage`**, one per adapter, reads an agent's configuration and lists what ASGP does
not see:

```python
from asgp_sdk.adapters import langchain, openai_agents, claude_agent

langchain.check_coverage(agent, trusted_nodes=("agent",)).warn()  # compiled graph / create_agent
openai_agents.check_coverage(agent).warn()  # Agent and its handoffs
claude_agent.check_coverage(options).warn()  # ClaudeAgentOptions
```

- `unguarded`: tools whose calls never reach ASGP. These include tools without the ASGP
  wrapper and hosted tools. For Claude, they also include tools in `allowed_tools` when only the
  `can_use_tool` callback is set, because auto-approved tools never ask the callback.
- `unchecked`: places that may call tools without ASGP and that the check cannot see into.
  These are custom LangGraph nodes and MCP servers attached to an OpenAI agent (put
  `asgp-gateway` in front of those).

`report.ok` means nothing was found. It does not prove that there is no bypass: the check
reads configuration, not code.

**The start-of-run intent check** catches an unusable intent token before the model starts
planning, instead of one blocked call at a time:

```python
ASGPMiddleware(guard, require_intent=True, intent_public_key=public_key)  # LangChain: before_agent
guard.require_intent(public_key)  # other adapters: call it before Runner.run / query()
```

It raises `RunTerminated` with `INTENT_TOKEN_MISSING`, `INTENT_TOKEN_MALFORMED`,
`INTENT_TOKEN_INVALID_SIGNATURE` (only when the public key from `GET /intents/public-key` is
given), `INTENT_TOKEN_SESSION_MISMATCH` or `INTENT_TOKEN_EXPIRED`. It runs locally and only
reads the token. A revoked session or a changed intent is still caught by the backend on
the first call.
## Measuring what ASGP costs the agent

Every `GuardDecision` carries `client_latency_ms` (what the agent waited: signing, HTTP and
retries) and `server_latency_ms` (the backend's own pipeline time; `None` if it never
answered). Every resolved approval wait carries `ApprovalOutcome.waited_ms`. To collect them,
pass hooks; a failing hook is logged and never changes a decision:

```python
samples = []
guard = ToolGuard(
    client,
    session_id=session_id,
    on_decision=lambda decision: samples.append(decision.client_latency_ms),
    on_approval=lambda decision, outcome: print(decision.tool_name, outcome.waited_ms),
)
```

`python -m demo.bench_overhead` measures these on your machine, together with the latency the
MCP gateway adds (`evaluation/latest/OVERHEAD.md`).

## Async code: `AsyncASGPClient`

`AsyncASGPClient` has the same methods, retries and errors as `ASGPClient`, on
`httpx.AsyncClient`. `ToolGuard` has async counterparts of the calls the adapters use:
`acheck`, `acheck_approval`, `aresolve_approval` and `ascan_result`. The sync API is unchanged.

```python
async with AsyncASGPClient("http://127.0.0.1:8000", api_key=agent_key) as client:
    guard = ToolGuard(client, session_id=session_id, intent_token=token, content_guard=client)
    decision = await guard.acheck("read_email", {"limit": 1})
```

The async adapters (LangChain `awrap_tool_call`, the Claude Agent SDK hooks, the OpenAI Agents
guardrails) and the MCP gateway await the guard directly. With `AsyncASGPClient`, a tool call
holds no thread, and **cancelling the agent's task stops an approval wait before it can consume
the approval**. A sync client still works with the async adapters: its calls run in a worker
thread, as before, but then a cancelled wait keeps going in that thread.
