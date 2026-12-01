import re
from enum import StrEnum
from typing import Any
from uuid import UUID, uuid4

from pydantic import (
    AwareDatetime,
    BaseModel,
    ConfigDict,
    Field,
    field_validator,
    model_validator,
)


class PolicyOperator(StrEnum):
    EQUALS = "equals"
    NOT_EQUALS = "not_equals"
    CONTAINS = "contains"
    IN = "in"
    NOT_IN = "not_in"
    MATCHES = "matches"
    GREATER_THAN = "greater_than"
    LESS_THAN = "less_than"


class PolicyEffect(StrEnum):
    DENY = "deny"
    # A user's standing approval for one pre-approvable tool and a destination pattern (FR-6.4).
    PREAPPROVE = "preapprove"


class PolicyScope(StrEnum):
    """Who a policy applies to: every session (administrator) or the creator's own sessions."""

    GLOBAL = "global"
    OWN = "own"


class PolicyRule(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    field: str = Field(min_length=1, max_length=120, pattern=r"^[a-zA-Z][a-zA-Z0-9_.-]*$")
    operator: PolicyOperator
    value: Any

    @field_validator("value")
    @classmethod
    def validate_value(cls, value: Any, info: Any) -> Any:
        if info.data.get("operator") is PolicyOperator.MATCHES:
            if not isinstance(value, str) or len(value) > 120:
                raise ValueError("matches requires a string pattern of at most 120 characters")
            if re.search(r"\([^)]*[+*][^)]*\)[+*]", value):
                raise ValueError("nested regex quantifiers are not allowed")
            re.compile(value)
        return value


# A destination pattern needs this many characters besides "*": "*" alone approves everything.
MIN_PATTERN_LITERALS = 3


class PolicyCreate(BaseModel):
    """A deny policy (rules) or a pre-approval (tool + destination pattern + expiry)."""

    model_config = ConfigDict(extra="forbid")

    name: str = Field(min_length=2, max_length=120, pattern=r"^[A-Z][A-Z0-9_]*$")
    effect: PolicyEffect
    tool_name: str | None = Field(default=None, max_length=120)
    rules: tuple[PolicyRule, ...] = ()
    enabled: bool = True
    # Pre-approvals only. "*" stands for any run of characters; matching ignores case.
    destination_pattern: str | None = Field(default=None, max_length=200)
    expires_at: AwareDatetime | None = None

    @field_validator("destination_pattern")
    @classmethod
    def validate_destination_pattern(cls, value: str | None) -> str | None:
        if value is None:
            return None
        value = value.strip()
        if len(value.replace("*", "")) < MIN_PATTERN_LITERALS:
            raise ValueError(
                f"destination_pattern needs at least {MIN_PATTERN_LITERALS} characters besides '*'"
            )
        return value

    @model_validator(mode="after")
    def validate_shape(self) -> "PolicyCreate":
        if self.effect is PolicyEffect.DENY:
            if not self.rules:
                raise ValueError("A deny policy needs at least one rule")
            if self.destination_pattern is not None or self.expires_at is not None:
                raise ValueError("destination_pattern and expires_at belong to pre-approvals only")
        else:
            if self.rules:
                raise ValueError("A pre-approval has no rules")
            if not self.tool_name or self.destination_pattern is None or self.expires_at is None:
                raise ValueError(
                    "A pre-approval needs tool_name, destination_pattern and expires_at"
                )
        return self


class Policy(PolicyCreate):
    policy_id: UUID = Field(default_factory=uuid4)
    # None = global policy. Set from the caller's key, never from the request body.
    owner: str | None = None
