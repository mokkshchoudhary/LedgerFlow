"""Refund and payout commands with transactional balance reservations."""

import hashlib
import json
from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy import select, text
from sqlalchemy.orm import Session

from ledgerflow.domain.payments import DomainConflict
from ledgerflow.ids import new_id
from ledgerflow.observability.tracing import current_trace_context
from ledgerflow.persistence.models import (
    Account,
    ApiKey,
    AuditEvent,
    IdempotencyRecord,
    Merchant,
    Operation,
    OutboxEvent,
    Payment,
    Payout,
    ReconciliationException,
    Refund,
    Reservation,
)


def reconciliation_hold(session: Session, merchant_id: str) -> bool:
    """Block payout requests and dispatch while a material exception is unresolved."""
    return bool(
        session.scalar(
            select(ReconciliationException.id)
            .where(
                ReconciliationException.merchant_id == merchant_id,
                ReconciliationException.material.is_(True),
                ReconciliationException.status.in_(("open", "investigating")),
            )
            .limit(1)
        )
    )


def lock_merchant_accounts(session: Session, merchant_id: str) -> None:
    account_ids = session.scalars(
        select(Account.id).where(Account.merchant_id == merchant_id).order_by(Account.id)
    ).all()
    for account_id in account_ids:
        session.scalar(
            select(Account)
            .where(Account.id == account_id)
            .with_for_update()
            .execution_options(populate_existing=True)
        )


def account_balance(session: Session, merchant_id: str, code: str) -> int:
    return int(
        session.scalar(
            text(
                """SELECT coalesce(sum(CASE WHEN p.side='credit' THEN
                    CASE WHEN a.code='provider_clearing' THEN -p.amount_minor
                    ELSE p.amount_minor END
                    ELSE CASE WHEN a.code='provider_clearing' THEN p.amount_minor
                    ELSE -p.amount_minor END
                    END),0) FROM accounts a LEFT JOIN postings p ON p.account_id=a.id
                    WHERE a.merchant_id=:merchant AND a.code=:code"""
            ),
            {"merchant": merchant_id, "code": code},
        )
        or 0
    )


def active_reserved(session: Session, merchant_id: str, *, refund_only: bool = False) -> int:
    query = (
        select(text("coalesce(sum(amount_minor),0)"))
        .select_from(Reservation)
        .where(Reservation.merchant_id == merchant_id, Reservation.status == "active")
    )
    if refund_only:
        query = query.where(Reservation.refund_id.is_not(None))
    return int(session.scalar(query) or 0)


def _idempotency(session: Session, merchant_id: str, path: str, key: str, body: dict[str, Any]):
    fingerprint = hashlib.sha256(
        json.dumps(body, sort_keys=True, separators=(",", ":")).encode()
    ).digest()
    prior = session.scalar(
        select(IdempotencyRecord)
        .where(
            IdempotencyRecord.merchant_id == merchant_id,
            IdempotencyRecord.method == "POST",
            IdempotencyRecord.action_path == path,
            IdempotencyRecord.key == key,
        )
        .execution_options(populate_existing=True)
    )
    if prior:
        if prior.fingerprint != fingerprint:
            raise DomainConflict("idempotency_key_reuse")
        return {"_replay": prior.response_body, "_status": prior.response_status}
    return fingerprint


def _save_idem(session, merchant, path, key, fingerprint, response, *, status_code: int = 202):
    session.add(
        IdempotencyRecord(
            id=new_id("idem"),
            organisation_id=merchant.organisation_id,
            merchant_id=merchant.id,
            method="POST",
            action_path=path,
            key=key,
            fingerprint=fingerprint,
            response_status=status_code,
            response_body=response,
        )
    )


def _event(
    session,
    *,
    merchant: Merchant,
    operation: Operation,
    correlation_id: str,
    payload: dict[str, Any],
):
    event_id = new_id("evt")
    event_type = f"payment.{operation.kind}.requested"
    envelope = {
        "event_id": event_id,
        "type": event_type,
        "schema_version": 1,
        "merchant_id": merchant.id,
        "operation_id": operation.id,
        "correlation_id": correlation_id,
        "trace_context": current_trace_context(),
        "causation_id": None,
        "occurred_at": datetime.now(UTC).isoformat().replace("+00:00", "Z"),
        "payload": payload,
    }
    session.add(
        OutboxEvent(
            id=new_id("out"),
            event_id=event_id,
            organisation_id=merchant.organisation_id,
            merchant_id=merchant.id,
            operation_id=operation.id,
            event_type=event_type,
            schema_version=1,
            payload=envelope,
        )
    )


def _audit(
    session,
    merchant,
    actor_type,
    actor_id,
    action,
    object_type,
    object_id,
    correlation_id,
    details=None,
    reason=None,
):
    session.add(
        AuditEvent(
            id=new_id("aud"),
            organisation_id=merchant.organisation_id,
            merchant_id=merchant.id,
            actor_type=actor_type,
            actor_id=actor_id,
            action=action,
            reason=reason,
            object_type=object_type,
            object_id=object_id,
            correlation_id=correlation_id,
            details=details or {},
        )
    )


