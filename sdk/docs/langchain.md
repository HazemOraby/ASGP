# LangChain and LangGraph

Install the SDK with the `langchain` extra. Run
`python sdk/examples/langchain_graph.py` after installing the development requirements.
The [runnable example](../examples/langchain_graph.py) sends a scripted tool call through
a real LangGraph `ToolNode` and the local ASGP backend.

- With LangChain `create_agent`, add `ASGPMiddleware(guard, scan_results=True)` to
  `middleware`. Use `require_intent=True` and `intent_public_key` if the run must check its
  token before the first model call.
- In a custom LangGraph graph, wrap each `ToolNode` with
  `asgp_wrap_tool_call(guard, scan_results=True)`. Run `guard.require_intent(public_key)`
  before invoking the graph if you require that same start check.
- On **ESCALATE**, the default `approval_mode="interrupt"` pauses the graph. Compile with a
  checkpointer and a stable `thread_id`; resume the same run with `Command(resume=True)` after
  the human resolves the action in ASGP. The resume value conveys no approval. ASGP is checked
  again, and the graph pauses again if approval is pending or unavailable.
  With `approval_mode="wait"`, the tool wrapper waits up to the guard's approval timeout.
- For asynchronous calls, use an `AsyncASGPClient` with the async middleware path.

`check_coverage(graph)` can find unwrapped tools and report custom graph nodes as unchecked.
It cannot see calls made directly inside custom nodes. With result scanning enabled and a
configured content guard, the adapter returns the scan result for the first 100,000 characters
of a text tool message. It withholds non-text tool output.
