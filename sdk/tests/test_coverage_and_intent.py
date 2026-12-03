"""ASGP-47: advisory coverage checks and the start-of-run intent check."""

import base64
import json
from pathlib import Path
from typing import Any

import pytest
from asgp_sdk import RunTerminated, ToolGuard
from asgp_sdk.adapters import claude_agent, langchain, openai_agents
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from tests_support.harness import ADMIN, AGENT, USER, InProcessClient, gateway, h

OTHER_SESSION = "00000000-0000-4000-8000-000000000099"


def confirmed_session(client) -> dict[str, Any]:
    """A real draft → human confirmation → signed intent token from the backend."""
    client.post(
        "/api/v1/tools/register", json={"name": "read_email", "category": "read"}, headers=h(ADMIN)
    ).raise_for_status()
    draft = client.post(
        "/api/v1/intents/drafts",
        json={"owner": "alice", "intent": "Read my emails"},
        headers=h(AGENT),
    ).json()
    response = client.post(
        f"/api/v1/intents/drafts/{draft['draft_id']}/confirm", json={}, headers=h(USER)
    )
    response.raise_for_status()
    return response.json()


def guard_for(client, confirmed: dict[str, Any], token: str | None = "same") -> ToolGuard:
    return ToolGuard(
        InProcessClient(client),
        session_id=confirmed["session"]["session_id"],
        intent_token=confirmed["intent_token"]["token"] if token == "same" else token,
    )


# --- check_intent -----------------------------------------------------------------------------


def test_a_real_token_is_valid_and_its_signature_verifies(tmp_path: Path) -> None:
    with gateway(tmp_path) as client:
        confirmed = confirmed_session(client)
        result = guard_for(client, confirmed).check_intent(confirmed["intent_token"]["public_key"])
    assert result.valid and result.reason_code == "INTENT_TOKEN_VALID"
    assert result.signature_checked and result.expires_at


@pytest.mark.parametrize(
    ("token", "code"),
    [
        (None, "INTENT_TOKEN_MISSING"),
        ("", "INTENT_TOKEN_MISSING"),
        ("v2.abc.def", "INTENT_TOKEN_MALFORMED"),
        ("v1.!!!.???", "INTENT_TOKEN_MALFORMED"),
    ],
)
def test_unusable_tokens_are_named(tmp_path: Path, token, code) -> None:
    with gateway(tmp_path) as client:
        result = guard_for(client, confirmed_session(client), token).check_intent()
    assert (result.valid, result.reason_code) == (False, code)
    assert result.message.startswith(f"Blocked by ASGP: {code}.")


def test_a_token_for_another_session_or_expired_or_forged_is_refused(tmp_path: Path) -> None:
    with gateway(tmp_path) as client:
        confirmed = confirmed_session(client)
        token = confirmed["intent_token"]["token"]
        real_key = confirmed["intent_token"]["public_key"]
        other = ToolGuard(InProcessClient(client), session_id=OTHER_SESSION, intent_token=token)
        guard = guard_for(client, confirmed)

    assert other.check_intent().reason_code == "INTENT_TOKEN_SESSION_MISMATCH"
    expires = guard.check_intent().expires_at
    assert guard.check_intent(now=expires + 1).reason_code == "INTENT_TOKEN_EXPIRED"

    wrong_key = base64.b64encode(
        Ed25519PrivateKey.generate()
        .public_key()
        .public_bytes(serialization.Encoding.Raw, serialization.PublicFormat.Raw)
    ).decode()
    assert guard.check_intent(wrong_key).reason_code == "INTENT_TOKEN_INVALID_SIGNATURE"

    # Changing the payload (here: a later expiry) breaks the signature.
    version, body, signature = token.split(".")
    payload = json.loads(base64.urlsafe_b64decode(body + "=" * (-len(body) % 4)))
    payload["exp"] += 3600
    forged_body = base64.urlsafe_b64encode(json.dumps(payload).encode()).rstrip(b"=").decode()
    forged = ToolGuard(
        guard.verifier,
        session_id=guard.session_id,
        intent_token=f"{version}.{forged_body}.{signature}",
    )
    assert forged.check_intent(real_key).reason_code == "INTENT_TOKEN_INVALID_SIGNATURE"
    # Without the public key only the payload is checked; the backend still verifies each call.
    assert forged.check_intent().valid


