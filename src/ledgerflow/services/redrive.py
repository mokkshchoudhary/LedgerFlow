"""Audited, idempotent dead-letter redrive shared by the API and CLI."""

from datetime import UTC, datetime

from sqlalchemy import select
from sqlalchemy.orm import Session

from ledgerflow.ids import new_id
from ledgerflow.observability.tracing import current_trace_context, make_linked_span
from ledgerflow.persistence.models import (
    AuditEvent,
    DeadLetter,
    Operation,
    OutboxEvent,
    Payment,
    Payout,
    Refund,
)


def redrive_dead_letter(
    session: Session,
    *,
    dead_letter_id: str,
    actor_id: str,
    correlation_id: str,
    reason: str = "CLI initiated redrive",
    actor_type: str = "user",
    merchant_id: str | None = None,
) -> dict[str, str]:
    statement = select(DeadLetter).where(DeadLetter.id == dead_letter_id)
    if merchant_id is not None:
        statement = statement.where(DeadLetter.merchant_id == merchant_id)
    row = session.scalar(statement.with_for_update().execution_options(populate_existing=True))
    if row is None:
        raise LookupError("dead_letter_not_found")
    if row.redriven_at is not None:
        return {"dead_letter_id": row.id, "status": "noop"}

    operation = session.get(Operation, row.operation_id) if row.operation_id else None
    status = "noop"
    if operation is not None and operation.status not in {"succeeded", "failed"}:
        payment = session.get(Payment, operation.payment_id) if operation.payment_id else None
        refund = session.get(Refund, operation.refund_id) if operation.refund_id else None
        payout = session.get(Payout, operation.payout_id) if operation.payout_id else None
        event_type = f"payment.{operation.kind}.requested"
        origin = row.envelope.get("trace_context", {})
        with make_linked_span("operation.redrive", origin, attributes={"redrive": True}):
            envelope = {
                "event_id": new_id("evt"),
                "type": event_type,
                "schema_version": 1,
                "merchant_id": operation.merchant_id,
                "operation_id": operation.id,
                "correlation_id": correlation_id,
                "trace_context": current_trace_context(),
                "causation_id": row.event_id,
                "occurred_at": datetime.now(UTC).isoformat().replace("+00:00", "Z"),
                "payload": {
                    **({"payment_id": payment.id} if payment else {}),
                    **({"refund_id": refund.id} if refund else {}),
                    **({"payout_id": payout.id} if payout else {}),
                    "provider_reference": operation.provider_reference,
                    "amount_minor": operation.amount_minor,
                    "currency": operation.currency,
                    **({"payment_method": payment.payment_method} if payment else {}),
                },
            }
        session.add(
            OutboxEvent(
                id=new_id("out"),
                event_id=envelope["event_id"],
                organisation_id=operation.organisation_id,
                merchant_id=operation.merchant_id,
                operation_id=operation.id,
                event_type=event_type,
                schema_version=1,
                payload=envelope,
            )
        )
        status = "queued"
    row.redriven_at = datetime.now(UTC)
    if operation is not None:
        session.add(
            AuditEvent(
                id=new_id("aud"),
                organisation_id=operation.organisation_id,
                merchant_id=operation.merchant_id,
                actor_type=actor_type,
                actor_id=actor_id,
                action="dead_letter.redriven",
                reason=reason,
                object_type="operation",
                object_id=operation.id,
                correlation_id=correlation_id,
                details={"dead_letter_id": row.id, "status": status},
            )
        )
    return {"dead_letter_id": row.id, "status": status}
