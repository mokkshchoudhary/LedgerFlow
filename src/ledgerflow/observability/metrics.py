"""API Prometheus metrics with bounded PostgreSQL and RabbitMQ collection."""

from __future__ import annotations

import threading
import time
from dataclasses import dataclass, field
from typing import Any

from prometheus_client import (
    CollectorRegistry,
    Counter,
    Histogram,
    disable_created_metrics,
    generate_latest,
)
from prometheus_client.core import CounterMetricFamily, GaugeMetricFamily, Metric
from sqlalchemy import text

from ledgerflow.config import Settings
from ledgerflow.messaging.broker import (
    RETRY_LEVELS,
    activity_queue,
    connection,
    resource_name,
    retry_queue,
    work_queue,
)

CACHE_SECONDS = 3.0
disable_created_metrics()
OPERATION_KINDS = ("capture", "refund", "payout")
WORKER_OUTCOMES = ("succeeded", "failed")
PROVIDER_RESULTS = ("started", "http_response", "http_error", "network_error", "invalid_response")
EXCEPTION_REASONS = (
    "amount_mismatch",
    "missing_at_provider",
    "missing_locally",
    "duplicate",
    "timing_pending",
    "conflicting_identity",
)


@dataclass
class DatabaseSnapshot:
    worker: list[tuple[str, str, int]] = field(default_factory=list)
    provider: list[tuple[str, str, int]] = field(default_factory=list)
    duplicates: list[tuple[str, int]] = field(default_factory=list)
    outbox_pending: int = 0
    outbox_oldest_seconds: float = 0.0
    unknown_count: int = 0
    unknown_oldest_seconds: float = 0.0
    exceptions: list[tuple[str, int]] = field(default_factory=list)
    reconciliation_difference_minor: int = 0
    invariant_violations: int = 0
    dead_letters_open: int = 0


def _database_snapshot(factory: Any) -> DatabaseSnapshot:
    snapshot = DatabaseSnapshot()
    with factory() as session:
        session.execute(text("SET LOCAL statement_timeout = '1500ms'"))
        snapshot.worker = [
            (str(row.kind), str(row.outcome), int(row.count))
            for row in session.execute(
                text(
                    """SELECT o.kind, substring(a.action from 'operation\\.(.*)') AS outcome,
                              count(*) AS count
                       FROM audit_events a JOIN operations o ON o.id = a.object_id
                       WHERE a.object_type = 'operation'
                         AND a.action IN ('operation.succeeded', 'operation.failed')
                       GROUP BY o.kind, a.action ORDER BY o.kind, a.action"""
                )
            )
        ]
        worker_counts = {(kind, outcome): count for kind, outcome, count in snapshot.worker}
        snapshot.worker = [
            (kind, outcome, worker_counts.get((kind, outcome), 0))
            for kind in OPERATION_KINDS
            for outcome in WORKER_OUTCOMES
        ]
        snapshot.provider = [
            (str(row.kind), str(row.outcome), int(row.count))
            for row in session.execute(
                text(
                    """SELECT o.kind, d.outcome, count(*) AS count
                       FROM delivery_attempts d JOIN operations o ON o.id = d.operation_id
                       WHERE d.channel = 'provider_http'
                       GROUP BY o.kind, d.outcome ORDER BY o.kind, d.outcome"""
                )
            )
        ]
        provider_counts = {(kind, result): count for kind, result, count in snapshot.provider}
        snapshot.provider = [
            (kind, result, provider_counts.get((kind, result), 0))
            for kind in OPERATION_KINDS
            for result in PROVIDER_RESULTS
        ]
        duplicate_counts = session.execute(
            text(
                """SELECT 'callback' AS source, count(*) AS count
                     FROM callback_receipts WHERE result = 'duplicate'
                   UNION ALL
                   SELECT 'message' AS source, coalesce(sum(greatest(attempt_count - 1, 0)), 0)
                     FROM inbox_events"""
            )
        ).all()
        duplicate_counts_by_source = {str(row.source): int(row.count) for row in duplicate_counts}
        snapshot.duplicates = [
            (source, duplicate_counts_by_source.get(source, 0))
            for source in ("callback", "message")
        ]
        row = session.execute(
            text(
                """SELECT count(*) AS pending,
                          coalesce(extract(epoch FROM now() - min(created_at)), 0) AS oldest
                   FROM outbox_events WHERE published_at IS NULL"""
            )
        ).one()
        snapshot.outbox_pending = int(row.pending)
        snapshot.outbox_oldest_seconds = float(row.oldest)
        row = session.execute(
            text(
                """SELECT count(*) AS total,
                          coalesce(extract(epoch FROM now() - min(updated_at)), 0) AS oldest
                   FROM operations WHERE status = 'unknown'"""
            )
        ).one()
        snapshot.unknown_count = int(row.total)
        snapshot.unknown_oldest_seconds = float(row.oldest)
        snapshot.exceptions = [
            (str(row.reason), int(row.count))
            for row in session.execute(
                text(
                    """SELECT reason, count(*) AS count FROM reconciliation_exceptions
                       WHERE material AND status IN ('open', 'investigating')
                       GROUP BY reason ORDER BY reason"""
                )
            )
        ]
        exception_counts = {reason: count for reason, count in snapshot.exceptions}
        snapshot.exceptions = [
            (reason, exception_counts.get(reason, 0)) for reason in EXCEPTION_REASONS
        ]
        difference = session.execute(
            text(
                """SELECT difference_minor FROM reconciliation_runs
                   ORDER BY created_at DESC, id DESC LIMIT 1"""
            )
        ).scalar_one_or_none()
        snapshot.reconciliation_difference_minor = int(difference or 0)
        violations = session.execute(
            text(
                """SELECT count(*) FROM (
                     SELECT j.id FROM journals j LEFT JOIN postings p ON p.journal_id = j.id
                     GROUP BY j.id
                     HAVING count(p.id) < 2
                        OR coalesce(
                             sum(CASE WHEN p.side = 'debit' THEN p.amount_minor ELSE 0 END), 0
                           ) <> coalesce(
                             sum(CASE WHEN p.side = 'credit' THEN p.amount_minor ELSE 0 END), 0
                           )
                   ) invalid_journals"""
            )
        ).scalar_one()
        snapshot.invariant_violations = int(violations or 0)
        snapshot.dead_letters_open = int(
            session.execute(
                text("SELECT count(*) FROM dead_letters WHERE redriven_at IS NULL")
            ).scalar_one()
        )
    return snapshot


