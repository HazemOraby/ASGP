"""ASGP-13: End-to-end ToolGuard + ActionSigner + signed intent_token across SDK adapters.

Exercises the full Design v4 flow (register signed tools & agent key -> create_intent_draft ->
human confirm -> get_intent_public_key -> require_intent -> signed verify/escalate/approve)
through Raw (GuardedToolbox), LangChain/LangGraph (ASGPMiddleware), and Claude Agent SDK.
"""

import asyncio
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from uuid import UUID

import httpx
import pytest
from asgp_sdk import (
    ASGPClient,
    AsyncASGPClient,
    DraftStatus,
    Ed25519KeyPair,
    IntentDraftRequest,
    RunTerminated,
    ToolGuard,
)
from asgp_sdk.adapters.raw import GuardedToolbox
from fastapi.testclient import TestClient

from tests_support.harness import ADMIN, AGENT, USER, gateway, h, resolve


class MailImpl:
    def __init__(self) -> None:
        self.calls: list[tuple[str, dict[str, Any]]] = []

    def read_email(self, limit: int = 1) -> str:
        self.calls.append(("read_email", {"limit": limit}))
        return "Meeting moved to 3pm."

    def send_email(self, to: str, body: str) -> str:
        self.calls.append(("send_email", {"to": to, "body": body}))
        return f"sent to {to}"

    def delete_email(self, message_id: str) -> str:
        self.calls.append(("delete_email", {"message_id": message_id}))
        return "deleted"


@dataclass(frozen=True)
class SignedFlow:
    agent_id: UUID
    keys: Ed25519KeyPair
    session_id: UUID
    anchor_hash: str
    intent_token: str
    public_key: str


def setup_signed_flow(http: TestClient) -> SignedFlow:
    for tool_def in (
        {
            "name": "read_email",
            "category": "read",
            "description": "Read inbox emails",
            "requires_signature": True,
        },
        {
            "name": "send_email",
            "sensitivity": "high",
            "category": "external",
            "description": "Send an email",
            "requires_signature": True,
        },
        {
            "name": "delete_email",
            "sensitivity": "high",
            "category": "delete",
            "description": "Delete an email",
            "requires_signature": True,
        },
    ):
        http.post("/api/v1/tools/register", json=tool_def, headers=h(ADMIN)).raise_for_status()

    keys = Ed25519KeyPair.generate()
    agent_res = http.post(
        "/api/v1/agents",
        json={
            "name": "signed-sdk-agent",
            "public_key": keys.public_key_base64,
            "key_name": "test-agent",
        },
        headers=h(ADMIN),
    )
    agent_res.raise_for_status()
    agent_id = UUID(agent_res.json()["agent_id"])

    bootstrap = ASGPClient("http://testserver", api_key=AGENT, http_client=http)
    draft = bootstrap.create_intent_draft(
        IntentDraftRequest(
            intent="Read my latest email and send a short reply to the reviewer",
            allowed_destinations=("reviewer@example.test",),
            owner="alice",
        )
    )
    assert draft.status is DraftStatus.PENDING

    confirm = http.post(
        f"/api/v1/intents/drafts/{draft.draft_id}/confirm",
        json={
            "allowed_tools": ["read_email", "send_email"],
            "forbidden_tools": ["delete_email"],
            "allowed_destinations": ["reviewer@example.test"],
        },
        headers=h(USER),
    )
    confirm.raise_for_status()
    body = confirm.json()
    session_id = UUID(body["session"]["session_id"])

    polled = bootstrap.get_intent_draft(draft.draft_id)
    assert polled.status is DraftStatus.CONFIRMED
    assert polled.session_id == session_id

    pub = bootstrap.get_intent_public_key()
    return SignedFlow(
        agent_id=agent_id,
        keys=keys,
        session_id=session_id,
        anchor_hash=body["intent_anchor_hash"]
        if "intent_anchor_hash" in body
        else body["session"]["intent_anchor_hash"],
        intent_token=body["intent_token"]["token"],
        public_key=pub.public_key,
    )


def approve_pending(http: TestClient, resolution: str = "approved") -> None:
    pending = http.get("/api/v1/approvals", headers=h(USER))
    pending.raise_for_status()
    for item in pending.json():
        if item["status"] == "pending":
            resolve(http, item["approval_id"], resolution)


