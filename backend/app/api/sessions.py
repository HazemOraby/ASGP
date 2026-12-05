from fastapi import APIRouter, HTTPException, Request

from app.api.dependencies import OwnedSession, Services
from app.core.auth import HumanUser
from app.domain.sessions import IntentAnchorUpdate, Session, SessionCreate
from app.services.store import SessionNotFoundError, VersionConflictError

router = APIRouter(prefix="/sessions", tags=["sessions"])


@router.post("", response_model=Session, status_code=201)
async def create_session(
    request: SessionCreate, services: Services, principal: HumanUser, http: Request
) -> Session:
    """Direct session creation by a human (scope expressed by the human, not drafted).

    ``agent`` binds the session to one agent key (ASGP-74); without it any agent key may use it.
    """
    if request.agent is not None and not http.app.state.auth.is_agent(request.agent):
        raise HTTPException(status_code=422, detail="agent must name a configured agent key")
    return services.store.create_session(
        request, confirmed_by=principal.name, owner=principal.name, agent=request.agent
    )


@router.get("", response_model=list[Session])
async def list_sessions(services: Services, principal: HumanUser) -> list[Session]:
    """A user's own sessions only (FR-3.3). An administrator also sees only their own."""
    return services.store.list_sessions(owner=principal.name)


@router.get("/{session_id}", response_model=Session)
async def get_session(session: OwnedSession) -> Session:
    return session


@router.put("/{session_id}/intent", response_model=Session)
async def update_intent(
    session: OwnedSession, request: IntentAnchorUpdate, services: Services, principal: HumanUser
) -> Session:
    """A new user instruction = a new confirmed anchor version (old intent tokens go stale)."""
    try:
        return services.store.update_intent(
            session.session_id, request, confirmed_by=principal.name
        )
    except SessionNotFoundError as error:
        raise HTTPException(status_code=404, detail="Session not found") from error
    except VersionConflictError as error:
        raise HTTPException(status_code=409, detail=str(error)) from error


@router.post("/{session_id}/revoke", response_model=Session)
async def revoke_session(session: OwnedSession, services: Services) -> Session:
    try:
        return services.store.revoke_session(session.session_id)
    except SessionNotFoundError as error:
        raise HTTPException(status_code=404, detail="Session not found") from error
