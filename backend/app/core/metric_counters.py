"""Interfaces for process-independent operational metric counters."""

from typing import Protocol


class MetricCounterStore(Protocol):
    def increment_metric_counter(self, name: str, amount: int = 1) -> None: ...

    def metric_counter_values(self, prefix: str) -> dict[str, int]: ...
