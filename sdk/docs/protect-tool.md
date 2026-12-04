# Wrap a Python function with protect_tool

Run `python sdk/examples/protect_tool.py` after installing the development requirements.
The [runnable example](../examples/protect_tool.py) decorates a Python function and supplies a
shared `ToolGuard` configured with a real session, intent token and request signer.

Use `protect_tool(session_id=..., verifier=..., guard=...)` on each function you expose.
By default the tool name is the Python function name. Pass `name` to match a different
ASGP registry name. Share the guard across the tools in one run so limits apply consistently.
The decorator supports synchronous and coroutine functions. Arguments need to be JSON
serializable for the verification request.

On **ESCALATE**, the wrapper waits for ASGP approval up to the guard's timeout. If approval
cannot be obtained or the arguments change while waiting, it raises `ApprovalRequired`.
Handle `ActionBlocked`, `VerificationUnavailable` and `RunTerminated` without calling the
unwrapped function as a fallback.

This wrapper verifies execution and returns the function's output. To scan external text
before sending it to a model, use `guard_content` or a configured guard's scanning method.
Direct calls that do not pass through the decorator are outside the guard.
