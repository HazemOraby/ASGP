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