def request_refund(
    session: Session,
    *,
    merchant_id: str,
    payment_id: str,
    amount_minor: int,
    idempotency_key: str,
    correlation_id: str,
    actor_id: str | None,
    actor_key_id: str | None = None,
):
    lock_merchant_accounts(session, merchant_id)
    payment = session.scalar(
        select(Payment)
        .where(Payment.id == payment_id, Payment.merchant_id == merchant_id)
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    if payment is None:
        raise LookupError("not_found")
    path = f"/v1/merchants/{merchant_id}/payments/{payment_id}/refunds"
    body = {"amount_minor": amount_minor}
    idem = _idempotency(session, merchant_id, path, idempotency_key, body)
    if isinstance(idem, dict):
        return {**idem["_replay"], "_status_code": idem["_status"]}
    if payment.status != "succeeded":
        raise DomainConflict("payment_not_refundable")
    refunds = session.scalars(
        select(Refund)
        .where(Refund.payment_id == payment_id)
        .with_for_update()
        .execution_options(populate_existing=True)
    ).all()
    pending_refund_ids = [r.id for r in refunds if r.status not in {"failed"}]
    reservations = (
        session.scalars(
            select(Reservation)
            .where(Reservation.refund_id.in_(pending_refund_ids), Reservation.status == "active")
            .with_for_update()
            .execution_options(populate_existing=True)
        ).all()
        if pending_refund_ids
        else []
    )
    succeeded = sum(r.amount_minor for r in refunds if r.status == "succeeded")
    held = sum(r.amount_minor for r in reservations)
    if amount_minor > payment.amount_minor - succeeded - held:
        raise DomainConflict("refund_capacity_exceeded")
    payable = account_balance(session, merchant_id, "merchant_payable")
    reserved = active_reserved(session, merchant_id)
    available = payable - reserved
    if amount_minor > available:
        raise DomainConflict("insufficient_funds", available_minor=available)
    refund = Refund(
        id=new_id("rfd"),
        organisation_id=payment.organisation_id,
        merchant_id=merchant_id,
        payment_id=payment_id,
        amount_minor=amount_minor,
        currency=payment.currency,
        status="accepted",
        requested_by_user_id=actor_id,
        requested_by_key_id=actor_key_id,
    )
    session.add(refund)
    session.flush()
    reservation = Reservation(
        id=new_id("rsv"),
        organisation_id=payment.organisation_id,
        merchant_id=merchant_id,
        refund_id=refund.id,
        currency=payment.currency,
        created_by_user_id=actor_id,
        amount_minor=amount_minor,
        status="active",
    )
    session.add(reservation)
    op = Operation(
        id=new_id("op"),
        organisation_id=payment.organisation_id,
        merchant_id=merchant_id,
        payment_id=None,
        refund_id=refund.id,
        payout_id=None,
        requested_by_user_id=actor_id,
        requested_by_key_id=actor_key_id,
        provider_reference="ref_" + new_id("x").split("_", 1)[1],
        kind="refund",
        amount_minor=amount_minor,
        currency=payment.currency,
        status="accepted",
    )
    session.add(op)
    session.flush()
    merchant = session.get(Merchant, merchant_id)
    assert merchant is not None
    _event(
        session,
        merchant=merchant,
        operation=op,
        correlation_id=correlation_id,
        payload={
            "refund_id": refund.id,
            "provider_reference": op.provider_reference,
            "original_reference": session.scalar(
                select(Operation.provider_reference).where(
                    Operation.payment_id == payment_id, Operation.kind == "capture"
                )
            ),
            "amount_minor": amount_minor,
            "currency": payment.currency,
        },
    )
    result = {
        "refund_id": refund.id,
        "operation_id": op.id,
        "status": "accepted",
        "amount_minor": amount_minor,
        "reserved_minor": amount_minor,
    }
    _save_idem(session, session.get(Merchant, merchant_id), path, idempotency_key, idem, result)
    _audit(
        session,
        session.get(Merchant, merchant_id),
        "user" if actor_id else "api_key",
        actor_id or actor_key_id or "unknown",
        "refund.requested",
        "refund",
        refund.id,
        correlation_id,
        {"amount_minor": amount_minor},
    )
    return result


def request_payout(
    session: Session,
    *,
    merchant_id: str,
    amount_minor: int,
    idempotency_key: str,
    correlation_id: str,
    actor_id: str | None,
    key_id: str | None,
):
    lock_merchant_accounts(session, merchant_id)
    merchant = session.get(Merchant, merchant_id)
    if merchant is None:
        raise LookupError("not_found")
    path = f"/v1/merchants/{merchant_id}/payouts"
    body = {"amount_minor": amount_minor}
    idem = _idempotency(session, merchant_id, path, idempotency_key, body)
    if isinstance(idem, dict):
        return {**idem["_replay"], "_status_code": idem["_status"]}
    if reconciliation_hold(session, merchant_id):
        raise DomainConflict("reconciliation_hold")
    payable = account_balance(session, merchant_id, "merchant_payable")
    available = payable - active_reserved(session, merchant_id)
    if amount_minor > available:
        raise DomainConflict("insufficient_funds", available_minor=available)
    api_key = session.get(ApiKey, key_id) if key_id else None
    key_owner = api_key.created_by_user_id if api_key is not None else None
    if key_id and key_owner is None:
        raise PermissionError("payout_key_missing_human_creator")
    payout = Payout(
        id=new_id("pyo"),
        organisation_id=merchant.organisation_id,
        merchant_id=merchant_id,
        amount_minor=amount_minor,
        currency="GBP",
        status="awaiting_approval",
        requested_by_user_id=actor_id or key_owner,
        requested_by_key_id=key_id,
        expires_at=datetime.now(UTC) + timedelta(hours=24),
    )
    session.add(payout)
    session.flush()
    session.add(
        Reservation(
            id=new_id("rsv"),
            organisation_id=merchant.organisation_id,
            merchant_id=merchant_id,
            payout_id=payout.id,
            currency="GBP",
            created_by_user_id=actor_id or key_owner,
            amount_minor=amount_minor,
            status="active",
        )
    )
    result = {
        "payout_id": payout.id,
        "status": payout.status,
        "amount_minor": amount_minor,
        "reserved_minor": amount_minor,
    }
    _save_idem(session, merchant, path, idempotency_key, idem, result)
    _audit(
        session,
        merchant,
        "user" if actor_id else "api_key",
        actor_id or key_id or "unknown",
        "payout.requested",
        "payout",
        payout.id,
        correlation_id,
        {"amount_minor": amount_minor},
    )
    return result


def decide_payout(
    session: Session,
    *,
    merchant_id: str,
    payout_id: str,
    reviewer_id: str,
    approve: bool,
    reason: str | None,
    correlation_id: str,
    idempotency_key: str,
):
    lock_merchant_accounts(session, merchant_id)
    payout = session.scalar(
        select(Payout)
        .where(Payout.id == payout_id, Payout.merchant_id == merchant_id)
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    if payout is None:
        raise LookupError("not_found")
    path = f"/v1/merchants/{merchant_id}/payouts/{payout_id}/{'approve' if approve else 'reject'}"
    body = {"reason": reason, "approve": approve}
    idem = _idempotency(session, merchant_id, path, idempotency_key, body)
    if isinstance(idem, dict):
        return {**idem["_replay"], "_status_code": idem["_status"]}
    if payout.status != "awaiting_approval":
        raise DomainConflict("payout_not_pending")
    if payout.requested_by_user_id == reviewer_id:
        raise DomainConflict("self_approval_forbidden" if approve else "self_rejection_forbidden")
    reservation = session.scalar(
        select(Reservation)
        .where(Reservation.payout_id == payout.id, Reservation.status == "active")
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    if reservation is None:
        raise DomainConflict("payout_reservation_missing")
    operation_id: str | None = None
    if approve:
        available = account_balance(session, merchant_id, "merchant_payable") - active_reserved(
            session, merchant_id
        )
        if payout.amount_minor > available + reservation.amount_minor:
            raise DomainConflict("insufficient_funds", available_minor=available)
        if reconciliation_hold(session, merchant_id):
            raise DomainConflict("reconciliation_hold")
        payout.status = "accepted"
        payout.approved_by_user_id = reviewer_id
        payout.decided_by_user_id = reviewer_id
        payout.decided_at = datetime.now(UTC)
        operation = Operation(
            id=new_id("op"),
            organisation_id=payout.organisation_id,
            merchant_id=merchant_id,
            payment_id=None,
            refund_id=None,
            payout_id=payout.id,
            requested_by_user_id=payout.requested_by_user_id,
            requested_by_key_id=payout.requested_by_key_id,
            provider_reference="pay_" + new_id("x").split("_", 1)[1],
            kind="payout",
            amount_minor=payout.amount_minor,
            currency=payout.currency,
            status="accepted",
        )
        session.add(operation)
        session.flush()
        operation_id = operation.id
        merchant = session.get(Merchant, merchant_id)
        assert merchant is not None
        _event(
            session,
            merchant=merchant,
            operation=operation,
            correlation_id=correlation_id,
            payload={
                "payout_id": payout.id,
                "provider_reference": operation.provider_reference,
                "amount_minor": payout.amount_minor,
                "currency": payout.currency,
            },
        )
        action = "payout.approved"
    else:
        reservation.status = "released"
        reservation.changed_at = datetime.now(UTC)
        payout.status = "rejected"
        payout.reason = reason
        payout.decided_by_user_id = reviewer_id
        payout.decided_at = datetime.now(UTC)
        action = "payout.rejected"
    _audit(
        session,
        session.get(Merchant, merchant_id),
        "user",
        reviewer_id,
        action,
        "payout",
        payout.id,
        correlation_id,
        {},
        reason,
    )
    result = {"payout_id": payout.id, "status": payout.status, "amount_minor": payout.amount_minor}
    if operation_id is not None:
        result["operation_id"] = operation_id
    merchant = session.get(Merchant, merchant_id)
    assert merchant is not None
    _save_idem(session, merchant, path, idempotency_key, idem, result, status_code=200)
    return result
