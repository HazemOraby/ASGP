"""ASGP-13: Intent-draft & public-key helpers on ASGPClient and AsyncASGPClient."""

import asyncio
import base64
import json
from pathlib import Path
from typing import Any
from uuid import UUID, uuid4

import httpx
import pytest
from app.main import create_app
from asgp_sdk import (
    ASGPClient,
    AsyncASGPClient,
    DraftStatus,
    Ed25519KeyPair,
    IntentDraftRequest,
    IntentDraftResult,
    IntentPublicKeyResult,
    RateLimited,
    RequestRejected,
    ToolGuard,
    VerificationUnavailable,
)
from fastapi.testclient import TestClient
from pydantic import ValidationError

from tests_support.harness import ADMIN, AGENT, USER, h

SAMPLE_DRAFT_ID = uuid4()


def sample_draft_payload(**overrides: object) -> dict[str, object]:
    body: dict[str, object] = {
        "draft_id": str(SAMPLE_DRAFT_ID),
        "intent": "Read my emails",
        "status": "pending",
        "allowed_tools": ["read_email"],
        "forbidden_tools": [],
        "approval_required_tools": [],
        "allowed_paths": [],
        "allowed_destinations": [],
        "items": [
            {
                "tool": "read_email",
                "included": True,
                "requires_approval": False,
                "reason": "Matches user intent",
            }
        ],
        "summary": "Allow read_email",
        "drafted_by": "rules",
        "created_by": "test-agent",
        "owner": "alice",
        "created_at": "2026-12-04T00:00:00Z",
        "expires_at": "2026-12-04T01:00:00Z",
        "session_id": None,
        "resolved_by": None,
        "resolved_at": None,
    }
    return body | overrides


class ScriptedResponses:
    def __init__(self, *steps: httpx.Response | Exception) -> None:
        self.steps = list(steps)
        self.requests: list[tuple[str, str, str | None, bytes]] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(
            (
                request.method,
                request.url.path,
                request.headers.get("X-ASGP-Key"),
                request.content,
            )
        )
        step = self.steps.pop(0) if len(self.steps) > 1 else self.steps[0]
        if isinstance(step, Exception):
            raise step
        return step


def sync_client(handler: ScriptedResponses) -> ASGPClient:
    return ASGPClient(
        "http://asgp.test",
        api_key="agent-key",
        max_retries=2,
        http_client=httpx.Client(transport=httpx.MockTransport(handler)),
        sleep=lambda _: None,
    )


def async_client(handler: ScriptedResponses) -> AsyncASGPClient:
    async def no_sleep(_: float) -> None:
        return None

    return AsyncASGPClient(
        "http://asgp.test",
        api_key="agent-key",
        max_retries=2,
        http_client=httpx.AsyncClient(transport=httpx.MockTransport(handler)),
        sleep=no_sleep,
    )


# --- Contracts ------------------------------------------------------------------------------


def test_intent_contracts_validate_strictly_and_fail_closed() -> None:
    req = IntentDraftRequest(intent="Read emails", owner="alice")
    assert req.model_dump(mode="json", exclude_none=True) == {
        "intent": "Read emails",
        "allowed_paths": [],
        "allowed_destinations": [],
        "owner": "alice",
    }

    with pytest.raises(ValidationError):
        IntentDraftRequest(intent="hi")  # min_length=3
    with pytest.raises(ValidationError):
        IntentDraftRequest(intent="Read emails", extra_field="forbidden")  # type: ignore[call-arg]

    parsed = IntentDraftResult.model_validate(
        sample_draft_payload(future_gateway_field="ignored-safely")
    )
    assert parsed.draft_id == SAMPLE_DRAFT_ID
    assert parsed.status is DraftStatus.PENDING
    assert parsed.items[0].tool == "read_email"

    valid_key = Ed25519KeyPair.generate().public_key_base64
    key_result = IntentPublicKeyResult(algorithm="Ed25519", public_key=valid_key)
    assert key_result.public_key == valid_key

    with pytest.raises(ValidationError):
        IntentPublicKeyResult(algorithm="RSA", public_key=valid_key)
    with pytest.raises(ValidationError):
        IntentPublicKeyResult(algorithm="Ed25519", public_key="not-valid-base64!")
    with pytest.raises(ValidationError):
        IntentPublicKeyResult(
            algorithm="Ed25519",
            public_key=base64.b64encode(b"too-short-key").decode("ascii"),
        )


# --- Sync / Async client parity on MockTransport --------------------------------------------


