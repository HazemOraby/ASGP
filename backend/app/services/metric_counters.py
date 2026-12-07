"""Atomic persistence and bounded buffering for shared operational counters."""

from __future__ import annotations

import logging
import threading
from collections import Counter
from typing import Any

from sqlalchemy import select

from app.core.metric_counters import MetricCounterStore
from app.db.models import MetricCounterRecord
from app.db.session import Database

logger = logging.getLogger(__name__)

SHARED_METRIC_COUNTERS = frozenset(
    {
        "rate_limit_rejections:verify",
        "rate_limit_rejections:auth_fail",
        "audit_check_failures",
    }
)


class RedisMetricCounterStore:
    """Atomic Redis counters for the metrics shared across API workers."""

    def __init__(self, url: str, *, client: Any | None = None) -> None:
        if client is None:
            try:
                import redis
            except ImportError as error:
                raise RuntimeError("Install asgp-backend[redis] for Redis metrics") from error
            client = redis.Redis.from_url(url, socket_connect_timeout=2, socket_timeout=2)
        self._client = client

    def increment_metric_counter(self, name: str, amount: int = 1) -> None:
        if name not in SHARED_METRIC_COUNTERS:
            raise ValueError(f"Unsupported shared metric counter: {name!r}")
        if amount < 1:
            raise ValueError("Metric counter increments must be positive")
        self._client.incrby(f"asgp:metrics:{name}", amount)

    def metric_counter_values(self, prefix: str) -> dict[str, int]:
        names = sorted(name for name in SHARED_METRIC_COUNTERS if name.startswith(prefix))
        if not names:
            return {}
        values = self._client.mget([f"asgp:metrics:{name}" for name in names])
        return {
            name: int(value) if value is not None else 0
            for name, value in zip(names, values, strict=True)
        }


class DatabaseMetricCounterStore:
    """Persistent fallback; route selected high-volume counters to Redis if configured."""

    def __init__(
        self, database: Database, *, shared_store: MetricCounterStore | None = None
    ) -> None:
        self.database = database
        self.shared_store = shared_store

    def increment_metric_counter(self, name: str, amount: int = 1) -> None:
        if amount < 1:
            raise ValueError("Metric counter increments must be positive")
        if name in SHARED_METRIC_COUNTERS and self.shared_store is not None:
            self.shared_store.increment_metric_counter(name, amount)
            return

        dialect = self.database.engine.dialect.name
        if dialect == "sqlite":
            from sqlalchemy.dialects.sqlite import insert
        elif dialect == "postgresql":
            from sqlalchemy.dialects.postgresql import insert
        else:
            raise RuntimeError(f"Persistent metrics are unsupported for {dialect!r}")

        statement = insert(MetricCounterRecord).values(name=name, value=amount)
        statement = statement.on_conflict_do_update(
            index_elements=[MetricCounterRecord.name],
            set_={"value": MetricCounterRecord.value + amount},
        )
        with self.database.session() as db:
            db.execute(statement)
            db.commit()

    def metric_counter_values(self, prefix: str) -> dict[str, int]:
        with self.database.session() as db:
            rows = db.execute(
                select(MetricCounterRecord.name, MetricCounterRecord.value).where(
                    MetricCounterRecord.name.startswith(prefix)
                )
            ).all()
        values = {str(name): int(value) for name, value in rows}
        if self.shared_store is not None:
            values.update(self.shared_store.metric_counter_values(prefix))
        return values


class BufferedMetricCounterStore:
    """Batch local increments off request paths and flush them to shared storage."""

    def __init__(
        self,
        persistent_store: MetricCounterStore,
        *,
        flush_interval_seconds: float = 5.0,
    ) -> None:
        if flush_interval_seconds <= 0:
            raise ValueError("Metric flush interval must be positive")
        self._persistent_store = persistent_store
        self._flush_interval_seconds = flush_interval_seconds
        self._pending: Counter[str] = Counter()
        self._lock = threading.RLock()
        self._flush_lock = threading.Lock()
        self._stop = threading.Event()
        self._worker: threading.Thread | None = None
        self._closed = False
        self._failure_logged = False

    def increment_metric_counter(self, name: str, amount: int = 1) -> None:
        if amount < 1:
            raise ValueError("Metric counter increments must be positive")
        with self._lock:
            if self._closed:
                raise RuntimeError("Metric counter store is closed")
            self._pending[name] += amount
            if self._worker is None:
                worker = threading.Thread(
                    target=self._run,
                    name="asgp-metric-counter-flush",
                    daemon=True,
                )
                try:
                    worker.start()
                except RuntimeError as error:
                    self._report_failure("start", error)
                else:
                    self._worker = worker

    def metric_counter_values(self, prefix: str) -> dict[str, int]:
        # Serialize reads with flushes so a delta cannot disappear between the
        # persistent read and merging this worker's still-pending increments.
        with self._flush_lock:
            try:
                values = self._persistent_store.metric_counter_values(prefix)
            except Exception as error:
                self._report_failure("read", error)
                values = {}
            else:
                self._clear_failure()

            with self._lock:
                for name, amount in self._pending.items():
                    if name.startswith(prefix):
                        values[name] = values.get(name, 0) + amount
            return values

    def flush(self) -> bool:
        """Persist one coalesced delta per counter; keep failed deltas for retry."""
        with self._flush_lock:
            with self._lock:
                batch = list(self._pending.items())
                self._pending.clear()

            for index, (name, amount) in enumerate(batch):
                try:
                    self._persistent_store.increment_metric_counter(name, amount)
                except Exception as error:
                    with self._lock:
                        for pending_name, pending_amount in batch[index:]:
                            self._pending[pending_name] += pending_amount
                    self._report_failure("flush", error)
                    return False

            if batch:
                self._clear_failure()
            return True

    def close(self) -> bool:
        """Stop periodic flushing and make one final best-effort flush."""
        with self._lock:
            self._closed = True
            worker = self._worker
            self._stop.set()
        if worker is not None:
            worker.join()
        return self.flush()

    def _run(self) -> None:
        while not self._stop.wait(self._flush_interval_seconds):
            self.flush()

    def _report_failure(self, operation: str, error: Exception) -> None:
        with self._lock:
            if self._failure_logged:
                return
            self._failure_logged = True
        logger.warning(
            "Shared metric counter %s failed; pending deltas will be retried (%s).",
            operation,
            type(error).__name__,
        )

    def _clear_failure(self) -> None:
        with self._lock:
            self._failure_logged = False
