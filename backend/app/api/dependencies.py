from typing import Annotated
from uuid import UUID

from fastapi import Depends, HTTPException, Request, status

from app.core.auth import HumanUser, Principal
from app.domain.approvals import Approval
from app.domain.sessions import Session
from app.services.container import ServiceContainer


def get_container(request: Request) -> ServiceContainer:
    return request.app.state.services


Services = Annotated[ServiceContainer, Depends(get_container)]


def is_owner(session: Session | None, principal: Principal) -> bool:
    """True only for the user who created the session or confirmed its draft.

    A session without an owner (a legacy row) belongs to nobody, so nobody matches. The role is
    not looked at: an administrator is not the owner of other users' sessions.
    """
    return session is not None and session.owner is not None and session.owner == principal.name


def owned_session(session_id: UUID, principal: HumanUser, container: Services) -> Session:
    """The session, only for its owner. Every other caller gets 404, administrators included."""
    session = container.store.get_session(session_id)
    if session is None or not is_owner(session, principal):
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Session not found")
    return session


def owned_approval(approval_id: UUID, principal: HumanUser, container: Services) -> Approval:
    """The approval, only for the owner of its session. Every other caller gets 404."""
    approval = container.store.get_approval(approval_id)
    if approval is None or not is_owner(
        container.store.get_session(approval.session_id), principal
    ):
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Approval not found")
    return approval


OwnedSession = Annotated[Session, Depends(owned_session)]
OwnedApproval = Annotated[Approval, Depends(owned_approval)]
