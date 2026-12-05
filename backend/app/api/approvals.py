from uuid import UUID

from fastapi import APIRouter, HTTPException

from app.api.dependencies import OwnedApproval, Services, agent_may_use, is_owner
from app.core.auth import AgentOnly, AgentOrUser, HumanUser, Role
from app.domain.approvals import Approval, ApprovalConsume, ApprovalResolve

router = APIRouter(prefix="/approvals", tags=["approvals"])


@router.get("", response_model=list[Approval])
async def list_pending_approvals(services: Services, principal: HumanUser) -> list[Approval]:
    """Pending approvals of the caller's own sessions only (FR-10.1, FR-10.4)."""
    return services.store.list_pending_approvals(owner=principal.name)


@router.get("/{approval_id}", response_model=Approval)
async def get_approval(approval_id: UUID, services: Services, principal: AgentOrUser) -> Approval:
    """The agent polls this while it waits (FR-9.2). A human sees it only as the session owner."""
    approval = services.store.get_approval(approval_id)
    session = services.store.get_session(approval.session_id) if approval else None
    if approval is None or not (
        agent_may_use(session, principal)
        if principal.role is Role.AGENT
        else is_owner(session, principal)
    ):
        raise HTTPException(status_code=404, detail="Approval not found")
    return approval


@router.post("/{approval_id}/resolve", response_model=Approval)
async def resolve_approval(
    approval: OwnedApproval, request: ApprovalResolve, services: Services, principal: HumanUser
) -> Approval:
    """Decision by the session owner only (FR-10.4). Agent keys are rejected (403), and every
    other human key, an administrator's included, gets 404."""
    try:
        return services.store.resolve_approval(
            approval.approval_id, request.resolution, resolved_by=principal.name
        )
    except LookupError as error:
        raise HTTPException(status_code=404, detail=str(error)) from error
    except ValueError as error:
        raise HTTPException(status_code=409, detail=str(error)) from error


@router.post("/{approval_id}/consume", response_model=Approval)
async def consume_approval(
    approval_id: UUID, request: ApprovalConsume, services: Services, principal: AgentOnly
) -> Approval:
    approval = services.store.get_approval(approval_id)
    if approval is None or not agent_may_use(
        services.store.get_session(approval.session_id), principal
    ):  # another agent's session: the same 404 as a missing approval (ASGP-74)
        raise HTTPException(status_code=404, detail="Approval not found")
    try:
        return services.store.consume_approval(approval_id, request.action_id)
    except LookupError as error:
        raise HTTPException(status_code=404, detail=str(error)) from error
    except ValueError as error:
        raise HTTPException(status_code=409, detail=str(error)) from error
