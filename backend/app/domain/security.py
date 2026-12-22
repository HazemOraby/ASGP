from datetime import datetime
from enum import StrEnum
from uuid import UUID, uuid4

from pydantic import BaseModel, ConfigDict, Field


class FindingKind(StrEnum):
    INTENT_ALIGNMENT = "intent_alignment"
    PROMPT_INJECTION = "prompt_injection"
    BEHAVIOR = "behavior"
    PROVIDER_FAILURE = "provider_failure"
    JUDGE = "judge"


class FindingSeverity(StrEnum):
    LOW = "low"
    MEDIUM = "medium"
    HIGH = "high"
    CRITICAL = "critical"


class SecurityFinding(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    finding_id: UUID = Field(default_factory=uuid4)
    kind: FindingKind
    code: str = Field(pattern=r"^[A-Z][A-Z0-9_]*$", max_length=100)
    severity: FindingSeverity
    confidence: float = Field(ge=0, le=1)
    evidence: str = Field(min_length=1, max_length=500)
    risk_delta: int = Field(ge=0, le=100)
    # Set on findings read back for a session: where quarantined content came from (None for a
    # tool call's own findings) and when (ASGP-98).
    source: str | None = Field(default=None, max_length=200)
    created_at: datetime | None = None


class ContentScanRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    content: str = Field(min_length=1, max_length=100_000)
    source: str = Field(default="unknown", max_length=120)


class ContentScanResult(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    suspicious: bool
    max_confidence: float = Field(ge=0, le=1)
    findings: tuple[SecurityFinding, ...]


class ContentDisposition(StrEnum):
    CLEAN = "clean"
    QUARANTINED = "quarantined"


class ContentIngressRequest(ContentScanRequest):
    session_id: UUID


class ContentIngressResult(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    disposition: ContentDisposition
    safe_content: str | None = None
    max_confidence: float = Field(ge=0, le=1)
    findings: tuple[SecurityFinding, ...]