def _queue_snapshot(settings: Settings) -> list[tuple[str, int]]:
    queue_names = {
        "work": work_queue(settings),
        "activity": activity_queue(settings),
        "dead": resource_name("ledgerflow.dead.v1", settings),
        **{f"retry_{level}s": retry_queue(level, settings) for level in RETRY_LEVELS},
    }
    broker = connection(settings, connect_timeout=0.4)
    try:
        channel = broker.channel()
        values = []
        for label, queue_name in queue_names.items():
            result = channel.queue_declare(queue=queue_name, passive=True)
            values.append((label, int(result.method.message_count or 0)))
        channel.close()
        return values
    finally:
        if broker.is_open:
            broker.close()


class OperationalCollector:
    def __init__(self, factory: Any, settings: Settings):
        self.factory = factory
        self.settings = settings
        bind = getattr(factory, "kw", {}).get("bind")
        self.database_key = str(bind.url) if bind is not None else f"unbound:{id(factory)}"
        self.lock = threading.Lock()
        self.database_until = 0.0
        self.database_cache: DatabaseSnapshot | None = None
        self.queue_until = 0.0
        self.queue_cache: list[tuple[str, int]] | None = None
        self.invariant_high_water = 0

    def invalidate(self) -> None:
        with self.lock:
            self.database_until = 0
            self.queue_until = 0

    def _database(self) -> DatabaseSnapshot | None:
        now = time.monotonic()
        with self.lock:
            try:
                with self.factory() as session:
                    session.execute(text("SELECT 1"))
            except Exception:
                return None
            if self.database_cache is not None and now < self.database_until:
                return self.database_cache
            try:
                snapshot = _database_snapshot(self.factory)
            except Exception:
                self.database_cache = None
                self.database_until = 0
                return None
            self.invariant_high_water = max(
                self.invariant_high_water, snapshot.invariant_violations
            )
            snapshot.invariant_violations = self.invariant_high_water
            self.database_cache = snapshot
            self.database_until = now + CACHE_SECONDS
            return snapshot

    def _queues(self) -> list[tuple[str, int]] | None:
        now = time.monotonic()
        with self.lock:
            if self.queue_cache is not None and now < self.queue_until:
                return self.queue_cache
            try:
                snapshot = _queue_snapshot(self.settings)
            except Exception:
                self.queue_cache = None
                self.queue_until = 0
                return None
            self.queue_cache = snapshot
            self.queue_until = now + CACHE_SECONDS
            return snapshot

    def collect(self):
        db = self._database()
        queues = self._queues()
        if db is not None:
            worker = CounterMetricFamily(
                "ledgerflow_worker_operations_total",
                "Terminal operation transitions recorded in the application audit log.",
                labels=["kind", "outcome"],
            )
            for kind, outcome, count in db.worker:
                worker.add_metric([kind, outcome], count)
            yield worker

            outbox_oldest = GaugeMetricFamily(
                "ledgerflow_outbox_oldest_unpublished_seconds",
                "Age in seconds of the oldest unpublished outbox event.",
            )
            outbox_oldest.add_metric([], db.outbox_oldest_seconds)
            yield outbox_oldest
            outbox_pending = GaugeMetricFamily(
                "ledgerflow_outbox_pending", "Unpublished outbox event count."
            )
            outbox_pending.add_metric([], db.outbox_pending)
            yield outbox_pending

            provider = CounterMetricFamily(
                "ledgerflow_provider_attempts_total",
                "Persisted attempts made to the independent provider simulator.",
                labels=["kind", "result"],
            )
            for kind, result, count in db.provider:
                provider.add_metric([kind, result], count)
            yield provider

            duplicates = CounterMetricFamily(
                "ledgerflow_duplicates_suppressed_total",
                "Persisted duplicate deliveries suppressed by their idempotent consumer.",
                labels=["source"],
            )
            for source, count in db.duplicates:
                duplicates.add_metric([source], count)
            yield duplicates

            unknown = GaugeMetricFamily(
                "ledgerflow_operations_unknown", "Operations awaiting an authoritative result."
            )
            unknown.add_metric([], db.unknown_count)
            yield unknown
            unknown_age = GaugeMetricFamily(
                "ledgerflow_operations_unknown_oldest_seconds",
                "Age of the oldest operation with an unknown provider result.",
            )
            unknown_age.add_metric([], db.unknown_oldest_seconds)
            yield unknown_age

            exceptions = GaugeMetricFamily(
                "ledgerflow_reconciliation_open_exceptions",
                "Material reconciliation exceptions that are still open.",
                labels=["reason"],
            )
            for reason, count in db.exceptions:
                exceptions.add_metric([reason], count)
            yield exceptions
            difference = GaugeMetricFamily(
                "ledgerflow_reconciliation_difference_minor",
                "Signed provider-minus-application difference in pence for the newest run.",
            )
            difference.add_metric([], db.reconciliation_difference_minor)
            yield difference
            invariants = Metric(
                "ledgerflow_invariant_violations",
                "High-water count of unbalanced or incomplete journals observed by the API.",
                "counter",
            )
            invariants.add_sample("ledgerflow_invariant_violations", {}, db.invariant_violations)
            yield invariants
            dead_letters = GaugeMetricFamily(
                "ledgerflow_dead_letters_open", "Dead letters not yet redriven."
            )
            dead_letters.add_metric([], db.dead_letters_open)
            yield dead_letters
        if queues is not None:
            queue_metric = GaugeMetricFamily(
                "ledgerflow_queue_messages",
                "Ready messages in each declared RabbitMQ queue.",
                labels=["queue"],
            )
            for queue, count in queues:
                queue_metric.add_metric([queue], count)
            yield queue_metric


class ApiMetrics:
    def __init__(self, factory: Any, settings: Settings):
        self.registry = CollectorRegistry(auto_describe=False)
        self.requests = Counter(
            "ledgerflow_http_requests_total",
            "HTTP requests handled by the LedgerFlow API.",
            ("route", "method", "status_class"),
            registry=self.registry,
        )
        self.requests.labels(route="/metrics", method="GET", status_class="2xx")
        self.duration = Histogram(
            "ledgerflow_http_request_duration_seconds",
            "API request duration in seconds.",
            registry=self.registry,
        )
        self.collector = OperationalCollector(factory, settings)
        self.registry.register(self.collector)

    def invalidate(self) -> None:
        self.collector.invalidate()

    def observe_http(self, route: str, method: str, status: int, duration: float) -> None:
        status_class = f"{status // 100}xx" if status else "5xx"
        self.requests.labels(route=route, method=method, status_class=status_class).inc()
        self.duration.observe(duration)

    def render(self) -> bytes:
        # The contract intentionally names this counter without Prometheus client's optional suffix.
        output = generate_latest(self.registry)
        return output.replace(
            b"ledgerflow_invariant_violations_total", b"ledgerflow_invariant_violations"
        )
