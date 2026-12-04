# Raw OpenAI, Anthropic and Ollama tool loops

The raw adapter needs no SDK extra. Run `python sdk/examples/raw_loop.py` after installing
the development requirements. The [runnable example](../examples/raw_loop.py) processes
scripted calls in all three formats through the local backend, without sending a model request.

Create `GuardedToolbox(guard, tools, scan_results=True)` with a mapping from registered names
to Python callables. Replace your direct tool dispatch with the matching helper.

| Input from the model | Convert with | Output to send back |
| --- | --- | --- |
| OpenAI Chat Completions `message.tool_calls` | `openai_tool_messages` | Tool messages with `tool_call_id`. |
| Anthropic Messages response `content` | `anthropic_tool_results` | `tool_result` blocks to include in the next user message. |
| Ollama chat `message.tool_calls` | `ollama_tool_messages` | Tool messages with `tool_name`. |

Keep the model's original message and attach the tool results according to its protocol.
For a custom format, dispatch with `toolbox.call(name, arguments, call_id=...)` and use
its content and error flag. Use distinct call IDs across a run. If the same Ollama
loop receives calls without IDs on multiple turns, assign a unique `id` per call
before passing them to the helper so fallback IDs do not collide.

On **ESCALATE**, `GuardedToolbox` waits up to the guard's timeout and runs the tool only after
ASGP consumes approval. It is synchronous and protects calls routed through this dispatcher.
Provider-hosted tools, other execution paths and Responses API items are not handled by
these format helpers.

With result scanning enabled and a configured content guard, the toolbox returns the scan
result for the first 100,000 characters of each text or serialized tool result.
