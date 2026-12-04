"""Configure Claude Agent SDK callbacks and exercise them without an external model."""

import asyncio

from asgp_sdk.adapters.claude_agent import asgp_can_use_tool, asgp_hooks, check_coverage
from claude_agent_sdk import ClaudeAgentOptions, PermissionResultAllow, ToolPermissionContext
from quickstart import demo_guard


async def main() -> None:
    with demo_guard() as guard:
        options = ClaudeAgentOptions(
            can_use_tool=asgp_can_use_tool(guard),
            hooks=asgp_hooks(guard, scan_results=True),
        )
        assert check_coverage(options).ok
        # Claude normally calls these hooks. Exercise the configured callbacks locally.
        assert options.can_use_tool is not None and options.hooks is not None
        result = await options.can_use_tool(
            "read_email", {"limit": 1}, ToolPermissionContext(tool_use_id="read-1")
        )
        assert isinstance(result, PermissionResultAllow)
        post_tool = options.hooks["PostToolUse"][0].hooks[0]
        output = await post_tool(
            {
                "hook_event_name": "PostToolUse",
                "tool_name": "read_email",
                "tool_input": {"limit": 1},
                "tool_response": "Read 1 demo email(s).",
                "tool_use_id": "read-1",
            },
            "read-1",
            {"signal": None},
        )
        assert output == {}
        print("Tool allowed and clean result retained.")


if __name__ == "__main__":
    asyncio.run(main())