def test_require_intent_raises_with_the_reason_code(tmp_path: Path) -> None:
    with gateway(tmp_path) as client:
        guard = guard_for(client, confirmed_session(client), None)
    with pytest.raises(RunTerminated) as stopped:
        guard.require_intent()
    assert stopped.value.reason_code == "INTENT_TOKEN_MISSING"


# --- LangChain: start-of-run check ------------------------------------------------------------


def counting_model():
    from langchain_core.language_models.fake_chat_models import GenericFakeChatModel
    from langchain_core.messages import AIMessage

    class Counting(GenericFakeChatModel):
        calls: int = 0

        def _generate(self, *args, **kwargs):
            self.calls += 1
            return super()._generate(*args, **kwargs)

        def bind_tools(self, tools, **kwargs):  # the script needs no tool schemas
            return self

    return Counting(messages=iter([AIMessage(content="done")]))


def read_email_tool():
    from langchain_core.tools import tool

    @tool
    def read_email(limit: int = 1) -> str:
        """Read inbox emails."""
        return f"{limit} email(s)"

    return read_email


def test_langchain_run_without_a_usable_token_stops_before_the_model(tmp_path: Path) -> None:
    from langchain.agents import create_agent

    with gateway(tmp_path) as client:
        guard = guard_for(client, confirmed_session(client), None)
        model = counting_model()
        agent = create_agent(
            model,
            [read_email_tool()],
            middleware=[langchain.ASGPMiddleware(guard, require_intent=True)],
        )
        with pytest.raises(RunTerminated) as stopped:
            agent.invoke({"messages": [("user", "Read my emails")]})
    assert stopped.value.reason_code == "INTENT_TOKEN_MISSING"
    assert model.calls == 0  # the model never started planning


def test_langchain_run_with_a_valid_token_starts(tmp_path: Path) -> None:
    from langchain.agents import create_agent

    with gateway(tmp_path) as client:
        confirmed = confirmed_session(client)
        model = counting_model()
        middleware = langchain.ASGPMiddleware(
            guard_for(client, confirmed),
            require_intent=True,
            intent_public_key=confirmed["intent_token"]["public_key"],
        )
        agent = create_agent(model, [read_email_tool()], middleware=[middleware])
        agent.invoke({"messages": [("user", "Read my emails")]})
    assert model.calls == 1


# --- LangChain: coverage ----------------------------------------------------------------------


def any_guard() -> ToolGuard:
    return ToolGuard(object(), session_id=OTHER_SESSION)


def test_langgraph_custom_tool_node_and_unwrapped_tool_are_reported() -> None:
    from langgraph.graph import END, START, MessagesState, StateGraph
    from langgraph.prebuilt import ToolNode

    read_email = read_email_tool()

    def calls_tools_itself(state: MessagesState) -> dict:
        read_email.invoke({"limit": 1})  # a direct call: never reaches ASGP
        return {}

    graph = StateGraph(MessagesState)
    graph.add_node("custom", calls_tools_itself)
    graph.add_node("tools", ToolNode([read_email]))  # no ASGP wrapper
    graph.add_edge(START, "custom")
    graph.add_edge("custom", "tools")
    graph.add_edge("tools", END)

    report = langchain.check_coverage(graph.compile())
    assert not report.ok
    assert report.unguarded == ("read_email",)
    assert report.unchecked == ("custom",)
    assert len(report.notes) == 2


