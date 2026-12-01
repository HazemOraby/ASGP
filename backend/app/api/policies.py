from datetime import UTC, datetime

from fastapi import APIRouter, HTTPException
from sqlalchemy.exc import IntegrityError

from app.api.dependencies import Services
from app.core.auth import HumanUser, Role
from app.domain.policies import Policy, PolicyCreate, PolicyEffect, PolicyScope

router = APIRouter(prefix="/policies", tags=["policies"])


@router.post("", response_model=Policy, status_code=201)
async def create_policy(
    request: PolicyCreate,
    services: Services,
    principal: HumanUser,
    scope: PolicyScope | None = None,
) -> Policy:
    """Create a deny policy or a pre-approval.

    Deny: an administrator's policy is global unless ``scope=own`` is given (FR-6.2). A user's
    rule is always their own and applies only to their own sessions (FR-6.3).

    Pre-approval: always the caller's own, only for a tool the administrator marked
    pre-approvable, and with an expiry in the future (FR-6.4); otherwise 422.

    The owner comes from the caller's key, never from the request body.
    """
    if request.effect is PolicyEffect.PREAPPROVE:
        if scope is PolicyScope.GLOBAL:
            raise HTTPException(status_code=422, detail="A pre-approval is never global")
        tool = services.store.get_tool(request.tool_name or "")
        if tool is None or not tool.preapprovable:
            raise HTTPException(status_code=422, detail="This tool is not pre-approvable")
        if request.expires_at is None or request.expires_at <= datetime.now(UTC):
            raise HTTPException(status_code=422, detail="expires_at must be in the future")
        scope = PolicyScope.OWN
    elif scope is None:
        scope = PolicyScope.GLOBAL if principal.role is Role.ADMIN else PolicyScope.OWN
    if scope is PolicyScope.GLOBAL and principal.role is not Role.ADMIN:
        raise HTTPException(
            status_code=403, detail="Only an administrator may create a global policy"
        )
    owner = None if scope is PolicyScope.GLOBAL else principal.name
    try:
        return services.store.create_policy(request, owner=owner)
    except IntegrityError as error:
        raise HTTPException(status_code=409, detail="Policy name already exists") from error


@router.get("", response_model=list[Policy])
async def list_policies(services: Services, principal: HumanUser) -> list[Policy]:
    """The global policies plus the caller's own rules; other users' rules are not shown."""
    return services.store.list_policies(owner=principal.name)
