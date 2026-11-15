from fastapi import APIRouter

from app.api.dependencies import OwnedSession, Services
from app.domain.risk import RiskChange

router = APIRouter(prefix="/risk", tags=["risk"])


@router.get("/{session_id}", response_model=list[RiskChange])
async def list_risk_changes(session: OwnedSession, services: Services) -> list[RiskChange]:
    """Risk history of the caller's own session only (FR-13.5)."""
    return services.store.risk_for_session(session.session_id)