def test_create_intent_draft_sync_and_async_parity() -> None:
    req = IntentDraftRequest(
        intent="Read my emails",
        candidate_tools=("read_email",),
        allowed_destinations=("reviewer@example.test",),
        owner="alice",
    )
    ok_body = sample_draft_payload()
    sync_handler = ScriptedResponses(
        httpx.Response(503),
        httpx.Response(429, headers={"Retry-After": "0"}),
        httpx.Response(201, json=ok_body),
    )
    async_handler = ScriptedResponses(
        httpx.Response(503),
        httpx.Response(429, headers={"Retry-After": "0"}),
        httpx.Response(201, json=ok_body),
    )

    sync_res = sync_client(sync_handler).create_intent_draft(req)

    async def run_async() -> IntentDraftResult:
        client = async_client(async_handler)
        try:
            return await client.create_intent_draft(req)
        finally:
            await client.aclose()

    async_res = asyncio.run(run_async())

    assert sync_res == async_res
    assert sync_res.draft_id == SAMPLE_DRAFT_ID
    assert len(sync_handler.requests) == 3
    assert len(async_handler.requests) == 3
    method, path, key, raw_body = sync_handler.requests[0]
    assert (method, path, key) == ("POST", "/api/v1/intents/drafts", "agent-key")
    assert json.loads(raw_body) == {
        "intent": "Read my emails",
        "candidate_tools": ["read_email"],
        "allowed_paths": [],
        "allowed_destinations": ["reviewer@example.test"],
        "owner": "alice",
    }


@pytest.mark.parametrize(
    ("step_factory", "expected_error", "status_code"),
    [
        (lambda: httpx.Response(422, json={"detail": "owner required"}), RequestRejected, 422),
        (lambda: httpx.Response(401, json={"detail": "unauthorized"}), RequestRejected, 401),
        (lambda: httpx.Response(429, json={"detail": "slow down"}), RateLimited, 429),
        (lambda: httpx.Response(503, json={"detail": "down"}), VerificationUnavailable, 503),
        (lambda: httpx.ReadTimeout("timed out"), VerificationUnavailable, None),
        (lambda: httpx.Response(201, text="not-json"), VerificationUnavailable, 201),
        (lambda: httpx.Response(201, json={"unexpected": "shape"}), VerificationUnavailable, 201),
    ],
)
def test_intent_draft_helpers_fail_closed_sync_and_async(
    step_factory: Any,
    expected_error: type[Exception],
    status_code: int | None,
) -> None:
    req = IntentDraftRequest(intent="Read my emails", owner="alice")

    def make_steps() -> list[httpx.Response | Exception]:
        if status_code in {429, 503}:
            return [step_factory(), step_factory(), step_factory()]
        return [step_factory()]

    s_handler = ScriptedResponses(*make_steps())
    a_handler = ScriptedResponses(*make_steps())
    s_client = sync_client(s_handler)

    with pytest.raises(expected_error):
        s_client.create_intent_draft(req)

    async def run_async() -> None:
        client = async_client(a_handler)
        try:
            await client.create_intent_draft(req)
        finally:
            await client.aclose()

    with pytest.raises(expected_error):
        asyncio.run(run_async())

    if status_code in {401, 422}:
        assert len(s_handler.requests) == 1  # 4xx is never retried
        assert len(a_handler.requests) == 1


def test_get_intent_draft_validates_uuid_before_sending_and_handles_errors() -> None:
    s_handler = ScriptedResponses(httpx.Response(404, json={"detail": "Draft not found"}))
    a_handler = ScriptedResponses(httpx.Response(404, json={"detail": "Draft not found"}))

    for bad_id in ("../sessions", "not-a-uuid", ""):
        with pytest.raises(ValueError):
            sync_client(s_handler).get_intent_draft(bad_id)

        async def run_bad(value: str = bad_id) -> None:
            client = async_client(a_handler)
            try:
                await client.get_intent_draft(value)
            finally:
                await client.aclose()

        with pytest.raises(ValueError):
            asyncio.run(run_bad())

    assert s_handler.requests == []
    assert a_handler.requests == []

    with pytest.raises(RequestRejected) as exc_info:
        sync_client(s_handler).get_intent_draft(SAMPLE_DRAFT_ID)
    assert exc_info.value.status_code == 404
    assert s_handler.requests[0][:2] == ("GET", f"/api/v1/intents/drafts/{SAMPLE_DRAFT_ID}")


