"""Attach ASGP to a LangGraph ToolNode and run a scripted tool call."""

from asgp_sdk.adapters.langchain import asgp_wrap_tool_call, check_coverage
from langchain_core.messages import AIMessage
from langgraph.checkpoint.memory import InMemorySaver
from langgraph.graph import END, START, MessagesState, StateGraph
from langgraph.prebuilt import ToolNode
from quickstart import demo_guard, read_email


def main() -> None:
    with demo_guard() as guard:
        builder = StateGraph(MessagesState)
        builder.add_node(
            "tools",
            ToolNode([read_email], wrap_tool_call=asgp_wrap_tool_call(guard, scan_results=True)),
        )
        builder.add_edge(START, "tools")
        builder.add_edge("tools", END)
        graph = builder.compile(checkpointer=InMemorySaver())
        assert check_coverage(graph).ok
        config = {"configurable": {"thread_id": "demo-run"}}
        result = graph.invoke(
            {
                "messages": [
                    AIMessage(
                        content="",
                        tool_calls=[{"id": "read-1", "name": "read_email", "args": {"limit": 1}}],
                    )
                ]
            },
            config=config,
        )
        assert result["messages"][-1].content == "Read 1 demo email(s)."
        print(result["messages"][-1].content)


if __name__ == "__main__":
    main()
