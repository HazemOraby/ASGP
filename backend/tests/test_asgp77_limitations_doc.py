"""Keep the facts stated in docs/LIMITATIONS.md in step with the code (ASGP-77)."""

from pathlib import Path

from app.core import browser_sessions
from app.core.config import Settings

LIMITATIONS = (Path(__file__).resolve().parents[2] / "docs" / "LIMITATIONS.md").read_text(
    encoding="utf-8"
)


def test_dashboard_session_facts_match_the_code() -> None:
    assert "localStorage" not in LIMITATIONS
    assert browser_sessions.TTL_SECONDS == 8 * 3600
    assert "lasts 8 hours" in LIMITATIONS


def test_request_limit_facts_match_the_defaults() -> None:
    defaults = Settings()
    assert defaults.max_request_body_bytes == 1_048_576
    assert "(1 MiB by default)" in LIMITATIONS
    assert defaults.request_timeout_seconds == 30
    assert "(30 s)" in LIMITATIONS


def test_open_gaps_point_to_their_issues() -> None:
    for issue in ("ASGP-76", "ASGP-80", "ASGP-83", "ASGP-85", "ASGP-87"):
        assert issue in LIMITATIONS, issue
