import time

from app.core.browser_sessions import COOKIE, digest
from app.db.models import BrowserSessionRecord
from app.main import create_app
from fastapi.testclient import TestClient
from sqlalchemy import update

USER = "user-key-abcdefghijklmnop"
OTHER = "other-key-abcdefghijklmnop"
ADMIN = "admin-key-abcdefghijklmnop"
AGENT = "agent-key-abcdefghijklmnop"
HEADERS = {"X-ASGP-Browser": "1"}


def client():
    return TestClient(
        create_app(
            database_url="sqlite+pysqlite:///:memory:",
            initialize_schema=True,
            auth_mode="required",
            api_keys=f"user:alice:{USER},user:bob:{OTHER},admin:admin:{ADMIN},agent:agent:{AGENT}",
            rate_limit_enabled=False,
        ),
        base_url="https://testserver",
    )


def login(c, key=USER):
    return c.post("/api/v1/auth/session", json={"key": key}, headers=HEADERS)


def test_cookie_expiry_revocation_and_change_key():
    c = client()
    result = login(c)
    assert result.status_code == 200
    cookie = result.headers["set-cookie"]
    assert all(
        flag in cookie for flag in ["HttpOnly", "Secure", "SameSite=strict", "Max-Age=28800"]
    )
    old = c.cookies.get(COOKIE)
    assert c.get("/api/v1/auth/session").json()["name"] == "alice"
    assert login(c, OTHER).status_code == 200
    new = c.cookies.get(COOKIE)
    assert old != new
    c.cookies.clear()
    c.cookies.set(COOKIE, old)
    assert c.get("/api/v1/sessions").status_code == 401
    c.cookies.clear()
    c.cookies.set(COOKIE, new)
    assert c.delete("/api/v1/auth/session", headers=HEADERS).status_code == 204
    c.cookies.clear()
    c.cookies.set(COOKIE, new)
    assert c.get("/api/v1/sessions").status_code == 401
    c.cookies.clear()
    login(c)
    token = c.cookies.get(COOKIE)
    with c.app.state.services.database.session() as db:
        db.execute(
            update(BrowserSessionRecord)
            .where(BrowserSessionRecord.id == digest(token))
            .values(expires_at=int(time.time()) - 1)
        )
        db.commit()
    assert c.get("/api/v1/sessions").status_code == 401


def test_valid_browser_session_survives_failed_auth_ip_lockout():
    c = TestClient(
        create_app(
            database_url="sqlite+pysqlite:///:memory:",
            initialize_schema=True,
            auth_mode="required",
            api_keys=f"user:alice:{USER}",
            rate_limit_enabled=True,
            rate_limit_auth_requests=1,
        ),
        base_url="https://testserver",
    )
    assert login(c).status_code == 200
    cookie = c.cookies.get(COOKIE)
    c.cookies.clear()
    assert c.get("/api/v1/sessions").status_code == 401
    assert c.get("/api/v1/sessions").status_code == 429
    c.cookies.set(COOKIE, cookie)
    assert c.get("/api/v1/sessions").status_code == 200
    assert c.delete("/api/v1/auth/session", headers=HEADERS).status_code == 204


def test_rejected_credentials_csrf_transport_and_key_removal():
    c = client()
    for key in ["invalid-key-abcdefghijklmnop", AGENT]:
        assert login(c, key).status_code == 401
    assert c.post("/api/v1/auth/session", json={"key": USER}).status_code == 403
    login(c)
    assert c.delete("/api/v1/auth/session").status_code == 403
    assert c.post("/api/v1/actions/verify", json={}, headers=HEADERS).status_code == 403
    assert (
        c.post(
            "/api/v1/approvals/00000000-0000-0000-0000-000000000001/consume",
            json={"action_id": "00000000-0000-0000-0000-000000000002"},
            headers=HEADERS,
        ).status_code
        == 403
    )
    c.app.state.auth._keys.clear()
    assert c.get("/api/v1/sessions").status_code == 401
    c = client()
    c.base_url = "http://testserver"
    assert login(c).status_code == 400


def test_loopback_http_development_login_logout_and_production_refusal():
    from app.core.browser_sessions import DEV_COOKIE

    for host in ["localhost", "127.0.0.1", "[::1]"]:
        c = client()
        c.base_url = f"http://{host}"
        response = login(c)
        assert response.status_code == 200
        header = response.headers["set-cookie"]
        assert "HttpOnly" in header and "SameSite=strict" in header
        assert "Secure" not in header and "__Host-" not in header
        token = c.cookies.get(DEV_COOKIE)
        assert c.get("/api/v1/auth/session").json()["name"] == "alice"
        assert c.get("/api/v1/sessions").status_code == 200
        assert c.delete("/api/v1/auth/session", headers=HEADERS).status_code == 204
        c.cookies.set(DEV_COOKIE, token)
        assert c.get("/api/v1/sessions").status_code == 401
        c.app.state.environment = "production"
        assert login(c).status_code == 400
        assert c.get("/api/v1/sessions").status_code == 400
    for host in ["example.test", "192.168.1.10", "localhost.example.test"]:
        c = client()
        c.base_url = f"http://{host}"
        assert login(c).status_code == 400


def test_cookie_owner_isolation_admin_included():
    c = client()
    result = c.post(
        "/api/v1/sessions",
        headers={"X-ASGP-Key": USER},
        json={
            "intent": "read a report",
            "allowed_tools": ["read_file"],
            "allowed_paths": ["/tmp"],
            "allowed_destinations": [],
        },
    )
    assert result.status_code == 201, result.text
    session_id = result.json()["session_id"]
    for key in [OTHER, ADMIN]:
        login(c, key)
        assert c.get(f"/api/v1/sessions/{session_id}").status_code == 404
        assert c.get(f"/api/v1/audit/{session_id}").status_code == 404
    login(c)
    assert c.get(f"/api/v1/sessions/{session_id}").status_code == 200


def test_migration_round_trip(tmp_path, monkeypatch):
    from pathlib import Path

    from alembic import command
    from alembic.config import Config
    from app.core.config import get_settings
    from sqlalchemy import create_engine, inspect

    url = f"sqlite+pysqlite:///{tmp_path / 'browser.db'}"
    monkeypatch.setenv("ASGP_DATABASE_URL", url)
    get_settings.cache_clear()
    config = Config()
    config.set_main_option(
        "script_location", str(Path(__file__).resolve().parents[1] / "migrations")
    )
    engine = create_engine(url)
    try:
        command.upgrade(config, "head")
        assert {c["name"] for c in inspect(engine).get_columns("browser_sessions")} == {
            "id",
            "key_digest",
            "principal_name",
            "principal_role",
            "expires_at",
        }
        command.downgrade(config, "0011_load_indexes")
        assert "browser_sessions" not in inspect(engine).get_table_names()
    finally:
        engine.dispose()
        get_settings.cache_clear()


def test_principal_reassignment_invalidates_cookie_and_database_has_no_raw_secrets():
    from app.core.auth import AuthConfig

    c = client()
    login(c)
    token = c.cookies.get(COOKIE)
    with c.app.state.services.database.session() as db:
        record = db.get(BrowserSessionRecord, digest(token))
        assert record.id != token
        assert record.key_digest == digest(USER)
        assert record.key_digest != USER
    c.app.state.auth = AuthConfig.from_spec("required", f"admin:alice:{USER}")
    assert c.get("/api/v1/sessions").status_code == 401
