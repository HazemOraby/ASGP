from uuid import UUID

from fastapi import APIRouter, HTTPException, Request, Response

from app.api.dependencies import ApproverApproval, Services, agent_may_use, may_resolve
from app.core.auth import AgentOnly, AgentOrUser, HumanUser, Role
from app.domain.approvals import (
    Approval,
    ApprovalAction,
    ApprovalBackup,
    ApprovalBackupSet,
    ApprovalConsume,
    ApprovalResolve,
)

router = APIRouter(prefix="/approvals", tags=["approvals"])


@router.get("", response_model=list[Approval])
async def list_pending_approvals(services: Services, principal: HumanUser) -> list[Approval]:
    """Pending approvals of the caller's own sessions (FR-10.1, FR-10.4), and of the users who
    named the caller as their backup approver (ASGP-85)."""
    return services.store.list_pending_approvals(owner=principal.name)


# Backup approver (ASGP-85). Declared before "/{approval_id}" so "backup" is not read as an id.


@router.get("/backup", response_model=ApprovalBackup)
async def get_approval_backup(services: Services, principal: HumanUser) -> ApprovalBackup:
    """The caller's current backup approver; 404 when there is none."""
    backup = services.store.get_approval_backup(principal.name)
    if backup is None:
        raise HTTPException(status_code=404, detail="No backup approver")
    return backup


@router.put("/backup", response_model=ApprovalBackup)
async def set_approval_backup(
    request: ApprovalBackupSet, services: Services, principal: HumanUser, http: Request
) -> ApprovalBackup:
    """Name one user key that may also resolve the approvals of the caller's sessions.

    It replaces an earlier backup. The backup sees and resolves those approvals only; the
    sessions, their audit, risk and findings stay the owner's. An agent or admin key, or the
    caller's own, cannot be named.
    """
    if request.backup == principal.name or not http.app.state.auth.is_user(request.backup):
        raise HTTPException(status_code=422, detail="backup must name another configured user key")
    return services.store.set_approval_backup(principal.name, request.backup)


@router.delete("/backup", status_code=204)
async def revoke_approval_backup(services: Services, principal: HumanUser) -> Response:
    try:
        services.store.revoke_approval_backup(principal.name)
    except LookupError as error:
        raise HTTPException(status_code=404, detail=str(error)) from error
    return Response(status_code=204)


@router.get("/backup/history", response_model=list[ApprovalBackup])
async def approval_backup_history(services: Services, principal: HumanUser) -> list[ApprovalBackup]:
    """Every backup the caller named, with when it was named and revoked."""
    return services.store.approval_backup_history(principal.name)


@router.get("/{approval_id}", response_model=Approval)
async def get_approval(approval_id: UUID, services: Services, principal: AgentOrUser) -> Approval:
    """The agent polls this while it waits (FR-9.2). A human sees it only as the session owner."""
    approval = services.store.get_approval(approval_id)
    session = services.store.get_session(approval.session_id) if approval else None
    if approval is None or not (
        agent_may_use(session, principal)
        if principal.role is Role.AGENT
        else may_resolve(session, principal, services)
    ):
        raise HTTPException(status_code=404, detail="Approval not found")
    return approval


@router.get("/{approval_id}/action", response_model=ApprovalAction)
async def get_approval_action(approval: ApproverApproval, services: Services) -> ApprovalAction:
    """The escalated call behind an approval, for the owner or their backup approver: the tool,
    the reasons and the arguments as the audit log recorded them (sensitive values redacted).
    A backup sees this call only, not the rest of the session's audit."""
    session = services.store.get_session(approval.session_id)
    record = services.store.escalated_call(approval.session_id, approval.action_id)
    if record is None or session is None:
        raise HTTPException(status_code=404, detail="Approval not found")
    return ApprovalAction(
        approval_id=approval.approval_id,
        action_id=approval.action_id,
        session_id=approval.session_id,
        owner=session.owner,
        tool_name=record.tool_name,
        reason_codes=tuple(record.reason_codes),
        safe_parameters=record.safe_parameters,
    )


@router.post("/{approval_id}/resolve", response_model=Approval)
async def resolve_approval(
    approval: ApproverApproval, request: ApprovalResolve, services: Services, principal: HumanUser
) -> Approval:
    """Decision by the session owner (FR-10.4) or their backup approver (ASGP-85), recorded as
    ``resolved_by``. Agent keys are rejected (403), and every other human key, an
    administrator's included, gets 404. Only pending approvals can be resolved: a BLOCK never
    creates one, so no one can approve a block."""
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
