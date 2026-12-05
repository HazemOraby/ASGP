"""Opaque, revocable browser credentials. Only token digests reach the database."""

import hashlib
import secrets
import time

from fastapi import APIRouter, HTTPException, Request, Response
from pydantic import BaseModel, Field, SecretStr
from sqlalchemy import delete

from app.core.auth import Principal, Role
from app.db.models import BrowserSessionRecord

COOKIE = "__Host-asgp-session"
DEV_COOKIE = "asgp-session"
TTL_SECONDS = 8 * 3600
router = APIRouter(prefix="/auth", tags=["browser authentication"])


def digest(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


def cookie_settings(request: Request) -> tuple[str, bool]:
    if request.url.scheme == "https":
        return COOKIE, True
    if (
        request.url.scheme == "http"
        and request.app.state.environment != "production"
        and request.url.hostname in {"localhost", "127.0.0.1", "::1"}
    ):
        return DEV_COOKIE, False
    raise HTTPException(400, "Dashboard authentication requires HTTPS")


def check_browser_request(request: Request) -> None:
    # A custom header cannot be sent by cross-site HTML forms. Cross-origin JS must
    # pass the explicit CORS allowlist; SameSite=Strict is an additional boundary.
    if request.headers.get("X-ASGP-Browser") != "1":
        raise HTTPException(403, "Browser request header required")
    cookie_settings(request)


def authenticate_browser(request: Request) -> Principal | None:
    if not request.cookies.get(COOKIE) and not request.cookies.get(DEV_COOKIE):
        return None
    cookie, _ = cookie_settings(request)
    token = request.cookies.get(cookie)
    if not token:
        return None
    if request.method not in {"GET", "HEAD", "OPTIONS"}:
        check_browser_request(request)
    with request.app.state.services.database.session() as db:
        record = db.get(BrowserSessionRecord, digest(token))
        if record is None or record.expires_at <= int(time.time()):
            return None
        # Key removal or role/name changes invalidate existing browser sessions.
        principal = request.app.state.auth._keys.get(record.key_digest)
        if (
            principal
            and principal.role is not Role.AGENT
            and principal.name == record.principal_name
            and principal.role.value == record.principal_role
        ):
            return principal
        return None


class SignIn(BaseModel):
    key: SecretStr = Field(min_length=16, max_length=4096)


def revoke(request: Request, db) -> None:
    for name in (COOKIE, DEV_COOKIE):
        token = request.cookies.get(name)
        if token:
            db.execute(delete(BrowserSessionRecord).where(BrowserSessionRecord.id == digest(token)))


@router.post("/session")
def sign_in(body: SignIn, request: Request, response: Response) -> dict:
    check_browser_request(request)
    config = request.app.state.auth
    key = body.key.get_secret_value()
    principal = config.authenticate(key) if config.mode == "required" else None
    if principal is None or principal.role is Role.AGENT:
        raise HTTPException(401, "Invalid dashboard credentials")
    token = secrets.token_urlsafe(32)
    expires_at = int(time.time()) + TTL_SECONDS
    with request.app.state.services.database.session() as db:
        revoke(request, db)
        db.execute(
            delete(BrowserSessionRecord).where(BrowserSessionRecord.expires_at <= int(time.time()))
        )
        db.add(
            BrowserSessionRecord(
                id=digest(token),
                key_digest=digest(key),
                expires_at=expires_at,
                principal_name=principal.name,
                principal_role=principal.role.value,
            )
        )
        db.commit()
    response.set_cookie(
        cookie_settings(request)[0],
        token,
        max_age=TTL_SECONDS,
        secure=cookie_settings(request)[1],
        httponly=True,
        samesite="strict",
        path="/",
    )
    response.headers["Cache-Control"] = "no-store"
    return {"name": principal.name, "expires_at": expires_at}


@router.get("/session")
def session(request: Request, response: Response) -> dict:
    principal = authenticate_browser(request)
    if principal is None:
        raise HTTPException(401, "Sign in required")
    response.headers["Cache-Control"] = "no-store"
    return {"name": principal.name}


@router.delete("/session", status_code=204)
def sign_out(request: Request, response: Response) -> None:
    check_browser_request(request)
    # Idempotently revoke even when the key was removed or the session expired.
    with request.app.state.services.database.session() as db:
        revoke(request, db)
        db.commit()
    name, secure = cookie_settings(request)
    response.delete_cookie(name, secure=secure, httponly=True, samesite="strict", path="/")
    response.headers["Cache-Control"] = "no-store"
