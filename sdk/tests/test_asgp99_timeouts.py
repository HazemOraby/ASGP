"""ASGP-99: the SDK must wait longer than the backend's slowest stage.

The local LLM judge runs after the other stages, and intent drafting can call the same model. A
client that gives up first reports ASGP_UNAVAILABLE while the backend still records a decision.
"""

import inspect

from app.core.config import Settings
from asgp_sdk import ASGPClient, AsyncASGPClient
from asgp_sdk.client import DEFAULT_TIMEOUT_SECONDS


def backend_worst_case() -> float:
    fields = Settings.model_fields
    return fields["judge_timeout_seconds"].default + fields["injection_timeout_seconds"].default


def test_default_timeout_outlasts_the_judge_and_the_classifier() -> None:
    assert DEFAULT_TIMEOUT_SECONDS > backend_worst_case() + 5  # room for the other stages


def test_every_client_uses_the_shared_default() -> None:
    for client in (ASGPClient, AsyncASGPClient):
        default = inspect.signature(client.__init__).parameters["timeout_seconds"].default
        assert default == DEFAULT_TIMEOUT_SECONDS, client.__name__
        assert client("http://asgp.test", api_key="k").timeout_seconds == DEFAULT_TIMEOUT_SECONDS
