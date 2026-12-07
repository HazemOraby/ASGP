"""ASGP-80: document the shared storage for operational counters."""

from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
DEPLOYMENT = (ROOT / "docs" / "DEPLOYMENT.md").read_text(encoding="utf-8")
LIMITATIONS = (ROOT / "docs" / "LIMITATIONS.md").read_text(encoding="utf-8")


def test_metrics_document_shared_redis_and_database_counter_backends() -> None:
    assert "ASGP_RATE_LIMIT_BACKEND=redis" in DEPLOYMENT
    assert "atomic database counters" in DEPLOYMENT
    assert "share values across workers" in DEPLOYMENT
    assert "ASGP_RATE_LIMIT_BACKEND=redis" in LIMITATIONS
    assert "the counters reset on restart" not in LIMITATIONS
