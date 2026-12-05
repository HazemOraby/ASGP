import re
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from app.domain.actions import ActionRequest
from app.domain.policies import Policy, PolicyEffect, PolicyOperator, PolicyRule
from app.domain.sessions import Session
from app.domain.tools import ToolDefinition


@dataclass(frozen=True)
class PolicyResult:
    allowed: bool
    code: str
    message: str


_UNSUPPORTED = object()


def _string_values(value: Any) -> list[str] | object:
    """Return the string values of a boundary parameter, or _UNSUPPORTED (fail closed)."""
    if value is None:
        return []
    if isinstance(value, str):
        return [value]
    if isinstance(value, (list, tuple)) and len(value) <= 100:
        if all(isinstance(item, str) for item in value):
            return list(value)
    return _UNSUPPORTED


def _inside_roots(requested: str, roots: Iterable[str]) -> bool:
    candidate = Path(requested)
    if not candidate.is_absolute():
        # A relative path means whatever the tool's working directory makes of it, which ASGP
        # can't see: refuse it rather than guess the root it is relative to (ASGP-74).
        return False
    for root_text in roots:
        root = Path(root_text).resolve()
        target = candidate.resolve()
        if target == root or root in target.parents:
            return True
    return False


# One destination value never holds several destinations: these characters end a match.
_DESTINATION_SEPARATORS = re.compile(r"[\s,;<>]")
_DESTINATION_SPLIT = re.compile(r"[\s,;<>]+")


def _single_destination_allowed(value: str, entries: set[str]) -> bool:
    folded = value.casefold()
    if folded in entries:
        return True
    if "://" in folded:
        if folded.count("://") != 1:
            return False
        host = (urlsplit(folded).hostname or "").casefold()
        return bool(host) and host in entries
    if folded.count("@") == 1 and not folded.startswith("@"):
        local, domain = folded.split("@")
        return bool(local) and f"@{domain}" in entries
    return False


def _destination_allowed(value: str, allowed: Iterable[str]) -> bool:
    """Every destination inside one value must be allowed; anything malformed fails closed."""
    entries = {item.strip().casefold() for item in allowed if item.strip()}
    if not entries:
        return False
    stripped = value.strip()
    if not stripped:
        return False
    parts = _DESTINATION_SPLIT.split(stripped)
    if any(not part for part in parts):
        return False
    return all(_single_destination_allowed(part, entries) for part in parts)


def _pattern_matches(pattern: str, value: str) -> bool:
    """Case-insensitive match where "*" stands for any run of characters.

    Nothing else is special, and there is no regular expression, so a long value cannot make
    the match slow.
    """
    pattern, value = pattern.strip().casefold(), value.strip().casefold()
    if not value or _DESTINATION_SEPARATORS.search(value):
        return False
    first, *rest = pattern.split("*")
    if not rest:
        return value == first
    *middle, last = rest
    if len(value) < len(first) + len(last):
        return False
    if not value.startswith(first) or not value.endswith(last):
        return False
    position, end = len(first), len(value) - len(last)
    for part in middle:
        found = value.find(part, position, end)
        if found < 0:
            return False
        position = found + len(part)
    return True