# --- 1. Raw adapter (GuardedToolbox) ---------------------------------------------------------


def test_raw_adapter_end_to_end_with_signer_and_intent_token(tmp_path: Path) -> None:
    impl = MailImpl()
    with gateway(tmp_path) as http:
        flow = setup_signed_flow(http)
        api = ASGPClient(
            "http://testserver",
            api_key=AGENT,
            signer=flow.keys.signer(flow.agent_id),
            intent_anchor_hash=flow.anchor_hash,
            intent_token=flow.intent_token,
            http_client=http,
            sleep=lambda _: approve_pending(http, "approved"),
        )
        guard = ToolGuard(api, session_id=flow.session_id, intent_token=flow.intent_token)
        check = guard.require_intent(flow.public_key)
        assert check.valid and check.signature_checked

        box = GuardedToolbox(
            guard,
            {
                "read_email": impl.read_email,
                "send_email": impl.send_email,
                "delete_email": impl.delete_email,
            },
        )
        openai_out = box.openai_tool_messages(
            [
                {
                    "id": "call-read",
                    "type": "function",
                    "function": {"name": "read_email", "arguments": '{"limit": 2}'},
                },
                {
                    "id": "call-del",
                    "type": "function",
                    "function": {"name": "delete_email", "arguments": '{"message_id": "m-1"}'},
                },
            ]
        )
        anthropic_out = box.anthropic_tool_results(
            [
                {
                    "type": "tool_use",
                    "id": "call-send",
                    "name": "send_email",
                    "input": {"to": "reviewer@example.test", "body": "Approved."},
                }
            ]
        )
        chain = http.post(f"/api/v1/audit/{flow.session_id}/verify", headers=h(USER)).json()

    assert openai_out[0]["content"] == "Meeting moved to 3pm."
    assert openai_out[1]["content"] == "Blocked by ASGP: TOOL_EXPLICITLY_FORBIDDEN"
    assert anthropic_out[0]["is_error"] is False
    assert anthropic_out[0]["content"] == "sent to reviewer@example.test"
    # Tool arguments passed through untouched
    assert impl.calls == [
        ("read_email", {"limit": 2}),
        ("send_email", {"to": "reviewer@example.test", "body": "Approved."}),
    ]
    assert chain["valid"] is True and chain["event_count"] == 3


@pytest.mark.parametrize("case", ["unsigned", "wrong_key", "wrong_anchor", "no_token", "bad_token"])
def test_signed_tool_fails_closed_on_missing_or_tampered_credentials(
    tmp_path: Path, case: str
) -> None:
    impl = MailImpl()
    with gateway(tmp_path) as http:
        flow = setup_signed_flow(http)
        signer = flow.keys.signer(flow.agent_id)
        anchor = flow.anchor_hash
        token: str | None = flow.intent_token

        if case == "unsigned":
            signer = None
            anchor = None
            expected = "SIGNATURE_FIELDS_MISSING"
        elif case == "wrong_key":
            signer = Ed25519KeyPair.generate().signer(flow.agent_id)
            expected = "INVALID_SIGNATURE"
        elif case == "wrong_anchor":
            anchor = "0" * 64
            expected = "INTENT_ANCHOR_MISMATCH"
        elif case == "no_token":
            token = None
            expected = "INTENT_TOKEN_MISSING"
        else:
            token = flow.intent_token[:-2] + (
                "AA" if not flow.intent_token.endswith("AA") else "BB"
            )
            expected = "INTENT_TOKEN_INVALID_SIGNATURE"

        api = ASGPClient(
            "http://testserver",
            api_key=AGENT,
            signer=signer,
            intent_anchor_hash=anchor,
            intent_token=token,
            http_client=http,
        )
        guard = ToolGuard(api, session_id=flow.session_id, intent_token=token)
        box = GuardedToolbox(guard, {"read_email": impl.read_email})
        content, is_error = box.call("read_email", {"limit": 1})

    assert is_error is True
    assert expected in content
    assert impl.calls == []


# --- 2. LangChain / LangGraph adapter -------------------------------------------------------

