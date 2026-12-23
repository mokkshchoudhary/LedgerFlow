"""Durable, idempotent processor command consumer and provider recheck helpers."""

import hashlib
import json
import logging
import os
import secrets
import signal
from contextlib import suppress
from datetime import UTC, datetime, timedelta
from threading import Event
from typing import Any

import httpx
import pika
from opentelemetry.trace import SpanKind
from pydantic import BaseModel, ConfigDict, Field, ValidationError
from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert

from ledgerflow.config import Settings, get_settings
from ledgerflow.domain.transitions import (
    apply_provider_fact,
    lock_operation,
    record_investigation,
)
from ledgerflow.ids import new_id
from ledgerflow.messaging.broker import (
    RETRY_LEVELS,
    connection,
    dead_exchange,
    declare,
    retry_exchange,
    retry_routing_key,
    work_queue,
)
from ledgerflow.observability.heartbeat import record_heartbeat
from ledgerflow.observability.logging import (
    register_settings_secrets,
    reset_correlation_id,
    set_correlation_id,
)
from ledgerflow.observability.tracing import (
    configure_tracing,
    extract_trace_context,
    inject_current,
    make_linked_span,
    start_span,
)
from ledgerflow.persistence.db import make_engine, make_session_factory
from ledgerflow.persistence.models import (
    DeadLetter,
    InboxEvent,
    Operation,
)
from ledgerflow.workers.provider import resolve_provider_operation

CONSUMER = "processor-v1"
logger = logging.getLogger("ledgerflow.worker")
MAX_ATTEMPTS = 8
RECHECK_BUDGET = 8
RECHECK_STALE_AFTER = timedelta(seconds=30)


class Envelope(BaseModel):
    model_config = ConfigDict(extra="forbid")
    event_id: str = Field(pattern=r"^evt_[A-Za-z0-9_-]{1,36}$")
    type: str = Field(pattern=r"^payment\.(capture|refund|payout)\.requested$")
    schema_version: int = Field(ge=1, le=1)
    merchant_id: str = Field(min_length=5, max_length=40)
    operation_id: str = Field(min_length=5, max_length=40)
    correlation_id: str = Field(min_length=5, max_length=40)
    trace_context: dict[str, str] = Field(default_factory=dict)
    causation_id: str | None = Field(default=None, max_length=40)
    occurred_at: datetime
    payload: dict[str, Any]


def _crash(point: str) -> None:
    if os.getenv("LEDGERFLOW_TEST_MODE") == "true" and os.getenv("LEDGERFLOW_CRASH_POINT") == point:
        os._exit(91)


def _attempt_budget() -> int:
    if os.getenv("LEDGERFLOW_TEST_MODE") == "true":
        configured = os.getenv("LEDGERFLOW_TEST_MAX_ATTEMPTS")
        if configured and configured.isdigit():
            return max(1, min(int(configured), MAX_ATTEMPTS))
    return MAX_ATTEMPTS


def _safe_envelope(raw: Any) -> dict[str, Any]:
    if not isinstance(raw, dict):
        return {"payload": "redacted"}
    allowed: dict[str, Any] = {
        key: raw[key]
        for key in (
            "event_id",
            "type",
            "schema_version",
            "merchant_id",
            "operation_id",
            "correlation_id",
            "causation_id",
            "occurred_at",
        )
        if isinstance(raw.get(key), (str, int, type(None))) and len(str(raw[key])) <= 100
    }
    payload = raw.get("payload")
    if isinstance(payload, dict):
        allowed_payload: dict[str, str | int | None] = {}
        for key in (
            "payment_id",
            "provider_reference",
            "amount_minor",
            "currency",
            "payment_method",
            "refund_id",
            "payout_id",
            "original_reference",
        ):
            value = payload.get(key)
            if (
                key in payload
                and isinstance(value, (str, int, type(None)))
                and len(str(value)) <= 100
            ):
                allowed_payload[key] = value
        allowed["payload"] = allowed_payload
    else:
        allowed["payload"] = "redacted"
    trace_context = raw.get("trace_context")
    if isinstance(trace_context, dict):
        allowed["trace_context"] = {
            key: value
            for key, value in trace_context.items()
            if key in {"traceparent", "tracestate"} and isinstance(value, str) and len(value) <= 512
        }
    return allowed


