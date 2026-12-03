# ASGP SDK adapters

## Install

From a [GitHub release](https://github.com/HazemOraby/ASGP/releases). The package is not on PyPI, and the repository is private, so `gh` must be signed in with an account that can read it:

```bash
gh release download v0.1.0 -R HazemOraby/ASGP -p "asgp_sdk-*.whl" -D asgp-wheels
pip install "asgp-wheels/asgp_sdk-0.1.0-py3-none-any.whl[langchain]"   # extras: langchain, claude, openai
```

From a checkout, for development: `pip install -e ./sdk`. The package ships `py.typed`.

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

## Checking for bypass and for a usable intent before a run

An adapter protects only the calls that pass through it. Two advisory checks help you notice
when that isn't the case. They reduce the bypass risk; they don't remove it.

**`check_coverage`**, one per adapter, reads an agent's configuration and lists what ASGP does
not see:

```python
from asgp_sdk.adapters import langchain, openai_agents, claude_agent

langchain.check_coverage(agent, trusted_nodes=("agent",)).warn()  # compiled graph / create_agent
openai_agents.check_coverage(agent).warn()                        # Agent and its handoffs
claude_agent.check_coverage(options).warn()                       # ClaudeAgentOptions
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
