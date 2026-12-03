"""Advisory checks against bypass (DESIGN.md §5, §10.1; ASGP-47).

An SDK integration protects only the tool calls that pass through it. A tool that was never
wrapped, a framework setting that skips the hook, or a custom graph node that calls tools itself
never reaches ASGP. The ``check_coverage`` helper of each adapter looks at an agent's
configuration and lists what ASGP does not see.

These checks reduce the bypass risk; they do not remove it. They inspect configuration, not
code: a node or callback that calls a tool directly, a tool added after the check, or a path
the check does not know about is not caught. ``ok`` therefore means "nothing unguarded was
found", never "no bypass is possible". The MCP gateway (process isolation) is the deployment
that removes this class of bypass.
"""

import logging
from collections.abc import Iterable
from dataclasses import dataclass
from typing import Any

logger = logging.getLogger("asgp_sdk")

MARKER = "__asgp_guard__"


def mark(obj: Any) -> Any:
    """Tag a callback or guardrail created by an ASGP adapter, so coverage checks can find it."""
    try:
        setattr(obj, MARKER, True)
    except (AttributeError, TypeError):  # pragma: no cover - objects that refuse attributes
        pass
    return obj


def is_marked(obj: Any) -> bool:
    return bool(getattr(obj, MARKER, False))


@dataclass(frozen=True)
class CoverageReport:
    """What an adapter found. Advisory: see the module docstring."""

    guarded: tuple[str, ...] = ()
    """Tools (or nodes) every call of which goes through ASGP."""
    unguarded: tuple[str, ...] = ()
    """Tools whose calls do not reach ASGP."""
    unchecked: tuple[str, ...] = ()
    """Places that may call tools without ASGP and that the check cannot see into."""
    notes: tuple[str, ...] = ()
    """Why each item above was reported, in plain words."""

    @property
    def ok(self) -> bool:
        """True when nothing unguarded or unchecked was found (not a proof of no bypass)."""
        return not self.unguarded and not self.unchecked

    def warn(self, log: logging.Logger = logger) -> "CoverageReport":
        """Log each finding as a warning and return the report (for one-line use)."""
        for note in self.notes:
            log.warning("ASGP coverage: %s", note)
        return self


def build_report(
    guarded: Iterable[str], unguarded: Iterable[str], unchecked: Iterable[str], notes: Iterable[str]
) -> CoverageReport:
    return CoverageReport(
        guarded=tuple(dict.fromkeys(guarded)),
        unguarded=tuple(dict.fromkeys(unguarded)),
        unchecked=tuple(dict.fromkeys(unchecked)),
        notes=tuple(notes),
    )
