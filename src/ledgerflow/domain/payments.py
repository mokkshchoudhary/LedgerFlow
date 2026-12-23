import hashlib
import json
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import select, text
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.orm import Session

from ledgerflow.ids import new_id
from ledgerflow.ledger.postings import FEE_RULE, platform_fee
from ledgerflow.observability.tracing import current_trace_context
from ledgerflow.persistence.models import (
    AuditEvent,
    IdempotencyRecord,
    Merchant,
    Operation,
    OutboxEvent,
    Payment,
)


class DomainConflict(Exception):
    def __init__(self, code: str, **details):
        self.code = code
        self.details = details


def submit_payment(
    session: Session,
    *,
    merchant_id: str,
    idempotency_key: str,
    order_reference: str,
    amount_minor: int,
    currency: str,
    payment_method: str,
    correlation_id: str,
    actor_type: str = "system",
    actor_id: str = "system",
) -> tuple[int, dict[str, Any]]:
    session.execute(
        text("SELECT pg_advisory_xact_lock(hashtextextended(:merchant_id, 0))"),
        {"merchant_id": merchant_id},
    )
    merchant = session.get(Merchant, merchant_id)
    if merchant is None:
        raise LookupError("merchant_not_found")
    path = f"/v1/merchants/{merchant_id}/payments"
    canonical = {
        "order_reference": order_reference,
        "amount_minor": amount_minor,
        "currency": currency,
        "payment_method": payment_method,
    }
    fingerprint = hashlib.sha256(
        json.dumps(canonical, sort_keys=True, separators=(",", ":")).encode()
    ).digest()
    prior = session.scalar(
        select(IdempotencyRecord).where(
            IdempotencyRecord.merchant_id == merchant_id,
            IdempotencyRecord.method == "POST",
            IdempotencyRecord.action_path == path,
            IdempotencyRecord.key == idempotency_key,
        )
    )
    if prior:
        if prior.fingerprint != fingerprint:
            raise DomainConflict("idempotency_key_reuse")
        return prior.response_status, prior.response_body
    if session.scalar(
        select(Payment.id).where(
            Payment.merchant_id == merchant_id, Payment.order_reference == order_reference
        )
    ):
        raise DomainConflict("order_already_submitted")
    payment_id, operation_id, event_id = new_id("pay"), new_id("op"), new_id("evt")
    provider_reference = "cap_" + new_id("x").split("_", 1)[1]
    fee = platform_fee(amount_minor)
    body = {
        "payment_id": payment_id,
        "operation_id": operation_id,
        "status": "accepted",
        "status_url": f"{path}/{payment_id}",
    }
    payment = Payment(
        id=payment_id,
        organisation_id=merchant.organisation_id,
        merchant_id=merchant_id,
        order_reference=order_reference,
        amount_minor=amount_minor,
        currency=currency,
        payment_method=payment_method,
        fee_minor=fee,
        fee_rule=FEE_RULE,
        status="accepted",
    )
    operation = Operation(
        id=operation_id,
        organisation_id=merchant.organisation_id,
        merchant_id=merchant_id,
        payment_id=payment_id,
        provider_reference=provider_reference,
        kind="capture",
        amount_minor=amount_minor,
        currency=currency,
        status="accepted",
    )
    event_type = "payment.capture.requested"
    payload = {
        "event_id": event_id,
        "type": event_type,
        "schema_version": 1,
        "merchant_id": merchant_id,
        "operation_id": operation_id,
        "correlation_id": correlation_id,
        "trace_context": current_trace_context(),
        "causation_id": None,
        "occurred_at": datetime.now(UTC).isoformat().replace("+00:00", "Z"),
        "payload": {
            "payment_id": payment_id,
            "provider_reference": provider_reference,
            "amount_minor": amount_minor,
            "currency": currency,
            "payment_method": payment_method,
        },
    }
    idem_id = new_id("idem")
    inserted = session.execute(
        insert(IdempotencyRecord)
        .values(
            id=idem_id,
            organisation_id=merchant.organisation_id,
            merchant_id=merchant_id,
            method="POST",
            action_path=path,
            key=idempotency_key,
            fingerprint=fingerprint,
            response_status=202,
            response_body=body,
        )
        .on_conflict_do_nothing(index_elements=["merchant_id", "method", "action_path", "key"])
        .returning(IdempotencyRecord.id)
    ).scalar_one_or_none()
    if inserted is None:
        prior = session.scalar(
            select(IdempotencyRecord).where(
                IdempotencyRecord.merchant_id == merchant_id,
                IdempotencyRecord.method == "POST",
                IdempotencyRecord.action_path == path,
                IdempotencyRecord.key == idempotency_key,
            )
        )
        if prior and prior.fingerprint == fingerprint:
            return prior.response_status, prior.response_body
        raise DomainConflict("idempotency_key_reuse")
    session.add(payment)
    session.flush()
    session.add(operation)
    session.flush()
    session.add_all(
        [
            OutboxEvent(
                id=new_id("out"),
                event_id=event_id,
                organisation_id=merchant.organisation_id,
                merchant_id=merchant_id,
                operation_id=operation_id,
                event_type=event_type,
                schema_version=1,
                payload=payload,
            ),
            AuditEvent(
                id=new_id("aud"),
                organisation_id=merchant.organisation_id,
                merchant_id=merchant_id,
                actor_type=actor_type,
                actor_id=actor_id,
                action="payment.accepted",
                reason=None,
                object_type="payment",
                object_id=payment_id,
                correlation_id=correlation_id,
                details={"amount_minor": amount_minor, "currency": currency},
            ),
        ]
    )
    session.flush()
    return 202, body
