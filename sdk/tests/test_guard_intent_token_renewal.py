"""ASGP-28: expired or stale intent tokens block without ending the run, and can be renewed.

The backend is the real in-process pipeline: sessions come from a confirmed draft, tokens are
signed by the backend, made stale by changing the intent and renewed through the owner-only
re-issue endpoint.
"""

import os
from datetime import UTC, datetime, timedelta
from pathlib import Path
from uuid import UUID

import httpx
import pytest
from asgp_sdk import (
    ASGPClient,
    DecisionOutcome,
    IntentTokenFile,
    IntentTokenUnavailable,
    ToolGuard,
)
from asgp_sdk.contracts import ActionRequest
from asgp_sdk.tokens import resolve_intent_token

from tests_support.harness import ADMIN, AGENT, USER, InProcessClient, gateway, h


class MutableToken:
    """A token provider whose value the test (the session owner) replaces."""

    def __init__(self, token: str) -> None:
        self.token = token

    def __call__(self) -> str:
        return self.token


def confirmed_session(client) -> tuple[str, str]:
    for tool in ({"name": "read_email", "category": "read"}, {"name": "delete_email"}):
        client.post("/api/v1/tools/register", json=tool, headers=h(ADMIN)).raise_for_status()
    draft = client.post(
        "/api/v1/intents/drafts",
        json={"owner": "alice", "intent": "Read my emails"},
        headers=h(AGENT),
    ).json()
    body = client.post(
        f"/api/v1/intents/drafts/{draft['draft_id']}/confirm",
        json={"allowed_tools": ["read_email"]},
        headers=h(USER),
    ).json()
    return body["session"]["session_id"], body["intent_token"]["token"]


def expired_token(client, session_id: str) -> str:
    services = client.app.state.services
    session = services.store.get_session(UUID(session_id))
    return services.intent_tokens.issue(session, now=datetime.now(UTC) - timedelta(days=2)).token


def reissue(client, session_id: str) -> str:
    response = client.post(f"/api/v1/intents/sessions/{session_id}/token", headers=h(USER))
    response.raise_for_status()
    return response.json()["token"]


def change_intent(client, session_id: str) -> None:
    client.put(
        f"/api/v1/sessions/{session_id}/intent",
        json={
            "intent": "Read my emails again",
            "allowed_tools": ["read_email"],
            "expected_current_version": 1,
        },
        headers=h(USER),
    ).raise_for_status()


def test_expired_token_blocks_with_guidance_without_ending_the_run(tmp_path: Path) -> None:
    with gateway(tmp_path) as client:
        session_id, _ = confirmed_session(client)
        token = MutableToken(expired_token(client, session_id))
        guard = ToolGuard(InProcessClient(client), session_id=session_id, intent_token=token)
        guard.max_blocks = 2
        blocked = [guard.check("read_email", {}, call_id=f"c{i}") for i in range(5)]
        token.token = reissue(client, session_id)  # the owner renews the token
        renewed = guard.check("read_email", {}, call_id="c-after")

    for decision in blocked:
        assert decision.outcome is DecisionOutcome.BLOCK
        assert decision.reason_codes == ("INTENT_TOKEN_EXPIRED",)
        assert decision.needs_new_token
        assert decision.message.startswith("Blocked by ASGP: INTENT_TOKEN_EXPIRED. ")
        assert "session owner must issue a new intent token" in decision.message
    assert guard.blocks == 0 and not guard.terminated  # five blocks, limit two: still running
    assert renewed.allowed


def test_stale_token_after_intent_change_is_renewed_through_a_token_file(tmp_path: Path) -> None:
    token_file = tmp_path / "intent-token"
    with gateway(tmp_path) as client:
        session_id, token = confirmed_session(client)
        token_file.write_text(token + "\n", encoding="utf-8")
        guard = ToolGuard(
            InProcessClient(client), session_id=session_id, intent_token=IntentTokenFile(token_file)
        )
        before = guard.check("read_email", {}, call_id="before")
        change_intent(client, session_id)
        stale = guard.check("read_email", {}, call_id="same-call")
        replacement = tmp_path / "intent-token.new"
        replacement.write_text(reissue(client, session_id), encoding="utf-8")
        os.replace(replacement, token_file)  # atomic replace, as documented
        retried = guard.check("read_email", {}, call_id="same-call")

    assert before.allowed
    assert stale.reason_codes == ("INTENT_TOKEN_STALE",) and stale.needs_new_token
    assert "changed this session's intent" in stale.message
    assert retried.allowed  # a token block is not cached: the same call ID is verified again
    assert guard.blocks == 0


