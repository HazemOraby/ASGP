from datetime import datetime
from enum import StrEnum
from typing import Any
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field


class ApprovalStatus(StrEnum):
    PENDING = "pending"
    APPROVED = "approved"
    REJECTED = "rejected"
    EXPIRED = "expired"
    CONSUMED = "consumed"


class ApprovalResolution(StrEnum):
    APPROVED = "approved"
    REJECTED = "rejected"


class ApprovalResolve(BaseModel):
    model_config = ConfigDict(extra="forbid")

    resolution: ApprovalResolution


class ApprovalBackupSet(BaseModel):
    """Name the user key that may resolve the caller's approvals while they are away."""

    model_config = ConfigDict(extra="forbid")

    backup: str = Field(min_length=1, max_length=120)


class ApprovalBackup(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    owner: str
    backup: str
    created_at: datetime
    revoked_at: datetime | None = None


class ApprovalAction(BaseModel):
    """What an approver needs to decide: the escalated call as the audit log recorded it
    (arguments already redacted), for the owner or their backup approver (ASGP-85)."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    approval_id: UUID
    action_id: UUID
    session_id: UUID
    owner: str | None
    tool_name: str
    reason_codes: tuple[str, ...]
    safe_parameters: dict[str, Any]


class ApprovalConsume(BaseModel):
    model_config = ConfigDict(extra="forbid")

    action_id: UUID


class Approval(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    approval_id: UUID
    action_id: UUID
    session_id: UUID
    tool_name: str
    status: ApprovalStatus
    expires_at: datetime
    created_at: datetime
    resolved_at: datetime | None = None
    resolved_by: str | None = None
    reason_codes: tuple[str, ...] = ()
