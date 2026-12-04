# OpenAI Agents SDK

Install the SDK with the `openai` extra. Run `python sdk/examples/openai_function_tool.py`
after installing the development requirements. The [runnable example](../examples/openai_function_tool.py)
passes a guarded Python function to an actual `Runner` and uses a scripted model with tracing
disabled. It sends nothing to OpenAI.

Construct function tools with `function_tool` and pass the list returned by
`guard_tools(tools, guard, scan_results=True)` to `Agent`. The adapter checks arguments
before execution and scans the result before returning it to the model. The guardrails use
async methods, so prefer an `AsyncASGPClient` in an async app.

The output guardrail scans up to the first 100,000 characters of the text or serialized result.
If that prefix is clean, the SDK can forward the original output, including the unscanned tail.
Keep results within that limit or scan and withhold unsafe large outputs in your own tool.

- **ESCALATE in wait mode** (the default): the guardrail waits for a human decision in ASGP.
  A refusal or timeout returns a blocked tool result.
- **ESCALATE in interrupt mode**: use `approval_mode="interrupt"` (requires
  `openai-agents>=0.8.0`). When the run returns interruptions, save `result.to_state()`.
  After the human decides in ASGP, await `resolve_asgp_approvals(state, guard)` with the
  same guard, then resume the settled state with `Runner.run`. Unavailable and still-pending
  decisions remain paused. An SDK-only approval cannot replace the ASGP approval.

Tool guardrails cover wrapped function tools. Hosted tools are not covered, and direct MCP
server calls are outside the wrapper. Use `check_coverage(agent)` to spot unguarded tools
and unchecked MCP servers, including across handoffs.
