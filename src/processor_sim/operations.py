"""Provider operation service and derived balance checks."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

from sqlalchemy import case, func, select, text
from sqlalchemy.orm import Session

from processor_sim.faults import _consume_op_faults, _take_fault, integer_param
from processor_sim.models import CallbackEvent, Operation, OperationAttempt, ProviderBalance, new_id
from processor_sim.schemas import OperationInput


def utc_now() -> datetime:
    return datetime.now(UTC)


def iso(value: datetime) -> str:
    return value.astimezone(UTC).isoformat(timespec="auto").replace("+00:00", "Z")


def operation_json(op: Operation) -> dict[str, Any]:
    return {
        "reference": op.reference,
        "provider_operation_id": op.id,
        "kind": op.kind,
        "status": op.status,
        "failure_code": op.failure_code,
        "merchant_id": op.merchant_id,
        "amount_minor": op.amount_minor,
        "currency": op.currency,
        "original_reference": op.original_reference,
        "effective_at": iso(op.effective_at),
        "recorded_at": iso(op.recorded_at),
    }


def _event(
    db: Session,
    op: Operation,
    event_type: str,
    *,
    copies: int = 1,
    delta: int = 0,
    bad_signature: bool = False,
    state: str = "queued",
) -> None:
    db.add(
        CallbackEvent(
            id=new_id("evt"),
            operation_id=op.id,
            event_type=event_type,
            copies=copies,
            amount_delta_minor=delta,
            bad_signature_first=bad_signature,
            state=state,
            next_attempt_at=utc_now(),
        )
    )


def _balance(db: Session, merchant: str) -> int:
    balance = db.execute(
        select(
            func.coalesce(
                func.sum(
                    case(
                        (Operation.kind == "capture", Operation.amount_minor),
                        else_=-Operation.amount_minor,
                    )
                ),
                0,
            )
        ).where(Operation.merchant_id == merchant, Operation.status == "succeeded")
    ).scalar_one()
    return int(balance)


def _execute(
    db: Session, kind: str, data: OperationInput
) -> tuple[Operation | None, str | None, bool]:
    """Create one immutable provider outcome, serialized by a per-merchant row lock."""
    existing = db.scalar(select(Operation).where(Operation.reference == data.reference))
    if existing:
        same = (
            existing.merchant_id == data.merchant_id
            and existing.kind == kind
            and existing.amount_minor == data.amount_minor
            and existing.currency == data.currency
            and existing.payment_method == data.payment_method
            and existing.original_reference == data.original_reference
        )
        if not same:
            db.add(
                OperationAttempt(
                    reference=data.reference,
                    operation_id=existing.id,
                    kind=kind,
                    result="reference_conflict",
                )
            )
            return None, "reference_conflict", False
        db.add(
            OperationAttempt(
                reference=data.reference, operation_id=existing.id, kind=kind, result="replayed"
            )
        )
        return existing, None, True

    db.execute(
        text(
            "INSERT INTO provider_balances (merchant_id) VALUES (:merchant) ON CONFLICT DO NOTHING"
        ),
        {"merchant": data.merchant_id},
    )
    db.scalar(
        select(ProviderBalance)
        .where(ProviderBalance.merchant_id == data.merchant_id)
        .with_for_update()
    )
    # Recheck after acquiring the per-merchant balance lock. Concurrent retries for the
    # same merchant now observe and replay the single stored outcome.
    existing = db.scalar(select(Operation).where(Operation.reference == data.reference))
    if existing:
        same = (
            existing.merchant_id == data.merchant_id
            and existing.kind == kind
            and existing.amount_minor == data.amount_minor
            and existing.currency == data.currency
            and existing.payment_method == data.payment_method
            and existing.original_reference == data.original_reference
        )
        if not same:
            db.add(
                OperationAttempt(
                    reference=data.reference,
                    operation_id=existing.id,
                    kind=kind,
                    result="reference_conflict",
                )
            )
            return None, "reference_conflict", False
        db.add(
            OperationAttempt(
                reference=data.reference, operation_id=existing.id, kind=kind, result="replayed"
            )
        )
        return existing, None, True
    failure: str | None
    mismatch = 0
    if kind == "refund":
        original = db.scalar(
            select(Operation).where(Operation.reference == data.original_reference)
        )
        if (
            not original
            or original.kind != "capture"
            or original.status != "succeeded"
            or original.merchant_id != data.merchant_id
        ):
            result, failure = "failed", "original_not_refundable"
        else:
            refunded = (
                db.scalar(
                    select(func.coalesce(func.sum(Operation.amount_minor), 0)).where(
                        Operation.original_reference == data.original_reference,
                        Operation.kind == "refund",
                        Operation.status == "succeeded",
                    )
                )
                or 0
            )
            if int(refunded) + data.amount_minor > original.amount_minor:
                result, failure = "failed", "original_not_refundable"
            elif _balance(db, data.merchant_id) < data.amount_minor:
                result, failure = "failed", "insufficient_provider_balance"
            else:
                result, failure = "succeeded", None
    elif kind == "payout" and _balance(db, data.merchant_id) < data.amount_minor:
        result, failure = "failed", "insufficient_provider_balance"
    elif kind == "capture" and data.payment_method == "sim_decline":
        result, failure = "failed", "declined"
    else:
        result, failure = "succeeded", None
    if result == "succeeded":
        forced_decline, mismatch = _consume_op_faults(db, data.merchant_id, kind)
        if forced_decline:
            result, failure = "failed", "declined"

    now = utc_now()
    op = Operation(
        id=new_id("po"),
        reference=data.reference,
        merchant_id=data.merchant_id,
        kind=kind,
        amount_minor=data.amount_minor,
        currency=data.currency,
        payment_method=data.payment_method,
        original_reference=data.original_reference,
        status=result,
        failure_code=failure,
        effective_at=now,
        recorded_at=now,
    )
    db.add(op)
    db.flush()
    db.add(
        OperationAttempt(reference=data.reference, operation_id=op.id, kind=kind, result="created")
    )
    if result == "succeeded" or result == "failed":
        hold = _take_fault(db, data.merchant_id, "hold_callbacks", consume=False)
        lose = _take_fault(db, data.merchant_id, "lose_callback")
        duplicate = _take_fault(db, data.merchant_id, "duplicate_callback")
        stale = _take_fault(db, data.merchant_id, "stale_processing_after_final")
        bad_sig = _take_fault(db, data.merchant_id, "callback_bad_signature")
        _event(
            db,
            op,
            "operation.succeeded" if result == "succeeded" else "operation.failed",
            copies=integer_param(duplicate.params, "copies", 2) if duplicate else 1,
            delta=mismatch,
            bad_signature=bool(bad_sig),
            state="lost" if lose else "held" if hold else "queued",
        )
        if stale:
            _event(
                db,
                op,
                "operation.processing",
                copies=1,
                state="lost" if lose else "held" if hold else "queued",
            )
    return op, None, False
