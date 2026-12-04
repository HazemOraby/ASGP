"""Run an OpenAI Agents SDK function tool with a scripted model and no network."""

import asyncio

from agents import Agent, RunConfig, Runner, function_tool
from agents.items import ModelResponse
from agents.models.interface import Model
from agents.usage import Usage
from asgp_sdk.adapters.openai_agents import check_coverage, guard_tools
from openai.types.responses import (
    ResponseFunctionToolCall,
    ResponseOutputMessage,
    ResponseOutputText,
)
from quickstart import demo_guard, read_email


class ScriptedModel(Model):
    async def get_response(self, system_instructions, input, *args, **kwargs):
        if not isinstance(input, list) or not any(
            isinstance(item, dict) and item.get("type") == "function_call_output" for item in input
        ):
            output = ResponseFunctionToolCall(
                id="fc_read",
                call_id="call_read",
                name="read_email",
                arguments='{"limit":1}',
                type="function_call",
                status="completed",
            )
        else:
            result = next(
                item
                for item in input
                if isinstance(item, dict) and item.get("type") == "function_call_output"
            )
            assert result["output"] == "Read 1 demo email(s)."
            output = ResponseOutputMessage(
                id="msg_demo",
                role="assistant",
                status="completed",
                type="message",
                content=[ResponseOutputText(text="Done.", type="output_text", annotations=[])],
            )
        return ModelResponse(output=[output], usage=Usage(), response_id=None)

    async def stream_response(self, *args, **kwargs):
        raise NotImplementedError("This example uses a non-streaming run")


async def main() -> None:
    with demo_guard() as guard:
        agent = Agent(
            name="Demo inbox",
            model=ScriptedModel(),
            tools=guard_tools([function_tool(read_email)], guard, scan_results=True),
        )
        assert check_coverage(agent).ok
        result = await Runner.run(
            agent, "Read my inbox", run_config=RunConfig(tracing_disabled=True)
        )
        assert result.final_output == "Done."
        print(result.final_output)


if __name__ == "__main__":
    asyncio.run(main())
