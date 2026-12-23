"""Single transaction boundary for all provider facts."""

from datetime import UTC, datetime
from typing import Any

from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.orm import Session

from ledgerflow.domain.financial import lock_merchant_accounts
from ledgerflow.ids import new_id
from ledgerflow.ledger.postings import post_capture, post_payout, post_refund
from ledgerflow.observability.tracing import current_trace_context
from ledgerflow.persistence.models import (
    AuditEvent,
    Investigation,
    Journal,
    Operation,
    OutboxEvent,
    Payment,
    Payout,
    Refund,
    Reservation,
)


def lock_operation(session: Session, operation_id: str) -> Operation | None:
    """Lock an operation in the one order every writer uses: accounts, parent, then operation.

    Locking the operation first would deadlock with a writer that already holds the accounts.
    """
    unlocked = session.get(Operation, operation_id)
    if unlocked is None:
        return None
    lock_merchant_accounts(session, unlocked.merchant_id)
    for model, parent_id in (
        (Payment, unlocked.payment_id),
        (Refund, unlocked.refund_id),
        (Payout, unlocked.payout_id),
    ):
        if parent_id is not None:
            session.get(model, parent_id, with_for_update=True, populate_existing=True)
    return session.get(Operation, operation_id, with_for_update=True, populate_existing=True)


