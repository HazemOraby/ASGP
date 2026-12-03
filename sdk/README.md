# ASGP SDK adapters

## Install

From a [GitHub release](https://github.com/HazemOraby/ASGP/releases). The package is not on PyPI, and the repository is private, so `gh` must be signed in with an account that can read it:

```bash
gh release download v0.1.0 -R HazemOraby/ASGP -p "asgp_sdk-*.whl" -D asgp-wheels
pip install "asgp-wheels/asgp_sdk-0.1.0-py3-none-any.whl[langchain]"   # extras: langchain, claude, openai
```

From a checkout, for development: `pip install -e ./sdk`. The package ships `py.typed`.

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
