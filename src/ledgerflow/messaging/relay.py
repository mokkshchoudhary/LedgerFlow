import logging
import os
import secrets
import signal
from contextlib import suppress
from datetime import UTC, datetime, timedelta
from threading import Event

from opentelemetry.trace import SpanKind
from sqlalchemy import select, update

from ledgerflow.config import Settings, get_settings
from ledgerflow.ids import new_id
from ledgerflow.messaging.broker import connection, declare, publish
from ledgerflow.observability.heartbeat import record_heartbeat
from ledgerflow.observability.logging import register_settings_secrets
from ledgerflow.observability.tracing import (
    configure_tracing,
    extract_trace_context,
    start_span,
)
from ledgerflow.persistence.db import make_engine, make_session_factory
from ledgerflow.persistence.models import OutboxEvent

logger = logging.getLogger("ledgerflow.relay")


def _crash(point: str) -> None:
    if os.getenv("LEDGERFLOW_TEST_MODE") == "true" and os.getenv("LEDGERFLOW_CRASH_POINT") == point:
        os._exit(91)


def relay_once(factory, channel, batch_size: int = 25, settings: Settings | None = None) -> int:
    active_settings = settings or get_settings("relay")
    now = datetime.now(UTC)
    with factory.begin() as session:
        rows = session.scalars(
            select(OutboxEvent)
            .where(
                OutboxEvent.published_at.is_(None),
                (OutboxEvent.next_attempt_at.is_(None) | (OutboxEvent.next_attempt_at <= now)),
                (OutboxEvent.lease_until.is_(None) | (OutboxEvent.lease_until < now)),
            )
            .order_by(OutboxEvent.created_at)
            .limit(batch_size)
            .with_for_update(skip_locked=True)
        ).all()
        token = new_id("lease")
        claimed = [(row.id, row.payload) for row in rows]
        for row in rows:
            row.lease_token = token
            row.lease_until = now + timedelta(seconds=30)
            row.attempt_count += 1
    confirmed: list[str] = []
    for row_id, envelope in claimed:
        try:
            trace_context = envelope.get("trace_context", {})
            with start_span(
                "outbox.publish",
                parent=extract_trace_context(trace_context),
                kind=SpanKind.PRODUCER,
                attributes={"message.type": str(envelope.get("type", "unknown"))},
            ):
                publish(channel, envelope, settings=active_settings)
            _crash("after_outbox_publish_before_mark")
        except Exception as exc:
            with factory.begin() as session:
                row = session.scalar(
                    select(OutboxEvent)
                    .where(OutboxEvent.id == row_id, OutboxEvent.lease_token == token)
                    .with_for_update()
                )
                if row is not None:
                    exponent = min(max(row.attempt_count - 1, 0), 6)
                    delay = min(5 * 2**exponent, 300)
                    jitter = secrets.randbelow(max(1, delay // 4 + 1))
                    row.last_error = f"publish_{type(exc).__name__}"[:120]
                    row.next_attempt_at = datetime.now(UTC) + timedelta(seconds=delay + jitter)
                    row.lease_until = None
                    row.lease_token = None
            continue
        confirmed.append(row_id)
    if not confirmed:
        return 0
    # One commit for the batch. A crash before it repeats these messages, which consumers ignore.
    with factory.begin() as session:
        return session.execute(
            update(OutboxEvent)
            .where(OutboxEvent.id.in_(confirmed), OutboxEvent.lease_token == token)
            .values(
                published_at=datetime.now(UTC),
                lease_until=None,
                lease_token=None,
                last_error=None,
                next_attempt_at=None,
            )
        ).rowcount


def run_relay() -> None:
    settings = get_settings("relay")
    configure_tracing("ledgerflow-relay")
    logger.info("component_started", extra={"component": "relay"})
    register_settings_secrets(settings)
    factory = make_session_factory(make_engine(settings))
    delay = 0.25
    stop = Event()
    signal.signal(signal.SIGINT, lambda signum, frame: stop.set())
    signal.signal(signal.SIGTERM, lambda signum, frame: stop.set())
    if hasattr(signal, "SIGBREAK"):
        signal.signal(signal.SIGBREAK, lambda signum, frame: stop.set())
    while not stop.is_set():
        broker = None
        channel = None
        try:
            broker = connection(settings)
            channel = broker.channel()
            declare(channel, settings)
            channel.confirm_delivery()
            delay = 0.25
            while broker.is_open and not stop.is_set():
                count = relay_once(factory, channel, settings=settings)
                record_heartbeat("relay")
                if count == 0:
                    broker.process_data_events(time_limit=0.25)
        except KeyboardInterrupt:
            stop.set()
        except Exception as exc:
            record_heartbeat("relay", state="retrying")
            logger.error(
                "component_loop_failed",
                extra={"component": "relay", "exception_type": type(exc).__name__},
            )
            if not stop.is_set():
                wait = delay * (0.75 + secrets.randbelow(51) / 100)
                stop.wait(wait)
                delay = min(delay * 2, 10)
        finally:
            if channel is not None and channel.is_open:
                with suppress(Exception):
                    channel.close()
            if broker is not None and broker.is_open:
                with suppress(Exception):
                    broker.close()
