"""AGENTS.md and CLAUDE.md give every coding agent the same rules (ASGP-104)."""

from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]


def test_agents_and_claude_instructions_are_the_same() -> None:
    """Only the title may differ: an agent that reads the older copy would follow older rules."""
    claude = (ROOT / "CLAUDE.md").read_text(encoding="utf-8").splitlines()
    agents = (ROOT / "AGENTS.md").read_text(encoding="utf-8").splitlines()
    assert agents[0].startswith("# ASGP") and claude[0].startswith("# ASGP")
    assert agents[1:] == claude[1:]
