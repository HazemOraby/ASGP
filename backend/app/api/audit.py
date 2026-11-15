from fastapi import APIRouter

from app.api.dependencies import OwnedSession, Services
from app.domain.audit import AuditEvent, AuditVerification

router = APIRouter(prefix="/audit", tags=["audit"])


@router.get("/{session_id}", response_model=list[AuditEvent])
async def list_audit_events(session: OwnedSession, services: Services) -> list[AuditEvent]:
    """Audit events of the caller's own session only (FR-12.2)."""
    return services.store.audit_for_session(session.session_id)


@router.post("/{session_id}/verify", response_model=AuditVerification)
async def verify_audit_chain(session: OwnedSession, services: Services) -> AuditVerification:
    return services.store.verify_audit_chain(session.session_id)
