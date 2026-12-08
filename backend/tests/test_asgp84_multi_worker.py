"""ASGP-84: multi-worker backend configuration and cross-worker correctness.

Each ``create_app(...)`` call builds its own independent ``ServiceContainer``, ``Database``
engine/pool, ``AuthConfig``, and ``IntentTokenService`` — just like separate uvicorn worker
processes sharing one database and one shared rate-limit store.
"""

import base64
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from uuid import UUID, uuid4

import pytest
from app.core.browser_sessions import DEV_COOKIE
from app.core.config import (
    DEFAULT_MAX_WORKERS,
    Settings,
    default_workers,
    get_settings,
    resolve_workers,
)
from app.core.ratelimit import RateLimiter
from app.db.models import AuditHeadRecord, SessionRecord
from app.main import create_app
from asgp_sdk import ActionRequest, Ed25519KeyPair
from fastapi.testclient import TestClient
from sqlalchemy import delete

ADMIN = "admin-key-0123456789abcdef0123456789"
USER = "user-key-0123456789abcdef01234567890"
AGENT = "agent-key-0123456789abcdef0123456789"
KEYS = f"admin:ops:{ADMIN},user:reviewer:{USER},agent:demo-agent:{AGENT}"
SIGNING_KEY = base64.b64encode(bytes(range(32))).decode("ascii")
BROWSER = {"X-ASGP-Browser": "1"}


@pytest.mark.parametrize("change", ["risk", "revoke", "intent"])
def test_commit_rechecks_concurrent_session_changes(tmp_path: Path, monkeypatch, change) -> None:
    app = _worker_app(_db_url(tmp_path), initialize_schema=True)
    store = app.state.services.store
    try:
        with TestClient(app) as client:
            client.post(
                "/api/v1/tools/register",
                json={"name": "read_file", "category": "read"},
                headers=_headers(ADMIN),
            ).raise_for_status()
            session = client.post(
                "/api/v1/sessions",
                json={
                    "intent": "Read project files",
                    "allowed_tools": ["read_file"],
                    "agent": "demo-agent",
                },
                headers=_headers(USER),
            ).json()
            sid = UUID(session["session_id"])
            original = store.record_decision

            def commit_after_other_worker(*args, **kwargs):
                if change == "intent":
                    from app.domain.sessions import IntentAnchorUpdate

                    store.update_intent(
                        sid,
                        IntentAnchorUpdate(
                            intent="Read different files",
                            allowed_tools=["read_file"],
                            expected_current_version=1,
                        ),
                    )
                else:
                    with store.database.session() as db:
                        record = db.get(SessionRecord, str(sid))
                        if change == "risk":
                            record.risk_score = 80
                        else:
                            record.status = "revoked"
                        db.commit()
                return original(*args, **kwargs)

            monkeypatch.setattr(store, "record_decision", commit_after_other_worker)
            response = client.post(
                "/api/v1/actions/verify",
                json={"session_id": str(sid), "tool_name": "read_file", "parameters": {}},
                headers=_headers(AGENT),
            )
            response.raise_for_status()
            result = response.json()
            expected = {
                "risk": ("ESCALATE", "SESSION_RISK_REQUIRES_REVIEW"),
                "revoke": ("BLOCK", "SESSION_NOT_ACTIVE"),
                "intent": ("BLOCK", "INTENT_TOKEN_STALE"),
            }[change]
            assert result["outcome"] == expected[0]
            assert result["reason_codes"] == [expected[1]]
            assert (result["approval_id"] is not None) == (change == "risk")
            assert store.verify_audit_chain(sid).valid
    finally:
        store.database.engine.dispose()


def _headers(key: str) -> dict[str, str]:
    return {"X-ASGP-Key": key}


def _db_url(tmp_path: Path, name: str = "workers.db") -> str:
    return f"sqlite+pysqlite:///{(tmp_path / name).as_posix()}"


def _worker_app(
    database_url: str,
    *,
    initialize_schema: bool = False,
    rate_limit_enabled: bool = False,
    rate_limit_verify_requests: int = 120,
    rate_limit_auth_requests: int = 30,
    rate_limiter: RateLimiter | None = None,
    max_blocks_per_session: int = 5,
):
    return create_app(
        database_url=database_url,
        initialize_schema=initialize_schema,
        auth_mode="required",
        api_keys=KEYS,
        max_blocks_per_session=max_blocks_per_session,
        rate_limit_enabled=rate_limit_enabled,
        rate_limit_verify_requests=rate_limit_verify_requests,
        rate_limit_auth_requests=rate_limit_auth_requests,
        rate_limiter=rate_limiter,
    )


