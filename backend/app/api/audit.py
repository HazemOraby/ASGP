from fastapi import APIRouter
from fastapi.responses import JSONResponse

from app.api.dependencies import OwnedSession, Services
from app.domain.audit import AuditEvent, AuditVerification

router = APIRouter(prefix="/audit", tags=["audit"])


@router.get("/{session_id}", response_model=list[AuditEvent])
async def list_audit_events(session: OwnedSession, services: Services) -> list[AuditEvent]:
    """Audit events of the caller's own session only (FR-12.2)."""
    return services.store.audit_for_session(session.session_id)


# The export and the chain check read and hash a whole chain: plain ``def`` so they run in the
# thread pool, not on the event loop (ASGP-91).
@router.get("/{session_id}/export")
def export_audit_trail(session: OwnedSession, services: Services) -> JSONResponse:
    """The session's audit trail, signed for offline checking (ASGP-86). Owner only.

    The events with their chain hashes, the audit head and any retention record, signed with
    the current intent signing key (``signature.kid``; public keys at
    ``GET /api/v1/intents/public-key``). Check it without the database:
    ``python -m app.ops verify-export FILE --public-key KEY``.
    """
    document = services.store.audit_export_document(session.session_id)
    signed = services.intent_tokens.sign_audit_export(document)
    filename = f"asgp-audit-{session.session_id}.json"
    return JSONResponse(
        signed, headers={"Content-Disposition": f'attachment; filename="{filename}"'}
    )


@router.post("/{session_id}/verify", response_model=AuditVerification)
def verify_audit_chain(session: OwnedSession, services: Services) -> AuditVerification:
    return services.store.verify_audit_chain(session.session_id)