def apply_provider_fact(
    session: Session,
    *,
    operation_id: str,
    status: str,
    correlation_id: str,
    effective_at: str | None = None,
    failure_code: str | None = None,
    provider_operation_id: str | None = None,
    occurred_at: str | None = None,
    merchant_id: str | None = None,
    kind: str | None = None,
    amount_minor: int | None = None,
    currency: str | None = None,
) -> str:
    if status not in {"processing", "succeeded", "failed", "unknown"}:
        raise ValueError("unsupported_provider_status")
    operation = lock_operation(session, operation_id)
    if operation is None:
        raise LookupError("operation_not_found")
    prior = operation.status
    mismatches = {
        key: (stored, received)
        for key, stored, received in (
            ("merchant_id", operation.merchant_id, merchant_id),
            ("kind", operation.kind, kind),
            ("amount_minor", operation.amount_minor, amount_minor),
            ("currency", operation.currency, currency),
        )
        if received is not None and stored != received
    }
    if mismatches:
        record_investigation(
            session,
            operation,
            "provider_identity_mismatch",
            {"source": "provider_fact", "fields": sorted(mismatches)},
        )
        return "investigation"
    if prior in {"succeeded", "failed"}:
        if status in {"processing", "unknown"}:
            return "stale"
        if prior != status:
            record_investigation(
                session,
                operation,
                "conflicting_terminal_fact",
                {"stored": prior, "received": status, "failure_code": failure_code},
            )
            return "investigation"
        if (
            provider_operation_id is not None
            and operation.provider_operation_id is not None
            and operation.provider_operation_id != provider_operation_id
        ):
            record_investigation(
                session,
                operation,
                "provider_operation_identity_conflict",
                {"source": "provider_fact"},
            )
            return "investigation"
        return "duplicate"
    if prior == status and status in {"processing", "unknown"}:
        return "duplicate"
    if prior == "unknown" and status == "processing":
        return "stale"

    if (
        provider_operation_id is not None
        and operation.provider_operation_id is not None
        and operation.provider_operation_id != provider_operation_id
    ):
        record_investigation(
            session,
            operation,
            "provider_operation_identity_conflict",
            {"source": "provider_fact"},
        )
        return "investigation"

    reservation = None
    if operation.kind in {"refund", "payout"} and status in {"succeeded", "failed"}:
        reservation = session.scalar(
            select(Reservation)
            .where(
                Reservation.refund_id == operation.refund_id
                if operation.kind == "refund"
                else Reservation.payout_id == operation.payout_id,
                Reservation.status == "active",
            )
            .with_for_update()
            .execution_options(populate_existing=True)
        )
        if status == "succeeded":
            if reservation is None:
                record_investigation(
                    session,
                    operation,
                    "successful_operation_without_reservation",
                    {"kind": operation.kind},
                )
                operation.needs_attention = True
                return "investigation"
            from ledgerflow.domain.financial import account_balance, active_reserved

            payable = account_balance(session, operation.merchant_id, "merchant_payable")
            held = active_reserved(session, operation.merchant_id)
            other_holds = held - reservation.amount_minor
            if operation.amount_minor > payable - other_holds:
                record_investigation(
                    session,
                    operation,
                    "success_would_make_payable_negative",
                    {
                        "kind": operation.kind,
                        "amount_minor": operation.amount_minor,
                        "payable_minor": payable,
                        "other_reserved_minor": other_holds,
                    },
                )
                operation.needs_attention = True
                return "investigation"

    if provider_operation_id is not None and operation.provider_operation_id is None:
        operation.provider_operation_id = provider_operation_id
    if effective_at is not None:
        operation.provider_effective_at = datetime.fromisoformat(
            effective_at.replace("Z", "+00:00")
        )
    if occurred_at is not None:
        operation.provider_occurred_at = datetime.fromisoformat(occurred_at.replace("Z", "+00:00"))
    if status == "unknown":
        if prior in {"accepted", "processing"}:
            operation.status = "unknown"
    else:
        operation.status = status
    operation.updated_at = datetime.now(UTC)
    operation.needs_attention = False
    operation.next_check_at = None
    operation.recheck_lease_until = None
    if operation.kind == "capture":
        payment = session.get(Payment, operation.payment_id)
        if payment is not None:
            payment.status = status
        if status == "succeeded":
            existing = session.scalar(
                select(Journal.id).where(Journal.operation_id == operation.id)
            )
            if existing is None and payment is not None:
                post_capture(
                    session,
                    organisation_id=operation.organisation_id,
                    merchant_id=operation.merchant_id,
                    operation_id=operation.id,
                    event_reference=operation.provider_reference,
                    currency=operation.currency,
                    amount_minor=operation.amount_minor,
                    fee_minor=payment.fee_minor,
                )
    else:
        parent = (
            session.get(Refund, operation.refund_id)
            if operation.kind == "refund"
            else session.get(Payout, operation.payout_id)
        )
        if parent is not None:
            parent.status = status
            parent.failure_code = failure_code if status == "failed" else None
        if status == "succeeded":
            if operation.kind == "refund":
                post_refund(
                    session,
                    organisation_id=operation.organisation_id,
                    merchant_id=operation.merchant_id,
                    operation_id=operation.id,
                    event_reference=operation.provider_reference,
                    currency=operation.currency,
                    amount_minor=operation.amount_minor,
                )
            else:
                post_payout(
                    session,
                    organisation_id=operation.organisation_id,
                    merchant_id=operation.merchant_id,
                    operation_id=operation.id,
                    event_reference=operation.provider_reference,
                    currency=operation.currency,
                    amount_minor=operation.amount_minor,
                )
        if reservation is not None:
            reservation.status = "consumed" if status == "succeeded" else "released"
            reservation.changed_at = datetime.now(UTC)
    event_id = new_id("evt")
    payload: dict[str, Any] = {
        "event_id": event_id,
        "type": f"operation.{status}",
        "schema_version": 1,
        "merchant_id": operation.merchant_id,
        "operation_id": operation.id,
        "correlation_id": correlation_id,
        "trace_context": current_trace_context(),
        "causation_id": None,
        "occurred_at": datetime.now(UTC).isoformat().replace("+00:00", "Z"),
        "payload": {"provider_reference": operation.provider_reference, "status": status},
    }
    session.add(
        OutboxEvent(
            id=new_id("out"),
            event_id=event_id,
            organisation_id=operation.organisation_id,
            merchant_id=operation.merchant_id,
            operation_id=operation.id,
            event_type=payload["type"],
            schema_version=1,
            payload=payload,
        )
    )
    session.add(
        AuditEvent(
            id=new_id("aud"),
            organisation_id=operation.organisation_id,
            merchant_id=operation.merchant_id,
            actor_type="system",
            actor_id="system",
            action=f"operation.{status}",
            reason=failure_code,
            object_type="operation",
            object_id=operation.id,
            correlation_id=correlation_id,
            details={"previous_status": prior, "status": status},
        )
    )
    return "applied"


def record_investigation(
    session: Session,
    operation: Operation,
    reason: str,
    facts: dict[str, Any],
) -> None:
    session.execute(
        insert(Investigation)
        .values(
            id=new_id("inv"),
            operation_id=operation.id,
            merchant_id=operation.merchant_id,
            organisation_id=operation.organisation_id,
            reason=reason,
            facts=facts,
        )
        .on_conflict_do_nothing(index_elements=["operation_id", "reason"])
    )