def _process_delivery(
    factory,
    client: httpx.Client,
    envelope: Envelope,
    properties,
    redelivered: bool,
    dead_channel,
    settings: Settings,
) -> bool:
    headers = properties.headers or {}
    linked_retry = bool(headers.get("lf_retry")) or redelivered
    origin = envelope.trace_context or {
        key: value for key, value in headers.items() if key in {"traceparent", "tracestate"}
    }
    if linked_retry:
        scope = make_linked_span(
            "worker.retry",
            origin,
            attributes={"operation.kind": envelope.type.split(".")[1]},
        )
    else:
        context_carrier = {
            key: value for key, value in headers.items() if key in {"traceparent", "tracestate"}
        }
        if not context_carrier:
            context_carrier = origin
        scope = start_span(
            "worker.consume",
            parent=extract_trace_context(context_carrier),
            kind=SpanKind.CONSUMER,
            attributes={"operation.kind": envelope.type.split(".")[1]},
        )
    token = set_correlation_id(envelope.correlation_id)
    try:
        with scope:
            return process_envelope(
                factory,
                client,
                envelope,
                dead_channel=dead_channel,
                settings=settings,
                force_reclaim=redelivered,
            )
    finally:
        reset_correlation_id(token)


def _claim(factory, envelope: Envelope, *, force_reclaim: bool = False) -> tuple[bool, int, bool]:
    now = datetime.now(UTC)
    with factory.begin() as session:
        stmt = (
            insert(InboxEvent)
            .values(
                id=new_id("inb"),
                consumer=CONSUMER,
                event_id=envelope.event_id,
                state="started",
                attempt_count=1,
                lease_until=now + timedelta(seconds=60),
            )
            .on_conflict_do_nothing(index_elements=["consumer", "event_id"])
        )
        created = session.execute(stmt.returning(InboxEvent.id)).scalar_one_or_none()
        if created:
            return True, 1, False
        row = session.scalar(
            select(InboxEvent)
            .where(InboxEvent.consumer == CONSUMER, InboxEvent.event_id == envelope.event_id)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
        if row is None:
            return False, 0, True
        row.attempt_count += 1
        row.updated_at = now
        if row.state == "complete":
            return False, row.attempt_count, True
        if not force_reclaim and row.lease_until is not None and row.lease_until >= now:
            # A different delivery owns the live lease and will finish this event.
            return False, row.attempt_count, True
        row.lease_until = now + timedelta(seconds=60)
        row.state = "started"
        return True, row.attempt_count, False


def _set_inbox(factory, event_id: str, *, complete: bool) -> None:
    with factory.begin() as session:
        row = session.scalar(
            select(InboxEvent)
            .where(InboxEvent.consumer == CONSUMER, InboxEvent.event_id == event_id)
            .with_for_update()
        )
        if row is not None:
            row.state = "complete" if complete else "started"
            row.lease_until = None
            row.updated_at = datetime.now(UTC)


def _store_dead_letter(
    factory,
    raw: Any,
    reason: str,
    *,
    operation_id: str | None = None,
    channel=None,
) -> None:
    safe = _safe_envelope(raw)
    event_value = safe.get("event_id")
    event_id = event_value if isinstance(event_value, str) else "evt_unverified"
    if not event_id.startswith("evt_") or len(event_id) > 40:
        event_id = "evt_" + hashlib.sha256(str(event_id).encode()).hexdigest()[:32]
    operation: Operation | None = None
    if operation_id:
        with factory() as session:
            operation = session.get(Operation, operation_id)
    safe["event_id"] = event_id
    values: dict[str, Any] = {
        "id": new_id("dlq"),
        "event_id": event_id,
        "operation_id": operation.id if operation else None,
        "merchant_id": operation.merchant_id if operation else None,
        "organisation_id": operation.organisation_id if operation else None,
        "reason": reason,
        "envelope": safe,
    }
    with factory.begin() as session:
        session.execute(
            insert(DeadLetter)
            .values(**values)
            .on_conflict_do_nothing(index_elements=["event_id", "reason"])
        )
    if channel is not None:
        channel.basic_publish(
            exchange=dead_exchange(get_settings("worker")),
            routing_key="poison",
            body=json.dumps({"reason": reason, "envelope": safe}, separators=(",", ":")).encode(),
            mandatory=True,
            properties=pika.BasicProperties(
                delivery_mode=2,
                content_type="application/json",
                message_id=event_id,
            ),
        )


def _mark_unknown(factory, operation_id: str, correlation_id: str) -> None:
    with factory.begin() as session:
        operation = lock_operation(session, operation_id)
        if operation is None or operation.status in {"succeeded", "failed"}:
            return
        apply_provider_fact(
            session,
            operation_id=operation_id,
            status="unknown",
            correlation_id=correlation_id,
        )
        operation.next_check_at = datetime.now(UTC) + timedelta(seconds=5)


def _retry_or_unknown(
    factory,
    envelope: Envelope,
    attempt: int,
    *,
    reason: str,
    dead_channel=None,
) -> bool:
    _mark_unknown(factory, envelope.operation_id, envelope.correlation_id)
    if attempt >= _attempt_budget():
        with factory.begin() as session:
            operation = lock_operation(session, envelope.operation_id)
            if operation is not None and operation.status not in {"succeeded", "failed"}:
                operation.needs_attention = True
                record_investigation(
                    session,
                    operation,
                    "worker_retry_budget_exhausted",
                    {"reason": reason},
                )
        _store_dead_letter(
            factory,
            envelope.model_dump(mode="json"),
            "provider_retry_budget_exhausted",
            operation_id=envelope.operation_id,
            channel=dead_channel,
        )
        _set_inbox(factory, envelope.event_id, complete=True)
        return True
    _set_inbox(factory, envelope.event_id, complete=False)
    return False


def _retry_level(attempt: int) -> int:
    if (
        os.getenv("LEDGERFLOW_TEST_MODE") == "true"
        and os.getenv("LEDGERFLOW_TEST_FAST_RETRY") == "true"
    ):
        return RETRY_LEVELS[0]
    base_index = min(max(attempt - 1, 0), len(RETRY_LEVELS) - 1)
    candidates = [base_index]
    if base_index > 0:
        candidates.append(base_index - 1)
    if base_index < len(RETRY_LEVELS) - 1:
        candidates.append(base_index + 1)
    return RETRY_LEVELS[secrets.choice(candidates)]


def process_envelope(
    factory,
    client: httpx.Client,
    envelope: Envelope,
    dead_channel=None,
    *,
    settings: Settings,
    force_reclaim: bool = False,
) -> bool:
    claimed, attempt, already_complete = _claim(factory, envelope, force_reclaim=force_reclaim)
    if not claimed:
        return already_complete
    with factory() as session:
        operation = session.scalar(select(Operation).where(Operation.id == envelope.operation_id))
        if operation is None:
            _store_dead_letter(
                factory,
                envelope.model_dump(mode="json"),
                "operation_not_found",
                channel=dead_channel,
            )
            _set_inbox(factory, envelope.event_id, complete=True)
            return True
        if operation.merchant_id != envelope.merchant_id:
            with factory.begin() as write:
                current = lock_operation(write, operation.id)
                if current is not None:
                    if current.status not in {"succeeded", "failed"}:
                        apply_provider_fact(
                            write,
                            operation_id=current.id,
                            status="unknown",
                            correlation_id=envelope.correlation_id,
                        )
                    record_investigation(
                        write,
                        current,
                        "provider_identity_mismatch",
                        {"source": "message", "field": "merchant_id"},
                    )
            _store_dead_letter(
                factory,
                envelope.model_dump(mode="json"),
                "message_identity_mismatch",
                operation_id=operation.id,
                channel=dead_channel,
            )
            _set_inbox(factory, envelope.event_id, complete=True)
            return True
        if operation.status in {"succeeded", "failed"}:
            _set_inbox(factory, envelope.event_id, complete=True)
            return True

    def crash_before_apply() -> None:
        _crash("after_provider_acceptance_before_local_commit")
        _crash("after_provider_response_before_local_commit")

    resolution = resolve_provider_operation(
        factory,
        client,
        envelope.operation_id,
        settings,
        envelope.correlation_id,
        before_apply=crash_before_apply,
    )
    if resolution.outcome == "held":
        _set_inbox(factory, envelope.event_id, complete=True)
        return True
    if resolution.outcome in {"unavailable", "invalid_response"}:
        return _retry_or_unknown(
            factory,
            envelope,
            attempt,
            reason=(
                "invalid_provider_response"
                if resolution.outcome == "invalid_response"
                else "network_or_provider_unavailable"
            ),
            dead_channel=dead_channel,
        )
    if resolution.outcome == "rejected":
        _store_dead_letter(
            factory,
            envelope.model_dump(mode="json"),
            "provider_request_rejected",
            operation_id=envelope.operation_id,
            channel=dead_channel,
        )
        _set_inbox(factory, envelope.event_id, complete=True)
        return True
    if resolution.outcome == "investigation":
        _store_dead_letter(
            factory,
            envelope.model_dump(mode="json"),
            "provider_fact_requires_investigation",
            operation_id=envelope.operation_id,
            channel=dead_channel,
        )
    _set_inbox(factory, envelope.event_id, complete=True)
    return True


def _handle_invalid_message(factory, channel, body: bytes) -> None:
    try:
        raw = json.loads(body)
    except (ValueError, UnicodeDecodeError):
        raw = {"payload": "redacted", "event_id": "evt_unverified"}
    safe = _safe_envelope(raw)
    _store_dead_letter(factory, safe, "invalid_envelope", channel=channel)


_ACTIVE_CHANNEL = None


def _on_signal(signum, frame) -> None:
    del signum, frame
    _STOP.set()
    channel = _ACTIVE_CHANNEL
    if channel is not None and channel.is_open:
        channel.stop_consuming()


_STOP = Event()


def run_worker() -> None:
    settings = get_settings("worker")
    configure_tracing("ledgerflow-worker")
    logger.info("component_started", extra={"component": "worker"})
    register_settings_secrets(settings)
    factory = make_session_factory(make_engine(settings))
    _STOP.clear()
    for signum in (signal.SIGTERM, signal.SIGINT):
        signal.signal(signum, _on_signal)
    if hasattr(signal, "SIGBREAK"):
        signal.signal(signal.SIGBREAK, _on_signal)

    delay = 0.25
    with httpx.Client(timeout=3) as client:
        while not _STOP.is_set():
            broker = None
            channel = None
            try:
                broker = connection(settings)
                channel = broker.channel()
                global _ACTIVE_CHANNEL
                _ACTIVE_CHANNEL = channel
                declare(channel, settings)
                channel.confirm_delivery()
                channel.basic_qos(prefetch_count=8)
                delay = 0.25
                record_heartbeat("worker")

                def callback(ch, method, properties, body):
                    record_heartbeat("worker")
                    try:
                        envelope = Envelope.model_validate_json(body)
                    except (ValueError, ValidationError):
                        _handle_invalid_message(factory, ch, body)
                        ch.basic_ack(method.delivery_tag)
                        return
                    try:
                        done = _process_delivery(
                            factory,
                            client,
                            envelope,
                            properties,
                            bool(method.redelivered),
                            dead_channel=ch,
                            settings=settings,
                        )
                    except Exception as exc:
                        logger.error(
                            "message_processing_failed",
                            extra={
                                "component": "worker",
                                "exception_type": type(exc).__name__,
                                "correlation_id": envelope.correlation_id,
                            },
                        )
                        with factory() as session:
                            retry_no = (
                                session.scalar(
                                    select(InboxEvent.attempt_count).where(
                                        InboxEvent.consumer == CONSUMER,
                                        InboxEvent.event_id == envelope.event_id,
                                    )
                                )
                                or 1
                            )
                        done = _retry_or_unknown(
                            factory,
                            envelope,
                            retry_no,
                            reason=f"worker_error_{type(exc).__name__}",
                            dead_channel=ch,
                        )
                    if done:
                        ch.basic_ack(method.delivery_tag)
                        return
                    with factory() as session:
                        retry_no = (
                            session.scalar(
                                select(InboxEvent.attempt_count).where(
                                    InboxEvent.consumer == CONSUMER,
                                    InboxEvent.event_id == envelope.event_id,
                                )
                            )
                            or 1
                        )
                    level = _retry_level(retry_no)
                    retry_headers = {
                        "lf_retry": True,
                        "correlation_id": envelope.correlation_id,
                    }
                    inject_current(retry_headers)
                    ch.basic_publish(
                        exchange=retry_exchange(settings),
                        routing_key=retry_routing_key(level),
                        body=body,
                        mandatory=True,
                        properties=pika.BasicProperties(
                            delivery_mode=2,
                            content_type="application/json",
                            message_id=envelope.event_id,
                            expiration=None,
                            headers=retry_headers,
                        ),
                    )
                    ch.basic_ack(method.delivery_tag)

                channel.basic_consume(work_queue(settings), callback, auto_ack=False)
                while broker.is_open and channel.is_open and not _STOP.is_set():
                    broker.process_data_events(time_limit=1.0)
                    record_heartbeat("worker")
            except (KeyboardInterrupt, SystemExit):
                _STOP.set()
            except Exception as exc:
                record_heartbeat("worker", state="retrying")
                logger.error(
                    "component_loop_failed",
                    extra={"component": "worker", "exception_type": type(exc).__name__},
                )
                if not _STOP.is_set():
                    wait = delay * (0.75 + secrets.randbelow(51) / 100)
                    _STOP.wait(wait)
                    delay = min(delay * 2, 10)
            finally:
                if channel is not None and channel.is_open:
                    with suppress(Exception):
                        channel.close()
                if broker is not None and broker.is_open:
                    with suppress(Exception):
                        broker.close()
                _ACTIVE_CHANNEL = None
