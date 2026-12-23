"""Bounded provider rechecks and pending payout expiry."""

import logging
import secrets
import signal
from datetime import UTC, datetime, timedelta
from threading import Event

import httpx
from sqlalchemy import or_, select

from ledgerflow.config import Settings, get_settings
from ledgerflow.domain.financial import lock_merchant_accounts
from ledgerflow.domain.reconciliation import (
    process_due_reconciliation_runs,
    process_due_statement_imports,
)
from ledgerflow.domain.transitions import apply_provider_fact, lock_operation, record_investigation
from ledgerflow.ids import new_id
from ledgerflow.observability.heartbeat import record_heartbeat
from ledgerflow.observability.logging import (
    register_settings_secrets,
    reset_correlation_id,
    set_correlation_id,
)
from ledgerflow.observability.tracing import configure_tracing, make_linked_span
from ledgerflow.persistence.db import make_engine, make_session_factory
from ledgerflow.persistence.models import AuditEvent, Operation, OutboxEvent, Payout, Reservation
from ledgerflow.workers.provider import resolve_provider_operation

BATCH_SIZE = 50
RECHECK_BUDGET = 8
RECHECK_STALE_AFTER = timedelta(seconds=30)
LEASE_TIME = timedelta(seconds=30)
logger = logging.getLogger("ledgerflow.scheduler")
_STOP = Event()


def _stop(signum, frame) -> None:
    del signum, frame
    _STOP.set()


def _claim_due(factory, now: datetime, batch_size: int = BATCH_SIZE) -> list[str]:
    stalled_before = now - RECHECK_STALE_AFTER
    with factory() as session:
        candidate_ids = session.scalars(
            select(Operation)
            .where(
                Operation.status.in_(("unknown", "accepted", "processing")),
                Operation.needs_attention.is_(False),
                Operation.recheck_attempts < RECHECK_BUDGET,
                or_(Operation.recheck_lease_until.is_(None), Operation.recheck_lease_until < now),
                or_(Operation.next_check_at.is_(None), Operation.next_check_at <= now),
                or_(
                    Operation.status == "unknown",
                    (Operation.status == "processing") & (Operation.updated_at <= stalled_before),
                    (Operation.status == "accepted") & Operation.next_check_at.is_not(None),
                ),
            )
            .order_by(Operation.next_check_at.nullsfirst(), Operation.updated_at, Operation.id)
            .limit(batch_size)
        ).all()
        ids = [row.id for row in candidate_ids]
    claimed = []
    for operation_id in ids:
        with factory.begin() as session:
            row = lock_operation(session, operation_id)
            if row is None:
                continue
            due = (
                row.status in {"unknown", "accepted", "processing"}
                and not row.needs_attention
                and row.recheck_attempts < RECHECK_BUDGET
                and (row.recheck_lease_until is None or row.recheck_lease_until < now)
                and (row.next_check_at is None or row.next_check_at <= now)
                and (
                    row.status == "unknown"
                    or row.status == "processing"
                    and row.updated_at <= stalled_before
                    or row.status == "accepted"
                    and row.next_check_at is not None
                )
            )
            if not due:
                continue
            row.recheck_lease_until = now + LEASE_TIME
            claimed.append(row.id)
    return claimed


