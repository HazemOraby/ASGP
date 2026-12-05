from uuid import UUID

from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel, ValidationError

from app.api.dependencies import OwnedSession, Services
from app.core.auth import AgentOrUser, AuthConfig, HumanUser, Principal, Role
from app.domain.intents import (
    ConfirmedIntent,
    IntentDraft,
    IntentDraftConfirm,
    IntentDraftCreate,
    IntentToken,
)
from app.services.intent_service import DraftNotFound, NoAllowedTools

router = APIRouter(prefix="/intents", tags=["intents"])


class PublicKeyEntry(BaseModel):
    kid: str
    algorithm: str = "Ed25519"
    public_key: str


class PublicKey(BaseModel):
    algorithm: str = "Ed25519"
    kid: str
    public_key: str
    keys: tuple[PublicKeyEntry, ...] = ()


DRAFT_NOT_FOUND = "Draft not found"


def _draft_owner(request: IntentDraftCreate, principal: Principal, auth: AuthConfig) -> str:
    """The human who must confirm a new draft (ASGP-54).

    A human key drafts for itself. An agent key must name the human in ``owner``, and that name
    must belong to a configured ``user`` or ``admin`` key, so the draft cannot be left without
    anyone able to confirm it.
    """
    if principal.role is not Role.AGENT:
        if request.owner is not None and request.owner != principal.name:
            raise HTTPException(
                status_code=422, detail="A user can only create drafts for themselves"
            )
        return principal.name
    if request.owner is None:
        raise HTTPException(
            status_code=422,
            detail="owner is required when an agent creates a draft: name the user who confirms it",
        )
    if not auth.is_human(request.owner):
        raise HTTPException(status_code=422, detail="owner must name a configured user key")
    return request.owner


def _readable_draft(draft_id: UUID, services: Services, principal: Principal) -> IntentDraft:
    """The draft, for its owner or for the agent that created it. Everyone else gets 404."""
    try:
        draft = services.intents.get_draft(draft_id)
    except DraftNotFound as error:
        raise HTTPException(status_code=404, detail=DRAFT_NOT_FOUND) from error
    is_owner = draft.owner is not None and draft.owner == principal.name
    is_creating_agent = principal.role is Role.AGENT and draft.created_by == principal.name
    if not (is_owner or is_creating_agent):
        raise HTTPException(status_code=404, detail=DRAFT_NOT_FOUND)
    return draft


def _owned_draft(draft_id: UUID, services: Services, principal: Principal) -> IntentDraft:
    """The draft, only for its owner (confirm and reject). Every other key gets 404."""
    draft = _readable_draft(draft_id, services, principal)
    if draft.owner != principal.name:
        raise HTTPException(status_code=404, detail=DRAFT_NOT_FOUND)
    return draft


@router.post("/drafts", response_model=IntentDraft, status_code=201)
def create_draft(
    request: IntentDraftCreate, services: Services, principal: AgentOrUser, http: Request
) -> IntentDraft:
    """Draft a least-privilege scope for a request. Nothing is authorized until a human confirms."""
    owner = _draft_owner(request, principal, http.app.state.auth)
    return services.intents.create_draft(request, created_by=principal.name, owner=owner)


@router.get("/drafts", response_model=list[IntentDraft])
def list_drafts(services: Services, principal: HumanUser) -> list[IntentDraft]:
    """List only the drafts owned by the caller."""
    return services.store.list_drafts(principal.name)


@router.get("/drafts/{draft_id}", response_model=IntentDraft)
def get_draft(draft_id: UUID, services: Services, principal: AgentOrUser) -> IntentDraft:
    """Owner-only, except that the agent that created the draft may follow its status."""
    return _readable_draft(draft_id, services, principal)


@router.post("/drafts/{draft_id}/confirm", response_model=ConfirmedIntent, status_code=201)
def confirm_draft(
    draft_id: UUID,
    edits: IntentDraftConfirm,
    services: Services,
    principal: HumanUser,
    http: Request,
) -> ConfirmedIntent:
    """Human confirmation by the draft's owner: creates the session and the signed intent token."""
    draft = _owned_draft(draft_id, services, principal)
    # The agent key that drafted the scope is the only one that may use the session (ASGP-74).
    agent = draft.created_by if http.app.state.auth.is_agent(draft.created_by) else None
    try:
        return services.intents.confirm(draft_id, edits, confirmed_by=principal.name, agent=agent)
    except DraftNotFound as error:
        raise HTTPException(status_code=404, detail=DRAFT_NOT_FOUND) from error
    except ValidationError as error:
        detail = error.errors(include_url=False, include_input=False, include_context=False)
        raise HTTPException(status_code=422, detail=detail) from error
    except NoAllowedTools as error:
        raise HTTPException(status_code=422, detail=str(error)) from error
    except ValueError as error:
        raise HTTPException(status_code=409, detail=str(error)) from error


@router.post("/drafts/{draft_id}/reject", response_model=IntentDraft)
def reject_draft(draft_id: UUID, services: Services, principal: HumanUser) -> IntentDraft:
    _owned_draft(draft_id, services, principal)
    try:
        return services.intents.reject(draft_id, rejected_by=principal.name)
    except DraftNotFound as error:
        raise HTTPException(status_code=404, detail=DRAFT_NOT_FOUND) from error
    except ValueError as error:
        raise HTTPException(status_code=409, detail=str(error)) from error


@router.post("/sessions/{session_id}/token", response_model=IntentToken)
def issue_token(session: OwnedSession, services: Services) -> IntentToken:
    """Re-issue a token for the session's current anchor (owner only, FR-2.7)."""
    return services.intent_tokens.issue(session)


@router.get("/public-key", response_model=PublicKey)
def public_key(services: Services) -> PublicKey:
    tokens = services.intent_tokens
    return PublicKey(
        kid=tokens.current_kid,
        public_key=tokens.public_key_b64,
        keys=tuple(
            PublicKeyEntry(
                kid=entry.kid,
                algorithm=entry.algorithm,
                public_key=entry.public_key_b64,
            )
            for entry in tokens.active_public_keys
        ),
    )