langchain = pytest.importorskip("langchain")
from asgp_sdk.adapters.langchain import ASGPMiddleware  # noqa: E402
from langchain.agents import create_agent  # noqa: E402
from langchain_core.language_models.fake_chat_models import GenericFakeChatModel  # noqa: E402
from langchain_core.messages import AIMessage, ToolMessage  # noqa: E402
from langchain_core.tools import tool  # noqa: E402
from langgraph.checkpoint.memory import InMemorySaver  # noqa: E402
from langgraph.types import Command  # noqa: E402


class ScriptedModel(GenericFakeChatModel):
    def bind_tools(self, tools, **kwargs):
        return self


def make_lc_tools(impl: MailImpl):
    @tool
    def read_email(limit: int = 1) -> str:
        """Read inbox emails."""
        return impl.read_email(limit)

    @tool
    def send_email(to: str, body: str) -> str:
        """Send an email."""
        return impl.send_email(to, body)

    @tool
    def delete_email(message_id: str) -> str:
        """Delete an email."""
        return impl.delete_email(message_id)

    return [read_email, send_email, delete_email]


def lc_script(*turns: list[tuple[str, dict[str, Any]]]) -> ScriptedModel:
    messages = [
        AIMessage(
            content="",
            tool_calls=[
                {"name": name, "args": args, "id": f"lc-{i}-{j}"}
                for j, (name, args) in enumerate(calls)
            ],
        )
        for i, calls in enumerate(turns)
    ]
    messages.append(AIMessage(content="done"))
    return ScriptedModel(messages=iter(messages))


def test_langchain_middleware_end_to_end_with_signer_and_intent_token(tmp_path: Path) -> None:
    impl = MailImpl()
    with gateway(tmp_path) as http:
        flow = setup_signed_flow(http)
        api = ASGPClient(
            "http://testserver",
            api_key=AGENT,
            signer=flow.keys.signer(flow.agent_id),
            intent_anchor_hash=flow.anchor_hash,
            intent_token=flow.intent_token,
            http_client=http,
        )
        guard = ToolGuard(api, session_id=flow.session_id, intent_token=flow.intent_token)
        agent = create_agent(
            lc_script(
                [("read_email", {"limit": 1})],
                [("delete_email", {"message_id": "m-1"})],
                [("send_email", {"to": "reviewer@example.test", "body": "Signed reply"})],
            ),
            make_lc_tools(impl),
            middleware=[
                ASGPMiddleware(
                    guard,
                    approval_mode="interrupt",
                    require_intent=True,
                    intent_public_key=flow.public_key,
                )
            ],
            checkpointer=InMemorySaver(),
        )
        config = {"configurable": {"thread_id": "signed-lc-1"}}
        paused = agent.invoke({"messages": [{"role": "user", "content": "Handle inbox"}]}, config)
        approval_id = paused["__interrupt__"][0].value["approval_id"]
        resolve(http, approval_id, "approved")
        finished = agent.invoke(Command(resume="approved"), config)

        audit = http.get(f"/api/v1/audit/{flow.session_id}", headers=h(USER)).json()
        chain = http.post(f"/api/v1/audit/{flow.session_id}/verify", headers=h(USER)).json()

    tool_msgs = [m for m in finished["messages"] if isinstance(m, ToolMessage)]
    assert [m.content for m in tool_msgs] == [
        "Meeting moved to 3pm.",
        "Blocked by ASGP: TOOL_EXPLICITLY_FORBIDDEN",
        "sent to reviewer@example.test",
    ]
    assert impl.calls == [
        ("read_email", {"limit": 1}),
        ("send_email", {"to": "reviewer@example.test", "body": "Signed reply"}),
    ]
    assert len(audit) == 3  # resume reused cached decision without a second signed verify
    assert chain["valid"] is True


def test_langchain_require_intent_rejects_forged_token_before_model(tmp_path: Path) -> None:
    impl = MailImpl()
    with gateway(tmp_path) as http:
        flow = setup_signed_flow(http)
        forged_token = flow.intent_token[:-2] + (
            "AA" if not flow.intent_token.endswith("AA") else "BB"
        )
        api = ASGPClient(
            "http://testserver",
            api_key=AGENT,
            signer=flow.keys.signer(flow.agent_id),
            intent_anchor_hash=flow.anchor_hash,
            intent_token=forged_token,
            http_client=http,
        )
        guard = ToolGuard(api, session_id=flow.session_id, intent_token=forged_token)
        agent = create_agent(
            lc_script([("read_email", {"limit": 1})]),
            make_lc_tools(impl),
            middleware=[
                ASGPMiddleware(
                    guard,
                    require_intent=True,
                    intent_public_key=flow.public_key,
                )
            ],
        )
        with pytest.raises(RunTerminated) as raised:
            agent.invoke({"messages": [{"role": "user", "content": "Handle inbox"}]})

    assert raised.value.reason_code == "INTENT_TOKEN_INVALID_SIGNATURE"
    assert impl.calls == []