class PermissionPolicy:
    """Deterministic rules layer: scope, boundaries, deny policies and owner pre-approvals."""

    def evaluate(
        self,
        session: Session,
        action: ActionRequest,
        policies: list[Policy],
        tool: ToolDefinition | None = None,
    ) -> PolicyResult:
        tool_name = action.tool_name
        if tool_name in session.forbidden_tools:
            return PolicyResult(False, "TOOL_EXPLICITLY_FORBIDDEN", "Tool is explicitly forbidden.")
        if tool_name not in session.allowed_tools:
            return PolicyResult(False, "TOOL_OUTSIDE_SCOPE", "Tool is outside the allowed scope.")
        boundary_failure = self._check_boundaries(
            session, action.parameters, tool or ToolDefinition(name=tool_name)
        )
        if boundary_failure:
            return boundary_failure
        for policy in policies:
            if not policy.enabled or policy.effect is not PolicyEffect.DENY:
                continue
            if policy.tool_name is not None and policy.tool_name != tool_name:
                continue
            if all(self._matches(rule, action.parameters) for rule in policy.rules):
                return PolicyResult(
                    False, f"POLICY_{policy.name}", "A structured deny policy matched."
                )
        return PolicyResult(True, "TOOL_ALLOWED", "Tool is allowed by session permissions.")

    def preapproved(
        self,
        session: Session,
        action: ActionRequest,
        tool: ToolDefinition,
        policies: list[Policy],
        *,
        now: datetime | None = None,
    ) -> Policy | None:
        """The session owner's first live pre-approval that covers this call, else None.

        "Covers" means: the tool is pre-approvable, the pre-approval belongs to the session
        owner, names this tool, has not expired, and every destination of the call matches its
        pattern. A call with no destination, or with one that is not plain text, is never
        covered (FR-6.4, FR-7.10). This only finds the policy; the pipeline decides whether a
        pre-approval may be used at all.
        """
        if session.owner is None or not tool.preapprovable:
            return None
        destinations = self._destinations(action.parameters, tool)
        if not destinations:
            return None
        moment = now or datetime.now(UTC)
        for policy in policies:
            if (
                not policy.enabled
                or policy.effect is not PolicyEffect.PREAPPROVE
                or policy.owner != session.owner
                or policy.tool_name != action.tool_name
                or policy.destination_pattern is None
                or policy.expires_at is None
                or policy.expires_at <= moment
            ):
                continue
            if all(_pattern_matches(policy.destination_pattern, value) for value in destinations):
                return policy
        return None

    @staticmethod
    def _destinations(parameters: dict[str, Any], tool: ToolDefinition) -> list[str]:
        """Every destination value of the call; empty if any of them is not plain text."""
        names = {name.casefold() for name in tool.effective_destination_parameters}
        found: list[str] = []
        for key, raw in parameters.items():
            if key.casefold() not in names:
                continue
            values = _string_values(raw)
            if values is _UNSUPPORTED:
                return []
            found.extend(values)
        return found

    @staticmethod
    def _check_boundaries(
        session: Session, parameters: dict[str, Any], tool: ToolDefinition
    ) -> PolicyResult | None:
        """Every path/destination parameter must sit inside an explicit allow-list.

        Empty allow-lists deny (fail closed) instead of skipping the check.
        """
        path_names = {name.casefold() for name in tool.effective_path_parameters}
        destination_names = {name.casefold() for name in tool.effective_destination_parameters}
        for key, raw in parameters.items():
            folded = key.casefold()
            if folded in path_names:
                values = _string_values(raw)
                if values is _UNSUPPORTED:
                    return PolicyResult(
                        False, "UNSUPPORTED_BOUNDARY_VALUE", f"Parameter '{key}' is not a path."
                    )
                if values and not session.allowed_paths:
                    return PolicyResult(
                        False,
                        "PATH_BOUNDARY_NOT_CONFIGURED",
                        "The session has no allowed paths for this path parameter.",
                    )
                for value in values:
                    if not Path(value).is_absolute():
                        return PolicyResult(
                            False,
                            "PATH_NOT_ABSOLUTE",
                            "Use an absolute path: a relative one depends on the tool's "
                            "working directory.",
                        )
                    if not _inside_roots(value, session.allowed_paths):
                        return PolicyResult(
                            False, "PATH_OUTSIDE_BOUNDARY", "Path is outside allowed roots."
                        )
            if folded in destination_names:
                values = _string_values(raw)
                if values is _UNSUPPORTED:
                    return PolicyResult(
                        False,
                        "UNSUPPORTED_BOUNDARY_VALUE",
                        f"Parameter '{key}' is not a destination.",
                    )
                if values and not session.allowed_destinations:
                    return PolicyResult(
                        False,
                        "DESTINATION_BOUNDARY_NOT_CONFIGURED",
                        "The session has no allowed destinations for this parameter.",
                    )
                for value in values:
                    if not _destination_allowed(value, session.allowed_destinations):
                        return PolicyResult(
                            False, "DESTINATION_OUTSIDE_BOUNDARY", "Destination is not allowed."
                        )
        return None

    @staticmethod
    def _value(parameters: dict[str, Any], field: str) -> Any:
        value: Any = parameters
        for part in field.split("."):
            if not isinstance(value, dict) or part not in value:
                return None
            value = value[part]
        return value

    def _matches(self, rule: PolicyRule, parameters: dict[str, Any]) -> bool:
        actual, expected = self._value(parameters, rule.field), rule.value
        operations = {
            PolicyOperator.EQUALS: lambda: actual == expected,
            PolicyOperator.NOT_EQUALS: lambda: actual != expected,
            PolicyOperator.CONTAINS: lambda: (
                expected in actual if isinstance(actual, (str, list, tuple)) else False
            ),
            PolicyOperator.IN: lambda: (
                actual in expected if isinstance(expected, (list, tuple, set)) else False
            ),
            PolicyOperator.NOT_IN: lambda: (
                actual not in expected if isinstance(expected, (list, tuple, set)) else False
            ),
            PolicyOperator.MATCHES: lambda: (
                bool(re.fullmatch(expected, actual))
                if isinstance(actual, str) and isinstance(expected, str)
                else False
            ),
            PolicyOperator.GREATER_THAN: lambda: actual > expected,
            PolicyOperator.LESS_THAN: lambda: actual < expected,
        }
        try:
            return bool(operations[rule.operator]())
        except (TypeError, ValueError):
            return False