def test_resolve_workers_defaults_from_cpu_in_production_and_validates_bounds(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    assert default_workers(1) == 2
    assert default_workers(2) == 2
    assert default_workers(3) == 3
    assert default_workers(12) == DEFAULT_MAX_WORKERS

    assert resolve_workers("", environment="development", cpu_count=8) == 1
    assert resolve_workers("", environment="test", cpu_count=8) == 1
    assert resolve_workers("", environment="production", cpu_count=8) == DEFAULT_MAX_WORKERS
    assert resolve_workers("6", environment="production", cpu_count=2) == 6

    for bad in ("0", "-2", "65", "many"):
        with pytest.raises(ValueError, match="ASGP_WORKERS"):
            resolve_workers(bad, environment="production")

    monkeypatch.setenv("ASGP_WORKERS", "3")
    get_settings.cache_clear()
    try:
        assert Settings.from_environment().workers == 3
    finally:
        get_settings.cache_clear()


def test_shared_rate_limiter_enforces_verify_and_auth_quotas_across_workers(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("ASGP_INTENT_SIGNING_KEY", SIGNING_KEY)
    get_settings.cache_clear()
    url = _db_url(tmp_path, "ratelimit.db")
    shared_limiter = RateLimiter()

    worker_a = _worker_app(
        url,
        initialize_schema=True,
        rate_limit_enabled=True,
        rate_limit_verify_requests=3,
        rate_limit_auth_requests=2,
        rate_limiter=shared_limiter,
    )
    worker_b = _worker_app(
        url,
        rate_limit_enabled=True,
        rate_limit_verify_requests=3,
        rate_limit_auth_requests=2,
        rate_limiter=shared_limiter,
    )

    try:
        with TestClient(worker_a) as client_a, TestClient(worker_b) as client_b:
            client_a.post(
                "/api/v1/tools/register", json={"name": "read_file"}, headers=_headers(ADMIN)
            ).raise_for_status()
            session = client_b.post(
                "/api/v1/sessions",
                json={
                    "intent": "Read files",
                    "allowed_tools": ["read_file"],
                    "agent": "demo-agent",
                },
                headers=_headers(USER),
            ).json()
            sid = session["session_id"]

            # 3 verify calls alternating across worker A and worker B use the single shared quota.
            statuses = [
                client.post(
                    "/api/v1/actions/verify",
                    json={"session_id": sid, "tool_name": "read_file", "parameters": {}},
                    headers=_headers(AGENT),
                ).status_code
                for client in (client_a, client_b, client_a, client_b)
            ]
            assert statuses == [200, 200, 200, 429]

            # 2 failed auth attempts across worker A and worker B trigger shared IP lockout on A.
            assert client_a.get("/api/v1/sessions", headers=_headers("wrong-1")).status_code == 401
            assert client_b.get("/api/v1/sessions", headers=_headers("wrong-2")).status_code == 401
            assert client_a.get("/api/v1/sessions", headers=_headers("wrong-3")).status_code == 429
            # Valid API key still passes through on worker B during lockout.
            assert client_b.get("/api/v1/sessions", headers=_headers(USER)).status_code == 200
    finally:
        get_settings.cache_clear()


def test_browser_session_sign_in_and_sign_out_work_across_workers(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("ASGP_INTENT_SIGNING_KEY", SIGNING_KEY)
    get_settings.cache_clear()
    url = _db_url(tmp_path, "browser.db")

    worker_a = _worker_app(url, initialize_schema=True)
    worker_b = _worker_app(url)

    try:
        with (
            TestClient(worker_a, base_url="http://localhost") as client_a,
            TestClient(worker_b, base_url="http://localhost") as client_b,
        ):
            signed_in = client_a.post("/api/v1/auth/session", json={"key": USER}, headers=BROWSER)
            assert signed_in.status_code == 200
            cookie_value = signed_in.cookies[DEV_COOKIE]

            # Worker B recognizes the opaque browser session created on Worker A.
            client_b.cookies.set(DEV_COOKIE, cookie_value)
            assert client_b.get("/api/v1/auth/session").json() == {"name": "reviewer"}
            assert client_b.get("/api/v1/sessions").status_code == 200

            # Signing out on Worker B immediately revokes the session on Worker A.
            assert client_b.delete("/api/v1/auth/session", headers=BROWSER).status_code == 204
            assert client_a.get("/api/v1/auth/session").status_code == 401
            assert client_a.get("/api/v1/sessions").status_code == 401
    finally:
        get_settings.cache_clear()


def test_intent_tokens_and_signed_request_nonces_are_consistent_across_workers(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("ASGP_INTENT_SIGNING_KEY", SIGNING_KEY)
    get_settings.cache_clear()
    url = _db_url(tmp_path, "tokens_nonces.db")

    worker_a = _worker_app(url, initialize_schema=True)
    worker_b = _worker_app(url)

    try:
        with TestClient(worker_a) as client_a, TestClient(worker_b) as client_b:
            client_a.post(
                "/api/v1/tools/register",
                json={"name": "read_file", "category": "read", "requires_signature": True},
                headers=_headers(ADMIN),
            ).raise_for_status()

            keys = Ed25519KeyPair.generate()
            agent_identity = client_a.post(
                "/api/v1/agents",
                json={
                    "name": "demo-signer",
                    "public_key": keys.public_key_base64,
                    "key_name": "demo-agent",
                },
                headers=_headers(ADMIN),
            ).json()

            # Draft on Worker A, confirm & issue signed intent token on Worker A.
            draft = client_a.post(
                "/api/v1/intents/drafts",
                json={"owner": "reviewer", "intent": "Read files"},
                headers=_headers(AGENT),
            ).json()
            confirmed = client_a.post(
                f"/api/v1/intents/drafts/{draft['draft_id']}/confirm",
                json={"allowed_tools": ["read_file"]},
                headers=_headers(USER),
            ).json()
            session = confirmed["session"]
            sid = session["session_id"]
            token = confirmed["intent_token"]["token"]

            # Public keys match across Worker A and Worker B.
            assert (
                client_a.get("/api/v1/intents/public-key").json()
                == client_b.get("/api/v1/intents/public-key").json()
            )

            signer = keys.signer(agent_id=agent_identity["agent_id"])
            signed_1 = signer.sign(
                ActionRequest(
                    session_id=sid,
                    tool_name="read_file",
                    parameters={},
                    intent_token=token,
                ),
                session["intent_anchor_hash"],
            )

            # Verify signed action + Worker A's intent token on Worker B -> ALLOW.
            res_b = client_b.post(
                "/api/v1/actions/verify",
                json=signed_1.model_dump(mode="json"),
                headers=_headers(AGENT),
            ).json()
            assert res_b["outcome"] == "ALLOW"

            # Replaying the exact same signed request (nonce/sequence) on Worker A fails closed.
            replay_a = client_a.post(
                "/api/v1/actions/verify",
                json=signed_1.model_dump(mode="json"),
                headers=_headers(AGENT),
            ).json()
            assert replay_a["outcome"] == "BLOCK"
            assert replay_a["reason_codes"] == ["REPLAY_DETECTED"]

            # Concurrent submission of a single new signed nonce to both Worker A and Worker B:
            # at most one succeeds, and the duplicate is blocked with REPLAY_DETECTED.
            signed_2 = signer.sign(
                ActionRequest(
                    session_id=sid,
                    tool_name="read_file",
                    parameters={},
                    intent_token=token,
                ),
                session["intent_anchor_hash"],
            )
            payload_2 = signed_2.model_dump(mode="json")

            def submit_to(app_instance) -> dict:
                with TestClient(app_instance) as local_client:
                    resp = local_client.post(
                        "/api/v1/actions/verify",
                        json=payload_2,
                        headers=_headers(AGENT),
                    )
                    assert resp.status_code == 200, resp.text
                    return resp.json()

            with ThreadPoolExecutor(max_workers=2) as pool:
                f_a = pool.submit(submit_to, worker_a)
                f_b = pool.submit(submit_to, worker_b)
                outcomes = [f_a.result(), f_b.result()]

            allowed = [item for item in outcomes if item["outcome"] == "ALLOW"]
            replayed = [
                item
                for item in outcomes
                if item["outcome"] == "BLOCK" and "REPLAY_DETECTED" in item["reason_codes"]
            ]
            assert len(allowed) == 1
            assert len(replayed) == 1

            # Updating intent on Worker B immediately invalidates old token on Worker A (STALE).
            updated = client_b.put(
                f"/api/v1/sessions/{sid}/intent",
                json={
                    "intent": "Read updated files",
                    "allowed_tools": ["read_file"],
                    "expected_current_version": 1,
                },
                headers=_headers(USER),
            )
            assert updated.status_code == 200
            stale_action = signer.sign(
                ActionRequest(
                    session_id=sid,
                    tool_name="read_file",
                    parameters={},
                    intent_token=token,
                ),
                updated.json()["intent_anchor_hash"],
            )
            stale_on_a = client_a.post(
                "/api/v1/actions/verify",
                json=stale_action.model_dump(mode="json"),
                headers=_headers(AGENT),
            ).json()
            assert stale_on_a["outcome"] == "BLOCK"
            assert stale_on_a["reason_codes"] == ["INTENT_TOKEN_STALE"]
    finally:
        get_settings.cache_clear()


def test_concurrent_verify_across_workers_preserves_audit_chain_and_risk_monotonicity(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("ASGP_INTENT_SIGNING_KEY", SIGNING_KEY)
    get_settings.cache_clear()
    url = _db_url(tmp_path, "concurrent_audit.db")

    workers = [
        _worker_app(url, initialize_schema=(idx == 0), max_blocks_per_session=50)
        for idx in range(4)
    ]

    try:
        with TestClient(workers[0]) as setup_client:
            setup_client.post(
                "/api/v1/tools/register",
                json={"name": "read_file", "category": "read"},
                headers=_headers(ADMIN),
            ).raise_for_status()
            setup_client.post(
                "/api/v1/tools/register",
                json={"name": "delete_file", "category": "delete"},
                headers=_headers(ADMIN),
            ).raise_for_status()
            session = setup_client.post(
                "/api/v1/sessions",
                json={
                    "intent": "Read project files",
                    "allowed_tools": ["read_file"],
                    "forbidden_tools": ["delete_file"],
                    "agent": "demo-agent",
                },
                headers=_headers(USER),
            ).json()
            sid = session["session_id"]

        # Remove the pre-created audit head to also exercise the first-event head creation race
        # (for legacy sessions or unknown session IDs) when all 4 workers hit at once.
        with workers[0].state.services.database.session() as db:
            db.execute(delete(AuditHeadRecord).where(AuditHeadRecord.session_id == sid))
            db.commit()

        def call_worker(index: int) -> dict:
            app_instance = workers[index % len(workers)]
            # Mix allowed calls and hard-blocked calls across 4 worker instances concurrently.
            tool = "delete_file" if index % 4 == 0 else "read_file"
            with TestClient(app_instance) as client:
                response = client.post(
                    "/api/v1/actions/verify",
                    json={
                        "action_id": str(uuid4()),
                        "session_id": sid,
                        "tool_name": tool,
                        "parameters": {"item": f"n-{index}"},
                    },
                    headers=_headers(AGENT),
                )
                assert response.status_code == 200, response.text
                return response.json()

        total_calls = 16
        with ThreadPoolExecutor(max_workers=4) as pool:
            decisions = list(pool.map(call_worker, range(total_calls)))

        assert len(decisions) == total_calls
        with TestClient(workers[1]) as verifier_client:
            chain = verifier_client.post(
                f"/api/v1/audit/{sid}/verify", headers=_headers(USER)
            ).json()
            events = verifier_client.get(f"/api/v1/audit/{sid}", headers=_headers(USER)).json()
            risk_changes = verifier_client.get(f"/api/v1/risk/{sid}", headers=_headers(USER)).json()
            final_session = verifier_client.get(
                f"/api/v1/sessions/{sid}", headers=_headers(USER)
            ).json()

        assert chain["valid"] is True, chain["errors"]
        assert chain["event_count"] == total_calls
        assert [event["sequence"] for event in events] == list(range(1, total_calls + 1))
        assert events[0]["risk_before"] == 0
        # 4 hard blocks contribute >= 80 suspicion (+ behavioral findings, clamped at 100),
        # and no concurrent worker lost an earlier worker's risk update.
        expected_final_risk = min(100, sum(change["delta"] for change in risk_changes))
        assert expected_final_risk >= 80
        assert final_session["risk_score"] == events[-1]["risk_after"] == expected_final_risk
        # Every event's risk_before matches the preceding event's risk_after in sequence order.
        for prev_event, next_event in zip(events, events[1:], strict=False):
            assert next_event["risk_before"] == prev_event["risk_after"]
            assert next_event["risk_after"] >= next_event["risk_before"]

        # Verify directly via store on another worker too.
        assert workers[2].state.services.store.verify_audit_chain(UUID(sid)).valid is True
    finally:
        get_settings.cache_clear()


def test_several_workers_need_a_shared_intent_signing_key(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Without ASGP_INTENT_SIGNING_KEY each worker would sign with its own ephemeral key."""
    import app.main as main_module

    url = f"sqlite+pysqlite:///{(tmp_path / 'signing-key.db').as_posix()}"
    base = get_settings().model_copy(update={"environment": "development", "workers": 2})
    monkeypatch.setattr(main_module, "get_settings", lambda: base)
    with pytest.raises(RuntimeError, match="ASGP_INTENT_SIGNING_KEY"):
        create_app(database_url=url, initialize_schema=True, auth_mode="disabled")

    keyed = base.model_copy(update={"intent_signing_key": base64.b64encode(b"k" * 32).decode()})
    monkeypatch.setattr(main_module, "get_settings", lambda: keyed)
    create_app(database_url=url, initialize_schema=True, auth_mode="disabled")

    single = base.model_copy(update={"workers": 1})
    monkeypatch.setattr(main_module, "get_settings", lambda: single)
    create_app(database_url=url, initialize_schema=True, auth_mode="disabled")
