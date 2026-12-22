"""ASGP-99: the gateway must wait longer than the backend's slowest stage."""

from app.core.config import Settings
from asgp_gateway.config import ASGPConnection


def test_gateway_request_timeout_outlasts_the_judge_and_the_classifier() -> None:
    fields = Settings.model_fields
    worst = fields["judge_timeout_seconds"].default + fields["injection_timeout_seconds"].default
    assert ASGPConnection.model_fields["timeout_seconds"].default > worst + 5