def _backoff(attempt: int) -> timedelta:
    base = min(5 * (2 ** min(max(attempt - 1, 0), 6)), 300)
    jitter = secrets.randbelow(max(1, base // 4 + 1))
    return timedelta(seconds=base + jitter)


def _finish_check(factory, operation_id: str, *, progressed: bool) -> None:
    now = datetime.now(UTC)
    with factory.begin() as session:
        operation = lock_operation(session, operation_id)
        if operation is None:
            return
        operation.recheck_attempts += 1
        operation.recheck_lease_until = None
        if operation.status in {"succeeded", "failed"}:
            operation.next_check_at = None
            operation.needs_attention = False
            return
        if operation.recheck_attempts >= RECHECK_BUDGET:
            operation.next_check_at = None
            operation.needs_attention = True
            record_investigation(
                session,
                operation,
                "provider_recheck_budget_exhausted",
                {"attempts": operation.recheck_attempts},
            )
            return
        operation.next_check_at = now + _backoff(operation.recheck_attempts)
        if progressed:
            operation.updated_at = now


def recheck_operation(factory, client: httpx.Client, operation_id: str, settings: Settings) -> bool:
    correlation_id = new_id("cor")
    with factory() as session:
        payload = session.scalar(
            select(OutboxEvent.payload)
            .where(
                OutboxEvent.operation_id == operation_id,
                OutboxEvent.event_type.in_(
                    (
                        "payment.capture.requested",
                        "payment.refund.requested",
                        "payment.payout.requested",
                    )
                ),
            )
            .order_by(OutboxEvent.created_at)
            .limit(1)
        )
    origin = payload.get("trace_context", {}) if isinstance(payload, dict) else {}
    token = set_correlation_id(correlation_id)
    try:
        with make_linked_span("scheduler.provider_recheck", origin):
            result = resolve_provider_operation(
                factory, client, operation_id, settings, correlation_id
            )
    finally:
        reset_correlation_id(token)
    if result.outcome == "held":
        with factory.begin() as session:
            operation = lock_operation(session, operation_id)
            if operation is not None:
                operation.recheck_lease_until = None
        return False
    progressed = result.outcome in {"applied", "duplicate", "stale"}
    if result.outcome in {"unavailable", "invalid_response"}:
        with factory.begin() as session:
            operation = lock_operation(session, operation_id)
            if operation is not None and operation.status in {"accepted", "processing"}:
                apply_provider_fact(
                    session,
                    operation_id=operation.id,
                    status="unknown",
                    correlation_id=correlation_id,
                )
    _finish_check(factory, operation_id, progressed=progressed)
    return progressed


def scheduler_once(
    factory,
    client: httpx.Client,
    settings: Settings,
    *,
    now: datetime | None = None,
) -> int:
    current = now or datetime.now(UTC)
    expired = expire_unapproved_payouts(factory, current)
    operation_ids = _claim_due(factory, current)
    for operation_id in operation_ids:
        recheck_operation(factory, client, operation_id, settings)
        record_heartbeat("scheduler")
    reconciliation_jobs = process_due_reconciliation_runs(factory, current)
    import_jobs = process_due_statement_imports(
        factory,
        now=current,
        fetch_simulator=lambda merchant_id, start, end, revision: _fetch_statement_import(
            client, settings, merchant_id, start, end, revision
        ),
    )
    return len(operation_ids) + expired + reconciliation_jobs + import_jobs


def _fetch_statement_import(client, settings, merchant_id, start, end, revision):
    token = settings.secret("processor_api_token")
    headers = {"Authorization": f"Bearer {token}", "X-Correlation-Id": new_id("cor")}
    try:
        issued = client.post(
            f"{settings.processor_base_url.rstrip('/')}/statements",
            headers=headers,
            json={
                "merchant_id": merchant_id,
                "start": start.astimezone(UTC).isoformat().replace("+00:00", "Z"),
                "end": end.astimezone(UTC).isoformat().replace("+00:00", "Z"),
                "currency": "GBP",
            },
        )
        if issued.status_code != 200:
            raise RuntimeError("statement_provider_unavailable")
        payload = issued.json()
        selected_revision = revision or payload.get("revision")
        if type(selected_revision) is not int or selected_revision < 1:
            raise RuntimeError("invalid_provider_statement")
        if selected_revision != payload.get("revision"):
            response = client.get(
                f"{settings.processor_base_url.rstrip('/')}/statements/{payload['statement_id']}/revisions/{selected_revision}",
                params={"format": "json"},
                headers=headers,
            )
            if response.status_code != 200:
                raise RuntimeError("invalid_provider_statement")
            payload = response.json()
        return payload
    except RuntimeError:
        raise
    except Exception:
        raise RuntimeError("statement_provider_unavailable") from None


def expire_unapproved_payouts(factory, now: datetime, *, batch_size: int = BATCH_SIZE) -> int:
    """Expire at most one bounded batch of undecided payout requests."""
    with factory() as session:
        candidates = session.scalars(
            select(Payout.id)
            .where(Payout.status == "awaiting_approval", Payout.expires_at <= now)
            .order_by(Payout.merchant_id, Payout.id)
            .limit(batch_size)
        ).all()
    expired = 0
    for payout_id in candidates:
        with factory.begin() as session:
            payout = session.get(Payout, payout_id)
            if payout is None:
                continue
            lock_merchant_accounts(session, payout.merchant_id)
            payout = session.scalar(
                select(Payout)
                .where(Payout.id == payout_id)
                .with_for_update()
                .execution_options(populate_existing=True)
            )
            if payout is None or payout.status != "awaiting_approval" or payout.expires_at > now:
                continue
            reservation = session.scalar(
                select(Reservation)
                .where(Reservation.payout_id == payout_id, Reservation.status == "active")
                .with_for_update()
                .execution_options(populate_existing=True)
            )
            if reservation is not None:
                reservation.status = "released"
                reservation.changed_at = now
            payout.status = "expired"
            session.add(
                AuditEvent(
                    id=new_id("aud"),
                    organisation_id=payout.organisation_id,
                    merchant_id=payout.merchant_id,
                    actor_type="system",
                    actor_id="scheduler",
                    action="payout.expired",
                    reason="approval_window_elapsed",
                    object_type="payout",
                    object_id=payout.id,
                    correlation_id=new_id("cor"),
                    details={"reservation_released": reservation is not None},
                )
            )
            expired += 1
    return expired


def run_scheduler() -> None:
    settings = get_settings("scheduler")
    configure_tracing("ledgerflow-scheduler")
    logger.info("component_started", extra={"component": "scheduler"})
    register_settings_secrets(settings)
    factory = make_session_factory(make_engine(settings))
    _STOP.clear()
    signal.signal(signal.SIGINT, _stop)
    signal.signal(signal.SIGTERM, _stop)
    if hasattr(signal, "SIGBREAK"):
        signal.signal(signal.SIGBREAK, _stop)
    delay = 0.25
    with httpx.Client(timeout=3) as client:
        while not _STOP.is_set():
            try:
                processed = scheduler_once(factory, client, settings)
                record_heartbeat("scheduler")
                delay = 0.25
                if processed == 0:
                    _STOP.wait(1)
            except Exception as exc:
                record_heartbeat("scheduler", state="retrying")
                logger.error(
                    "component_loop_failed",
                    extra={"component": "scheduler", "exception_type": type(exc).__name__},
                )
                wait = delay * (0.75 + secrets.randbelow(51) / 100)
                _STOP.wait(wait)
                delay = min(delay * 2, 10)