def test_get_intent_public_key_sync_and_async_fail_closed() -> None:
    valid_key = Ed25519KeyPair.generate().public_key_base64
    s_handler = ScriptedResponses(
        httpx.Response(503),
        httpx.Response(200, json={"algorithm": "Ed25519", "public_key": valid_key}),
    )
    a_handler = ScriptedResponses(
        httpx.Response(503),
        httpx.Response(200, json={"algorithm": "Ed25519", "public_key": valid_key}),
    )

    assert sync_client(s_handler).get_intent_public_key().public_key == valid_key

    async def run_ok() -> IntentPublicKeyResult:
        client = async_client(a_handler)
        try:
            return await client.get_intent_public_key()
        finally:
            await client.aclose()

    assert asyncio.run(run_ok()).public_key == valid_key

    bad_handler = ScriptedResponses(
        httpx.Response(200, json={"algorithm": "Ed25519", "public_key": "bad-key!"})
    )
    with pytest.raises(VerificationUnavailable):
        sync_client(bad_handler).get_intent_public_key()


# --- Real backend integration ---------------------------------------------------------------


def test_intent_draft_helpers_against_real_backend_sync_and_async(tmp_path: Path) -> None:
    bob_key = "bob-key-0123456789abcdef"
    keys = f"admin:ops:{ADMIN},user:alice:{USER},user:bob:{bob_key},agent:test-agent:{AGENT}"
    url = f"sqlite+pysqlite:///{(tmp_path / 'draft_helpers.db').as_posix()}"
    app = create_app(database_url=url, initialize_schema=True, auth_mode="required", api_keys=keys)

    with TestClient(app) as http:
        http.post(
            "/api/v1/tools/register",
            json={"name": "read_email", "category": "read", "description": "Read inbox emails"},
            headers=h(ADMIN),
        ).raise_for_status()

        agent = ASGPClient("http://testserver", api_key=AGENT, http_client=http)
        bob = ASGPClient("http://testserver", api_key=bob_key, http_client=http)

        # Agent must name owner (ASGP-54)
        with pytest.raises(RequestRejected) as missing_owner:
            agent.create_intent_draft(IntentDraftRequest(intent="Read my emails"))
        assert missing_owner.value.status_code == 422

        draft = agent.create_intent_draft(
            IntentDraftRequest(intent="Read my emails", owner="alice")
        )
        assert draft.status is DraftStatus.PENDING
        assert draft.owner == "alice"
        assert draft.created_by == "test-agent"

        # Another human gets 404
        with pytest.raises(RequestRejected) as non_owner:
            bob.get_intent_draft(draft.draft_id)
        assert non_owner.value.status_code == 404

        # Poll before confirmation
        pending = agent.get_intent_draft(str(draft.draft_id))
        assert pending.status is DraftStatus.PENDING

        # Owner confirms
        confirmed = http.post(
            f"/api/v1/intents/drafts/{draft.draft_id}/confirm", json={}, headers=h(USER)
        )
        confirmed.raise_for_status()
        confirmed_body = confirmed.json()
        session_id = UUID(confirmed_body["session"]["session_id"])

        after = agent.get_intent_draft(draft.draft_id)
        assert after.status is DraftStatus.CONFIRMED
        assert after.session_id == session_id

        pub = agent.get_intent_public_key()
        assert pub.algorithm == "Ed25519"
        assert pub.public_key == confirmed_body["intent_token"]["public_key"]

        guard = ToolGuard(
            agent, session_id=session_id, intent_token=confirmed_body["intent_token"]["token"]
        )
        check = guard.require_intent(pub.public_key)
        assert check.valid and check.signature_checked

        # Async client against the same real backend
        async def run_async_checks() -> tuple[IntentDraftResult, IntentPublicKeyResult]:
            a_agent = AsyncASGPClient(
                "http://testserver",
                api_key=AGENT,
                http_client=httpx.AsyncClient(transport=httpx.ASGITransport(app=http.app)),
            )
            try:
                async_draft = await a_agent.create_intent_draft(
                    IntentDraftRequest(intent="Read my emails", owner="alice")
                )
                fetched = await a_agent.get_intent_draft(async_draft.draft_id)
                fetched_pub = await a_agent.get_intent_public_key()
                return fetched, fetched_pub
            finally:
                await a_agent.aclose()

        a_draft, a_pub = asyncio.run(run_async_checks())
        assert a_draft.status is DraftStatus.PENDING
        assert a_pub == pub
