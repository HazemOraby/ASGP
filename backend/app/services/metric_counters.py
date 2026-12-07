"""Shared Redis counters for metrics that must span API workers and restarts."""

from __future__ import annotations

from typing import Any, Protocol

SHARED_METRIC_COUNTERS = frozenset(
    {
        "rate_limit_rejections:verify",
        "rate_limit_rejections:auth_fail",
        "audit_check_failures",
    }
)


class MetricCounterStore(Protocol):
    def increment_metric_counter(self, name: str) -> None: ...

    def metric_counter_values(self, prefix: str) -> dict[str, int]: ...


class RedisMetricCounterStore:
    """Atomic Redis counters for the operational metrics required across workers."""

    def __init__(self, url: str, *, client: Any | None = None) -> None:
        if client is None:
            try:
                import redis
            except ImportError as error:
                raise RuntimeError("Install asgp-backend[redis] for Redis metrics") from error
            client = redis.Redis.from_url(url, socket_connect_timeout=2, socket_timeout=2)
        self._client = client

    def increment_metric_counter(self, name: str) -> None:
        if name not in SHARED_METRIC_COUNTERS:
            raise ValueError(f"Unsupported shared metric counter: {name!r}")
        self._client.incr(f"asgp:metrics:{name}")

    def metric_counter_values(self, prefix: str) -> dict[str, int]:
        names = sorted(name for name in SHARED_METRIC_COUNTERS if name.startswith(prefix))
        if not names:
            return {}
        values = self._client.mget([f"asgp:metrics:{name}" for name in names])
        return {
            name: int(value) if value is not None else 0
            for name, value in zip(names, values, strict=True)
        }
