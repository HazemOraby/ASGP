from datetime import UTC, datetime
from enum import StrEnum
from uuid import UUID, uuid4

from pydantic import BaseModel, ConfigDict, Field, model_validator


class SessionStatus(StrEnum):
    ACTIVE = "active"
    REVOKED = "revoked"


class SessionCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    intent: str = Field(min_length=3, max_length=2_000)
    allowed_tools: frozenset[str] = Field(min_length=1)
    forbidden_tools: frozenset[str] = Field(default_factory=frozenset)
    allowed_paths: tuple[str, ...] = ()
    allowed_destinations: frozenset[str] = Field(default_factory=frozenset)
    # The agent API key (by name) that may use this session; others are refused (ASGP-74).
    agent: str | None = Field(default=None, min_length=1, max_length=120)

    @model_validator(mode="after")
    def permissions_must_not_conflict(self) -> "SessionCreate":
        overlap = self.allowed_tools & self.forbidden_tools
        if overlap:
            raise ValueError(f"Tools cannot be both allowed and forbidden: {sorted(overlap)}")
        return self


class Session(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    session_id: UUID = Field(default_factory=uuid4)
    intent: str
    allowed_tools: frozenset[str]
    forbidden_tools: frozenset[str]
    allowed_paths: tuple[str, ...] = ()
    allowed_destinations: frozenset[str] = Field(default_factory=frozenset)
    anchor_version: int = Field(default=1, ge=1)
    risk_score: int = Field(default=0, ge=0, le=100)
    intent_anchor_hash: str = Field(min_length=64, max_length=64)
    status: SessionStatus = SessionStatus.ACTIVE
    status_reason: str | None = None
    requires_intent_token: bool = False
    confirmed_by: str | None = None
    # Principal name of the user who created the session or confirmed its draft (FR-3.2).
    owner: str | None = None
    # The agent API key bound to the session (ASGP-74); None = any agent key.
    agent: str | None = None
    created_at: datetime = Field(default_factory=lambda: datetime.now(UTC))


class IntentAnchorUpdate(SessionCreate):
    expected_current_version: int = Field(ge=1)

    @model_validator(mode="after")
    def agent_is_fixed(self) -> "IntentAnchorUpdate":
        if self.agent is not None:
            raise ValueError("The session's agent is set when it is created and cannot change")
        return self