def test_policy_blocks_still_count_and_end_the_run(tmp_path: Path) -> None:
    with gateway(tmp_path) as client:
        session_id, token = confirmed_session(client)
        guard = ToolGuard(
            InProcessClient(client), session_id=session_id, intent_token=token, max_blocks=2
        )
        first = guard.check("delete_email", {"message_id": "1"})
        second = guard.check("delete_email", {"message_id": "2"})

    assert (
        not first.needs_new_token and first.message == f"Blocked by ASGP: {first.reason_codes[0]}"
    )
    assert second.outcome is DecisionOutcome.BLOCK
    assert guard.blocks == 2 and guard.terminated


class CountingVerifier:
    def __init__(self) -> None:
        self.calls = 0

    def verify(self, request: ActionRequest):  # pragma: no cover - must never be reached
        self.calls += 1
        raise AssertionError("nothing may be sent without a token")


@pytest.mark.parametrize("content", [None, "", "  \n"])
def test_unreadable_token_file_blocks_before_anything_is_sent(tmp_path: Path, content) -> None:
    token_file = tmp_path / "token"
    if content is not None:
        token_file.write_text(content, encoding="utf-8")
    verifier = CountingVerifier()
    guard = ToolGuard(
        verifier,
        session_id="00000000-0000-0000-0000-000000000001",
        intent_token=IntentTokenFile(token_file),
        max_blocks=1,
    )
    decisions = [guard.check("read_email", {}, call_id="x") for _ in range(3)]

    assert verifier.calls == 0
    for decision in decisions:
        assert decision.reason_codes == ("INTENT_TOKEN_UNAVAILABLE",)
        assert decision.needs_new_token and "could not be read" in decision.message
    assert guard.blocks == 0 and not guard.terminated


def test_a_failing_provider_fails_closed() -> None:
    def broken() -> str:
        raise KeyError("vault offline")

    with pytest.raises(IntentTokenUnavailable, match="vault offline"):
        resolve_intent_token(broken)
    with pytest.raises(IntentTokenUnavailable):
        resolve_intent_token(lambda: 42)  # type: ignore[arg-type, return-value]
    assert resolve_intent_token(None) is None and resolve_intent_token("") is None
    guard = ToolGuard(CountingVerifier(), session_id=UUID(int=1), intent_token=broken)
    assert guard.check("read_email", {}).reason_codes == ("INTENT_TOKEN_UNAVAILABLE",)


def test_asgp_client_sends_the_providers_current_token_on_every_verify() -> None:
    seen: list[str | None] = []

    def handler(request: httpx.Request) -> httpx.Response:
        import json

        body = json.loads(request.content)
        seen.append(body.get("intent_token"))
        return httpx.Response(
            200,
            json={
                "action_id": body["action_id"],
                "outcome": "ALLOW",
                "reason_codes": ["POLICY_ALLOW"],
            },
        )

    token = MutableToken("v1.first.sig")
    client = ASGPClient(
        "http://asgp.test",
        intent_token=token,
        http_client=httpx.Client(transport=httpx.MockTransport(handler)),
    )
    request = {"session_id": str(UUID(int=1)), "tool_name": "read_email", "parameters": {}}
    client.verify(ActionRequest.model_validate(request))
    token.token = "v1.second.sig"
    client.verify(ActionRequest.model_validate(request))
    client.verify(ActionRequest.model_validate({**request, "intent_token": "v1.explicit.sig"}))

    assert seen == ["v1.first.sig", "v1.second.sig", "v1.explicit.sig"]
