import logging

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

router = APIRouter(tags=["security"])
logger = logging.getLogger(__name__)


# Plain ``def`` (not ``async``): FastAPI runs these in its thread pool, so a slow classifier scan
# does not stop the worker from answering other requests (ASGP-91).
@router.post("/content/scan", response_model=ContentScanResult)
def scan_content(
    request: ContentScanRequest, services: Services, _: AgentOrUser
) -> ContentScanResult:
    result = services.injection.scan_text(request.content)
    logger.info(
        "Content scan completed: suspicious=%s finding_count=%d",
        result.suspicious,
        len(result.findings),
    )
    return result


@router.post("/content/ingress", response_model=ContentIngressResult)
def guard_content_ingress(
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
    # Quarantined when anything was found, the classifier failure and a truncated scan included.
    scan = services.injection.scan_text(request.content)
    disposition = ContentDisposition.QUARANTINED if scan.suspicious else ContentDisposition.CLEAN
    safe_source = request.source.replace("\r", "").replace("\n", "")
    logger.info(
        "Content ingress evaluated: disposition=%s source=%s",
        disposition.value,
        safe_source,
        extra={"session_id": str(request.session_id)},
    )
    if scan.suspicious:
        # The owner sees the quarantine in the session's findings and on the dashboard; only the
        # source and the content-free findings are kept (ASGP-98).
        services.store.record_quarantine(request.session_id, safe_source, scan.findings)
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
