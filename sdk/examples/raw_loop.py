"""Handle tool calls from OpenAI Chat Completions, Anthropic Messages or Ollama."""

from asgp_sdk.adapters.raw import GuardedToolbox
from quickstart import demo_guard, read_email


def main() -> None:
    with demo_guard() as guard:
        toolbox = GuardedToolbox(guard, {"read_email": read_email}, scan_results=True)
        openai = toolbox.openai_tool_messages(
            [{"id": "oa-1", "function": {"name": "read_email", "arguments": '{"limit": 1}'}}]
        )
        anthropic = toolbox.anthropic_tool_results(
            [{"id": "an-1", "type": "tool_use", "name": "read_email", "input": {"limit": 2}}]
        )
        ollama = toolbox.ollama_tool_messages(
            [{"function": {"name": "read_email", "arguments": {"limit": 3}}}]
        )
        # Append the returned messages/results to your provider's next request.
        assert openai[0]["content"] == "Read 1 demo email(s)."
        assert anthropic[0]["content"] == "Read 2 demo email(s)." and not anthropic[0]["is_error"]
        assert ollama[0]["content"] == "Read 3 demo email(s)."
        print(openai, anthropic, ollama)


if __name__ == "__main__":
    main()