def test_langgraph_fully_guarded_graphs_are_not_reported() -> None:
    from langchain.agents import create_agent
    from langgraph.graph import END, START, MessagesState, StateGraph
    from langgraph.prebuilt import ToolNode

    guard = any_guard()
    agent = create_agent(
        counting_model(), [read_email_tool()], middleware=[langchain.ASGPMiddleware(guard)]
    )
    report = langchain.check_coverage(agent)
    assert report.ok and report.guarded == ("read_email",)

    graph = StateGraph(MessagesState)
    graph.add_node("agent", lambda state: {})
    graph.add_node(
        "tools", ToolNode([read_email_tool()], wrap_tool_call=langchain.asgp_wrap_tool_call(guard))
    )
    graph.add_edge(START, "agent")
    graph.add_edge("agent", "tools")
    graph.add_edge("tools", END)
    compiled = graph.compile()
    assert langchain.check_coverage(compiled).unchecked == ("agent",)
    assert langchain.check_coverage(compiled, trusted_nodes=("agent",)).ok


def test_create_agent_without_asgp_middleware_is_reported() -> None:
    from langchain.agents import create_agent

    report = langchain.check_coverage(create_agent(counting_model(), [read_email_tool()]))
    assert report.unguarded == ("read_email",) and not report.unchecked


# --- OpenAI Agents SDK: coverage --------------------------------------------------------------


def test_openai_agents_coverage() -> None:
    from agents import Agent, WebSearchTool, function_tool

    @function_tool
    def read_email(limit: int = 1) -> str:
        """Read inbox emails."""
        return "ok"

    @function_tool
    def send_email(to: str) -> str:
        """Send an email."""
        return "sent"

    guard = any_guard()
    helper = Agent(name="helper", tools=[send_email])
    agent = Agent(
        name="main",
        tools=[openai_agents.guard_function_tool(read_email, guard), WebSearchTool()],
        handoffs=[helper],
    )
    report = openai_agents.check_coverage(agent)
    assert report.guarded == ("read_email",)
    assert set(report.unguarded) == {"send_email", "web_search"}

    fully = Agent(name="safe", tools=openai_agents.guard_tools([read_email, send_email], guard))
    assert openai_agents.check_coverage(fully).ok


# --- Claude Agent SDK: coverage ---------------------------------------------------------------


def test_claude_agent_coverage() -> None:
    from claude_agent_sdk import ClaudeAgentOptions

    guard = any_guard()
    hooked = ClaudeAgentOptions(hooks=claude_agent.asgp_hooks(guard), allowed_tools=["Read"])
    assert claude_agent.check_coverage(hooked).ok

    callback_only = ClaudeAgentOptions(
        can_use_tool=claude_agent.asgp_can_use_tool(guard), allowed_tools=["Read", "Bash"]
    )
    report = claude_agent.check_coverage(callback_only)
    assert report.unguarded == ("Read", "Bash")  # auto-approved: can_use_tool is never asked

    bypass = ClaudeAgentOptions(
        can_use_tool=claude_agent.asgp_can_use_tool(guard), permission_mode="bypassPermissions"
    )
    assert "bypassPermissions" in claude_agent.check_coverage(bypass).unguarded[0]

    partial = ClaudeAgentOptions(hooks=claude_agent.asgp_hooks(guard, matcher="Bash"))
    assert claude_agent.check_coverage(partial).unchecked

    assert claude_agent.check_coverage(ClaudeAgentOptions()).unguarded == ("all tools",)


def test_check_intent_reads_a_token_provider(tmp_path: Path) -> None:
    from asgp_sdk import IntentTokenFile

    with gateway(tmp_path) as client:
        confirmed = confirmed_session(client)
        token_file = tmp_path / "intent-token"
        token_file.write_text(confirmed["intent_token"]["token"])
        guard = guard_for(client, confirmed, IntentTokenFile(token_file))
        assert guard.check_intent(confirmed["intent_token"]["public_key"]).valid

        token_file.unlink()  # the provider can no longer read the token
        assert guard.check_intent().reason_code == "INTENT_TOKEN_UNAVAILABLE"