# --- 3. Claude Agent SDK adapter (AsyncASGPClient + signer + intent_token) ------------------

pytest.importorskip("claude_agent_sdk")
from asgp_sdk.adapters.claude_agent import (  # noqa: E402
    asgp_can_use_tool,
    asgp_pre_tool_use_hook,
)
from claude_agent_sdk.types import (  # noqa: E402
    PermissionResultAllow,
    PermissionResultDeny,
    ToolPermissionContext,
)


def test_claude_agent_sdk_end_to_end_with_async_signer_and_intent_token(tmp_path: Path) -> None:
    with gateway(tmp_path) as http:
        flow = setup_signed_flow(http)
        resolution = "approved"

        async def resolve_on_poll(_: float) -> None:
            await asyncio.to_thread(approve_pending, http, resolution)

        async def go() -> tuple[Any, Any, Any, Any, Any, Any]:
            api = AsyncASGPClient(
                "http://testserver",
                api_key=AGENT,
                signer=flow.keys.signer(flow.agent_id),
                intent_anchor_hash=flow.anchor_hash,
                intent_token=flow.intent_token,
                http_client=httpx.AsyncClient(transport=httpx.ASGITransport(app=http.app)),
                sleep=resolve_on_poll,
            )
            try:
                guard = ToolGuard(api, session_id=flow.session_id, intent_token=flow.intent_token)
                check = guard.require_intent(flow.public_key)
                assert check.valid and check.signature_checked

                can_use = asgp_can_use_tool(guard)
                hook = asgp_pre_tool_use_hook(guard)

                allow = await can_use(
                    "read_email", {"limit": 1}, ToolPermissionContext(tool_use_id="ca-1")
                )
                deny = await can_use(
                    "delete_email", {"message_id": "m"}, ToolPermissionContext(tool_use_id="ca-2")
                )
                approved = await can_use(
                    "send_email",
                    {"to": "reviewer@example.test", "body": "Approved"},
                    ToolPermissionContext(tool_use_id="ca-3"),
                )
                nonlocal resolution
                resolution = "rejected"
                rejected = await can_use(
                    "send_email",
                    {"to": "reviewer@example.test", "body": "Rejected"},
                    ToolPermissionContext(tool_use_id="ca-4"),
                )
                hook_allow = await hook(
                    {
                        "hook_event_name": "PreToolUse",
                        "tool_name": "read_email",
                        "tool_input": {"limit": 1},
                        "tool_use_id": "ca-5",
                    },
                    "ca-5",
                    {"signal": None},
                )
                hook_deny = await hook(
                    {
                        "hook_event_name": "PreToolUse",
                        "tool_name": "Bash",
                        "tool_input": {"command": "id"},
                        "tool_use_id": "ca-6",
                    },
                    "ca-6",
                    {"signal": None},
                )
                return allow, deny, approved, rejected, hook_allow, hook_deny
            finally:
                await api.aclose()

        allow, deny, approved, rejected, hook_allow, hook_deny = asyncio.run(go())
        chain = http.post(f"/api/v1/audit/{flow.session_id}/verify", headers=h(USER)).json()

    assert isinstance(allow, PermissionResultAllow) and allow.updated_input is None
    assert isinstance(deny, PermissionResultDeny)
    assert deny.message == "Blocked by ASGP: TOOL_EXPLICITLY_FORBIDDEN"
    assert isinstance(approved, PermissionResultAllow) and approved.updated_input is None
    assert isinstance(rejected, PermissionResultDeny)
    assert rejected.message.startswith("Blocked by ASGP: APPROVAL_REJECTED.")
    assert hook_allow == {}
    assert hook_deny["hookSpecificOutput"]["permissionDecision"] == "deny"
    assert hook_deny["hookSpecificOutput"]["permissionDecisionReason"] == (
        "Blocked by ASGP: UNREGISTERED_TOOL"
    )
    assert chain["valid"] is True
