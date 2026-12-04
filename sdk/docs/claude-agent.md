# Claude Agent SDK

Install the SDK with the `claude` extra. Run `python sdk/examples/claude_agent.py` after
installing the development requirements. The [runnable example](../examples/claude_agent.py)
constructs real `ClaudeAgentOptions` and invokes the configured permission and result
callbacks locally. It does not launch Claude or use an API key from Anthropic.

Set `can_use_tool=asgp_can_use_tool(guard)` and `hooks=asgp_hooks(guard)` on the options.
Register the tool names that Claude supplies, including any MCP tool name prefixes. Use
`guard.require_intent(public_key)` before starting the run when a valid token is required.
An `AsyncASGPClient` keeps approval polling cancellable.

On **ESCALATE**, the hook or permission callback waits for the human in ASGP and denies
on timeout or rejection. The `PreToolUse` hook is important because SDK permission modes
and `allowed_tools` can skip `can_use_tool`. Use `check_coverage(options)` to find
obvious configuration gaps. Provider-side tools or calls outside the hooks are not governed.

For result scanning, set `content_guard=client` on the guard and use
`asgp_hooks(guard, scan_results=True)`. It scans serialized text in overlapping chunks of up
to 100,000 characters. A flagged MCP output can be replaced with a quarantine notice.
A flagged built-in output, unscannable result or scanner failure stops the run. This protects
against forwarding the original built-in output when replacement would break its schema.
