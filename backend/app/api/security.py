from fastapi import APIRouter, HTTPException

from app.api.dependencies import OwnedSession, Services, agent_may_use, is_owner
from app.core.auth import AgentOrUser, Role
from app.domain.security import (
    ContentDisposition,
    ContentIngressRequest,
    ContentIngressResult,
    ContentScanRequest,
    ContentScanResult,
    SecurityFinding,
)
from app.services.injection import InjectionDetector

router = APIRouter(tags=["security"])


@router.post("/content/scan", response_model=ContentScanResult)
async def scan_content(request: ContentScanRequest, _: AgentOrUser) -> ContentScanResult:
    return InjectionDetector().scan_text(request.content)


@router.post("/content/ingress", response_model=ContentIngressResult)
async def guard_content_ingress(
    request: ContentIngressRequest, services: Services, principal: AgentOrUser
) -> ContentIngressResult:
    # Owner-only like every other session endpoint: a human key that does not own the session
    # gets the same 404 as for a missing one, so the endpoint does not reveal which IDs exist.
    session = services.store.get_session(request.session_id)
    allowed = (
        agent_may_use(session, principal)
        if principal.role is Role.AGENT
        else is_owner(session, principal)
    )
    if session is None or not allowed:
        raise HTTPException(status_code=404, detail="Session not found")
    scan = InjectionDetector().scan_text(request.content)
    if scan.suspicious:
        return ContentIngressResult(
            disposition=ContentDisposition.QUARANTINED,
            safe_content=None,
            max_confidence=scan.max_confidence,
            findings=scan.findings,
        )
    return ContentIngressResult(
        disposition=ContentDisposition.CLEAN,
        safe_content=request.content,
        max_confidence=scan.max_confidence,
        findings=scan.findings,
    )


@router.get("/findings/{session_id}", response_model=list[SecurityFinding])
async def list_findings(session: OwnedSession, services: Services) -> list[SecurityFinding]:
    """Findings of the caller's own session only (FR-13.5)."""
    return services.store.findings_for_session(session.session_id)
