"""Draft, confirm and verify a signed action against a disposable local backend."""

from collections.abc import Iterator
from contextlib import contextmanager
from uuid import UUID, uuid4

from app.main import create_app
from app.services.container import PipelineOptions
from asgp_sdk import ASGPClient, DraftStatus, Ed25519KeyPair, IntentDraftRequest, ToolGuard
from asgp_sdk.adapters.raw import GuardedToolbox
from fastapi.testclient import TestClient


def read_email(limit: int = 1) -> str:
    """Read from a pretend inbox without accessing an email account."""
    return f"Read {limit} demo email(s)."


@contextmanager
def demo_guard() -> Iterator[ToolGuard]:
    base_url = "http://testserver"
    admin, human, agent = (uuid4().hex for _ in range(3))

    # These credentials and the database exist only for this example.
    app = create_app(
        database_url="sqlite+pysqlite:///:memory:",
        initialize_schema=True,
        auth_mode="required",
        api_keys=f"admin:ops:{admin},user:alice:{human},agent:demo:{agent}",
        pipeline=PipelineOptions(require_intent_token=True),
        rate_limit_enabled=False,
    )
    with TestClient(app) as http:
        keys = Ed25519KeyPair.generate()
        admin_headers = {"X-ASGP-Key": admin}
        with ASGPClient(base_url, api_key=admin, http_client=http) as registry:
            registry.register_tool(
                {"name": "read_email", "category": "read", "requires_signature": True}
            )
        identity = (
            http.post(
                "/api/v1/agents",
                headers=admin_headers,
                json={
                    "name": "demo",
                    "public_key": keys.public_key_base64,
                    "key_name": "demo",
                },
            )
            .raise_for_status()
            .json()
        )

        with ASGPClient(base_url, api_key=agent, http_client=http) as bootstrap:
            draft = bootstrap.create_intent_draft(
                IntentDraftRequest(
                    intent="Read my latest inbox email",
                    candidate_tools=("read_email",),
                    owner="alice",
                )
            )
            assert draft.status is DraftStatus.PENDING

            # Simulate the human's explicit confirmation using their separate key.
            # In an integration, the human takes this step in the dashboard.
            confirmed = (
                http.post(
                    f"/api/v1/intents/drafts/{draft.draft_id}/confirm",
                    headers={"X-ASGP-Key": human},
                    json={"allowed_tools": ["read_email"]},
                )
                .raise_for_status()
                .json()
            )
            session = confirmed["session"]
            polled = bootstrap.get_intent_draft(draft.draft_id)
            assert polled.status is DraftStatus.CONFIRMED
            assert str(polled.session_id) == session["session_id"]
            public_key = bootstrap.get_intent_public_key().public_key

        token = confirmed["intent_token"]["token"]
        with ASGPClient(
            base_url,
            api_key=agent,
            signer=keys.signer(UUID(identity["agent_id"])),
            intent_anchor_hash=session["intent_anchor_hash"],
            http_client=http,
        ) as client:
            guard = ToolGuard(
                client, session_id=session["session_id"], intent_token=token, content_guard=client
            )
            guard.require_intent(public_key)
            yield guard


def main() -> None:
    with demo_guard() as guard:
        toolbox = GuardedToolbox(guard, {"read_email": read_email}, scan_results=True)
        content, is_error = toolbox.call("read_email", {"limit": 1})
        assert not is_error and content == "Read 1 demo email(s).", content
        print(content)


if __name__ == "__main__":
    main()
