from fastapi import APIRouter, HTTPException
from sqlalchemy.exc import IntegrityError

from app.api.dependencies import Services
from app.core.auth import HumanUser, Role
from app.domain.policies import Policy, PolicyCreate, PolicyScope

router = APIRouter(prefix="/policies", tags=["policies"])


@router.post("", response_model=Policy, status_code=201)
async def create_policy(
    request: PolicyCreate,
    services: Services,
    principal: HumanUser,
    scope: PolicyScope | None = None,
) -> Policy:
    """Create a deny policy.

    An administrator's policy is global unless ``scope=own`` is given (FR-6.2). A user's rule is
    always their own and applies only to their own sessions (FR-6.3). The owner comes from the
    caller's key, never from the request body.
    """
    if scope is None:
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
