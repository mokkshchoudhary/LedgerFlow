"""Read models used by the operator overview, payments and ledger."""

import csv
import io
import json
from collections import defaultdict
from datetime import UTC, date, datetime, timedelta
from typing import Any

from fastapi import HTTPException
from sqlalchemy import and_, case, func, or_, select
from sqlalchemy.orm import Session

from ledgerflow.api.pagination import decode_bound_cursor, encode_bound_cursor
from ledgerflow.domain.financial import active_reserved
from ledgerflow.persistence.models import (
    Account,
    AuditEvent,
    CallbackReceipt,
    DeliveryAttempt,
    InboxEvent,
    Journal,
    Operation,
    OutboxEvent,
    Payment,
    Payout,
    Posting,
    ReconciliationException,
    Refund,
    Reservation,
    User,
)


def _bounds(
    start: datetime | None, end: datetime | None, now: datetime
) -> tuple[datetime, datetime]:
    first = start or now - timedelta(days=30)
    last = end or now
    if first.tzinfo is None or last.tzinfo is None or first >= last:
        raise HTTPException(422, detail="invalid_period")
    if (last - first).days > 3660:
        raise HTTPException(422, detail="period_too_large")
    return first.astimezone(UTC), last.astimezone(UTC)


def _account_balances(session: Session, merchant_id: str, as_of: datetime):
    delta = case(
        (
            Account.account_type == "asset",
            case((Posting.side == "debit", Posting.amount_minor), else_=-Posting.amount_minor),
        ),
        else_=case((Posting.side == "credit", Posting.amount_minor), else_=-Posting.amount_minor),
    )
    rows = session.execute(
        select(
            Account,
            func.coalesce(
                func.sum(case((Posting.side == "debit", Posting.amount_minor), else_=0)), 0
            ),
            func.coalesce(
                func.sum(case((Posting.side == "credit", Posting.amount_minor), else_=0)), 0
            ),
            func.coalesce(func.sum(delta), 0),
        )
        .outerjoin(Posting, and_(Posting.account_id == Account.id, Posting.created_at <= as_of))
        .where(Account.merchant_id == merchant_id)
        .group_by(Account.id)
        .order_by(Account.code)
    ).all()
    return [
        {
            "id": account.id,
            "code": account.code,
            "account_type": account.account_type,
            "currency": account.currency,
            "debit_minor": int(debit),
            "credit_minor": int(credit),
            "balance_minor": int(balance),
        }
        for account, debit, credit, balance in rows
    ]


def balance_view(
    session: Session, merchant_id: str, as_of: datetime | None = None
) -> dict[str, Any]:
    at = as_of or datetime.now(UTC)
    balances = {
        row["code"]: row["balance_minor"] for row in _account_balances(session, merchant_id, at)
    }
    reserved = active_reserved(session, merchant_id)
    open_exceptions = int(
        session.scalar(
            select(func.count())
            .select_from(ReconciliationException)
            .where(
                ReconciliationException.merchant_id == merchant_id,
                ReconciliationException.material.is_(True),
                ReconciliationException.status.in_(("open", "investigating")),
            )
        )
        or 0
    )
    payable = balances.get("merchant_payable", 0)
    return {
        "currency": "GBP",
        "payable_minor": payable,
        "reserved_minor": reserved,
        "available_minor": payable - reserved,
        "clearing_minor": balances.get("provider_clearing", 0),
        "revenue_minor": balances.get("platform_fee_revenue", 0),
        "as_of": at,
        "payout_hold": {
            "held": bool(open_exceptions),
            "reason": "Payouts are held while material reconciliation exceptions remain open."
            if open_exceptions
            else None,
            "open_exceptions": open_exceptions,
        },
    }


def overview(
    session: Session,
    merchant_id: str,
    start: datetime | None,
    end: datetime | None,
    now: datetime | None = None,
) -> dict[str, Any]:
    as_of = now or datetime.now(UTC)
    first, last = _bounds(start, end, as_of)
    utc_day = func.date(func.timezone("UTC", Journal.created_at))
    posted = session.execute(
        select(utc_day, Operation.kind, func.sum(Operation.amount_minor), func.count())
        .join(Journal, Journal.operation_id == Operation.id)
        .where(
            Operation.merchant_id == merchant_id,
            Journal.created_at >= first,
            Journal.created_at < last,
        )
        .group_by(utc_day, Operation.kind)
    ).all()
    fee_total = int(
        session.scalar(
            select(
                func.coalesce(
                    func.sum(
                        case(
                            (Posting.side == "credit", Posting.amount_minor),
                            else_=-Posting.amount_minor,
                        )
                    ),
                    0,
                )
            )
            .join(Account, Account.id == Posting.account_id)
            .join(Journal, Journal.id == Posting.journal_id)
            .where(
                Posting.merchant_id == merchant_id,
                Account.code == "platform_fee_revenue",
                Journal.created_at >= first,
                Journal.created_at < last,
            )
        )
        or 0
    )
    flows = {"capture": 0, "refund": 0, "payout": 0}
    counts = {"capture": 0, "refund": 0, "payout": 0}
    daily: dict[date, dict[str, int]] = defaultdict(
        lambda: {"capture": 0, "refund": 0, "payout": 0}
    )
    for posted_on, kind, amount, count in posted:
        flows[kind] += int(amount)
        counts[kind] += int(count)
        daily[posted_on][kind] += int(amount)
    balances = balance_view(session, merchant_id, as_of)
    pending_ops, unknown = session.execute(
        select(func.count(), func.count().filter(Operation.status == "unknown")).where(
            Operation.merchant_id == merchant_id,
            Operation.status.in_(("accepted", "processing", "unknown")),
        )
    ).one()
    awaiting_approval = int(
        session.scalar(
            select(func.count())
            .select_from(Payout)
            .where(Payout.merchant_id == merchant_id, Payout.status == "awaiting_approval")
        )
        or 0
    )
    open_count, open_absolute = session.execute(
        select(
            func.count(),
            func.coalesce(func.sum(func.abs(ReconciliationException.difference_minor)), 0),
        ).where(
            ReconciliationException.merchant_id == merchant_id,
            ReconciliationException.material.is_(True),
            ReconciliationException.status.in_(("open", "investigating")),
        )
    ).one()
    actions = []
    if unknown:
        actions.append(
            {
                "code": "unknown_operations",
                "severity": "critical",
                "title": "Resolve unknown operation outcomes.",
                "detail": (
                    "The processor may have accepted these operations; inspect their status "
                    "before retrying."
                ),
                "count": unknown,
                "href": "/payments?status=unknown",
            }
        )
    if awaiting_approval:
        actions.append(
            {
                "code": "payouts_awaiting_approval",
                "severity": "warning",
                "title": "Review payout requests.",
                "detail": "A different authorised reviewer must approve or reject each request.",
                "count": awaiting_approval,
                "href": "/payouts?status=awaiting_approval",
            }
        )
    if open_count:
        actions.append(
            {
                "code": "open_exceptions",
                "severity": "critical",
                "title": "Investigate reconciliation differences.",
                "detail": (
                    "Material exceptions hold new payout requests until they are resolved "
                    "with evidence."
                ),
                "count": open_count,
                "href": "/reconciliation?status=open",
            }
        )
    pending_outbox = int(
        session.scalar(
            select(func.count())
            .select_from(OutboxEvent)
            .where(OutboxEvent.merchant_id == merchant_id, OutboxEvent.published_at.is_(None))
        )
        or 0
    )
    if pending_outbox:
        actions.append(
            {
                "code": "pending_outbox",
                "severity": "warning",
                "title": "Check pending event delivery.",
                "detail": "Committed commands are waiting for RabbitMQ publication.",
                "count": pending_outbox,
                "href": "/activity",
            }
        )
    daily_rows = []
    day = first.date()
    final_day = (last - timedelta(microseconds=1)).date()
    while day <= final_day:
        value = daily.get(day, {"capture": 0, "refund": 0, "payout": 0})
        daily_rows.append(
            {
                "date": day.isoformat(),
                "captured_minor": value["capture"],
                "refunded_minor": value["refund"],
                "paid_out_minor": value["payout"],
            }
        )
        day += timedelta(days=1)
    return {
        "period": {"from": first, "to": last},
        "as_of": as_of,
        "flows": {
            "gross_captured_minor": flows["capture"],
            "refunded_minor": flows["refund"],
            "fees_minor": fee_total,
            "paid_out_minor": flows["payout"],
            "capture_count": counts["capture"],
            "refund_count": counts["refund"],
            "payout_count": counts["payout"],
        },
        "balances": {
            key: balances[key]
            for key in (
                "payable_minor",
                "reserved_minor",
                "available_minor",
                "clearing_minor",
                "revenue_minor",
            )
        },
        "pending": {
            "operations": pending_ops,
            "unknown": unknown,
            "awaiting_approval": awaiting_approval,
        },
        "open_exceptions": {
            "count": open_count,
            "absolute_minor": int(open_absolute),
        },
        "daily": daily_rows,
        "next_actions": actions,
    }


def _escape_prefix(value: str) -> str:
    return value.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


def _payment_rows(
    session: Session, rows: list[tuple[Payment, Operation | None]]
) -> list[dict[str, Any]]:
    if not rows:
        return []
    ids = [payment.id for payment, _ in rows]
    refund_rows = session.execute(
        select(Refund.payment_id, Refund.id, Refund.status, Refund.amount_minor)
        .where(Refund.payment_id.in_(ids))
        .order_by(Refund.created_at, Refund.id)
    ).all()
    refund_total: dict[str, int] = defaultdict(int)
    refund_ids: dict[str, list[str]] = defaultdict(list)
    for payment_id, refund_id, status, amount in refund_rows:
        refund_ids[payment_id].append(refund_id)
        if status == "succeeded":
            refund_total[payment_id] += amount
    pending_holds: dict[str, int] = defaultdict(int)
    if refund_ids:
        held = session.execute(
            select(Refund.payment_id, func.sum(Reservation.amount_minor))
            .join(Reservation, Reservation.refund_id == Refund.id)
            .where(Refund.payment_id.in_(ids), Reservation.status == "active")
            .group_by(Refund.payment_id)
        ).all()
        pending_holds.update({payment_id: int(amount) for payment_id, amount in held})
    result = []
    for payment, operation in rows:
        refunded = refund_total[payment.id]
        result.append(
            {
                "id": payment.id,
                "order_reference": payment.order_reference,
                "amount_minor": payment.amount_minor,
                "currency": payment.currency,
                "fee_minor": payment.fee_minor,
                "status": payment.status,
                "created_at": payment.created_at,
                "operation_id": operation.id if operation else None,
                "provider_reference": operation.provider_reference if operation else None,
                "refunded_minor": refunded,
                "refundable_minor": max(
                    payment.amount_minor - refunded - pending_holds[payment.id], 0
                )
                if payment.status == "succeeded"
                else 0,
            }
        )
    return result


def list_payments(
    session: Session,
    merchant_id: str,
    *,
    query: str | None,
    status: str | None,
    start: datetime | None,
    end: datetime | None,
    limit: int,
    cursor: str | None,
):
    if (start and start.tzinfo is None) or (end and end.tzinfo is None):
        raise HTTPException(422, detail="timestamp_timezone_required")
    if start and end and start >= end:
        raise HTTPException(422, detail="invalid_period")
    filters: dict[str, object] = {
        "merchant_id": merchant_id,
        "q": query or "",
        "status": status or "",
        "from": start.astimezone(UTC).isoformat() if start else None,
        "to": end.astimezone(UTC).isoformat() if end else None,
    }
    stmt = (
        select(Payment, Operation)
        .outerjoin(Operation, and_(Operation.payment_id == Payment.id, Operation.kind == "capture"))
        .where(Payment.merchant_id == merchant_id)
    )
    if status:
        stmt = stmt.where(Payment.status == status)
    if start:
        stmt = stmt.where(Payment.created_at >= start)
    if end:
        stmt = stmt.where(Payment.created_at < end)
    if query:
        escaped = _escape_prefix(query) + "%"
        stmt = stmt.where(
            or_(
                Payment.order_reference.ilike(escaped, escape="\\"),
                Operation.id.ilike(escaped, escape="\\"),
                Operation.provider_reference.ilike(escaped, escape="\\"),
            )
        )
    if cursor:
        value, row_id = decode_bound_cursor(cursor, filters)
        try:
            created_at = datetime.fromisoformat(value)
        except ValueError:
            raise HTTPException(422, detail="invalid_cursor") from None
        stmt = stmt.where(
            or_(
                Payment.created_at < created_at,
                and_(Payment.created_at == created_at, Payment.id < row_id),
            )
        )
    selected = session.execute(
        stmt.order_by(Payment.created_at.desc(), Payment.id.desc()).limit(limit + 1)
    ).all()
    has_more = len(selected) > limit
    rows = selected[:limit]
    next_cursor = (
        encode_bound_cursor(rows[-1][0].created_at.isoformat(), rows[-1][0].id, filters)
        if has_more and rows
        else None
    )
    return _payment_rows(
        session, [(payment, operation) for payment, operation in rows]
    ), next_cursor


def _actor_view(session: Session, user_id: str | None, key_id: str | None) -> dict[str, str]:
    if user_id:
        user = session.get(User, user_id)
        return {"type": "user", "id": user_id, "name": user.username if user else "Removed user"}
    if key_id:
        from ledgerflow.persistence.models import ApiKey

        key = session.get(ApiKey, key_id)
        return {"type": "api_key", "id": key_id, "name": key.label if key else "Revoked key"}
    return {"type": "system", "id": "system", "name": "LedgerFlow"}


def _effect_explanation(status: str, requests: int, ignored: int) -> str:
    if status == "unknown":
        return (
            "The processor's answer is not known yet, so nothing has been posted. LedgerFlow asks "
            "about the same reference instead of charging again."
        )
    if status == "failed":
        return "The processor declined the capture, so no journal was posted."
    if status != "succeeded":
        return "The capture has not finished, so nothing has been posted yet."
    parts = ["One capture succeeded and one journal was posted."]
    if requests > 1:
        parts.append(
            f"All {requests} processor requests used the same reference, so the processor kept "
            "one capture."
        )
    if ignored:
        noun = "callback was" if ignored == 1 else "callbacks were"
        parts.append(f"{ignored} repeated or out-of-date {noun} recorded and ignored.")
    return " ".join(parts)


def payment_detail(session: Session, merchant_id: str, payment_id: str) -> dict[str, Any] | None:
    payment = session.scalar(
        select(Payment).where(Payment.id == payment_id, Payment.merchant_id == merchant_id)
    )
    if payment is None:
        return None
    operation = session.scalar(
        select(Operation).where(Operation.payment_id == payment.id, Operation.kind == "capture")
    )
    summary = _payment_rows(session, [(payment, operation)])[0]
    refunds = list(
        session.scalars(
            select(Refund)
            .where(Refund.payment_id == payment.id)
            .order_by(Refund.created_at, Refund.id)
        ).all()
    )
    refund_ops = (
        list(
            session.scalars(
                select(Operation).where(Operation.refund_id.in_([r.id for r in refunds]))
            ).all()
        )
        if refunds
        else []
    )
    op_by_refund = {row.refund_id: row for row in refund_ops}
    reservations = (
        list(
            session.scalars(
                select(Reservation)
                .where(Reservation.refund_id.in_([r.id for r in refunds]))
                .order_by(Reservation.created_at.desc())
            ).all()
        )
        if refunds
        else []
    )
    reservation_by_refund = {row.refund_id: row for row in reservations}
    refund_journals = (
        list(
            session.scalars(
                select(Journal).where(Journal.operation_id.in_([row.id for row in refund_ops]))
            ).all()
        )
        if refund_ops
        else []
    )
    journal_by_operation = {row.operation_id: row for row in refund_journals}
    refund_timeline_audits = (
        list(
            session.scalars(
                select(AuditEvent)
                .where(
                    AuditEvent.object_type == "refund",
                    AuditEvent.object_id.in_([r.id for r in refunds]),
                )
                .order_by(AuditEvent.created_at, AuditEvent.id)
            ).all()
        )
        if refunds
        else []
    )
    audits_by_refund: dict[str, list[AuditEvent]] = defaultdict(list)
    for item in refund_timeline_audits:
        audits_by_refund[item.object_id].append(item)
    refund_views = []
    for refund in refunds:
        ref_op = op_by_refund.get(refund.id)
        reservation = reservation_by_refund.get(refund.id)
        refund_views.append(
            {
                "refund_id": refund.id,
                "payment_id": refund.payment_id,
                "order_reference": payment.order_reference,
                "amount_minor": refund.amount_minor,
                "currency": refund.currency,
                "status": refund.status,
                "created_at": refund.created_at,
                "operation_id": ref_op.id if ref_op else None,
                "provider_reference": ref_op.provider_reference if ref_op else None,
                "requested_by": _actor_view(
                    session, refund.requested_by_user_id, refund.requested_by_key_id
                ),
                "reservation": {
                    "status": reservation.status,
                    "amount_minor": reservation.amount_minor,
                    "changed_at": reservation.changed_at,
                }
                if reservation
                else None,
                "journal_id": journal_by_operation[ref_op.id].id
                if ref_op and ref_op.id in journal_by_operation
                else None,
                "failure_code": refund.failure_code,
                "timeline": [
                    {
                        "id": audit.id,
                        "at": audit.created_at,
                        "type": "decision"
                        if "decision" in audit.action or "rejected" in audit.action
                        else "state",
                        "title": audit.action.replace(".", " ").replace("_", " ").capitalize()
                        + ".",
                        "detail": audit.reason,
                        "outcome": "failed"
                        if "failed" in audit.action or "rejected" in audit.action
                        else "ok",
                        "link": {"kind": "refund", "id": refund.id},
                    }
                    for audit in audits_by_refund[refund.id]
                ],
            }
        )
    timeline: list[dict[str, Any]] = [
        {
            "id": f"command-{payment.id}",
            "at": payment.created_at,
            "type": "command",
            "title": "Payment command accepted.",
            "detail": (
                f"Order {payment.order_reference} was accepted for {payment.amount_minor} pence."
            ),
            "outcome": "ok",
            "link": {"kind": "payment", "id": payment.id},
        }
    ]
    outbox = []
    if operation:
        outbox = list(
            session.scalars(
                select(OutboxEvent)
                .where(OutboxEvent.operation_id == operation.id)
                .order_by(OutboxEvent.created_at, OutboxEvent.id)
            ).all()
        )
        for event in outbox:
            requested = event.event_type.endswith(".requested")
            status = event.event_type.removeprefix("operation.")
            subject = "Payment request" if requested else f'Status "{status}"'
            detail = (
                "The outbox keeps the accepted command until the broker has confirmed it."
                if requested
                else "Other parts of LedgerFlow learn the status from this message."
            )
            timeline.append(
                {
                    "id": f"publish-{event.id}",
                    "at": event.published_at or event.created_at,
                    "type": "publish",
                    "title": f"{subject} published."
                    if event.published_at
                    else f"{subject} is waiting to be published.",
                    "detail": detail,
                    "outcome": "ok" if event.published_at else "waiting",
                    "link": {"kind": "payment", "id": payment.id},
                }
            )
    operation_ids = [operation.id] if operation else []
    if operation_ids:
        attempts = list(
            session.scalars(
                select(DeliveryAttempt)
                .where(DeliveryAttempt.operation_id.in_(operation_ids))
                .order_by(DeliveryAttempt.created_at, DeliveryAttempt.id)
            ).all()
        )
        callback_receipts = list(
            session.scalars(
                select(CallbackReceipt)
                .where(CallbackReceipt.operation_id.in_(operation_ids))
                .order_by(CallbackReceipt.created_at, CallbackReceipt.id)
            ).all()
        )
        inboxes = (
            list(
                session.scalars(
                    select(InboxEvent)
                    .where(InboxEvent.event_id.in_([event.event_id for event in outbox]))
                    .order_by(InboxEvent.updated_at, InboxEvent.id)
                ).all()
            )
            if outbox
            else []
        )
        journals = list(
            session.scalars(
                select(Journal)
                .where(Journal.operation_id.in_(operation_ids))
                .order_by(Journal.created_at, Journal.id)
            ).all()
        )
    else:
        attempts, callback_receipts, inboxes, journals = [], [], [], []
    # Callback deliveries are in the same table. The timeline shows them through their receipts.
    provider_attempts = [item for item in attempts if item.channel == "provider_http"]
    for number, attempt in enumerate(provider_attempts, start=1):
        timeline.append(
            {
                "id": attempt.id,
                "at": attempt.created_at,
                "type": "http_attempt",
                "title": f"Processor request attempt {number}.",
                "detail": f"The processor answered with HTTP {attempt.http_status}."
                if attempt.http_status
                else "The answer was lost, so the result is unknown."
                if attempt.outcome == "network_error"
                else f"{attempt.outcome.replace('_', ' ').capitalize()}.",
                "outcome": "failed"
                if attempt.outcome
                in {"http_error", "network_error", "invalid_response", "rejected"}
                else "ok",
                "link": {"kind": "payment", "id": payment.id},
            }
        )
    if operation and operation.status in {"succeeded", "failed", "unknown"}:
        timeline.append(
            {
                "id": f"provider-result-{operation.id}",
                "at": operation.updated_at,
                "type": "provider_result",
                "title": f"Provider outcome is {operation.status}.",
                "detail": (
                    f"The provider reference {operation.provider_reference} remains stable "
                    "across retries."
                ),
                "outcome": "waiting"
                if operation.status == "unknown"
                else "failed"
                if operation.status == "failed"
                else "ok",
                "link": {"kind": "payment", "id": payment.id},
            }
        )
    for receipt in callback_receipts:
        duplicate = receipt.result in {"duplicate", "stale"}
        timeline.append(
            {
                "id": receipt.delivery_id,
                "at": receipt.created_at,
                "type": "redelivery" if duplicate else "callback",
                "title": "Duplicate callback ignored."
                if receipt.result == "duplicate"
                else "Stale callback ignored."
                if receipt.result == "stale"
                else "Provider callback received.",
                "detail": (
                    f"Callback event {receipt.event_id} was {receipt.result.replace('_', ' ')}."
                ),
                "outcome": "ignored"
                if duplicate
                else "failed"
                if receipt.result in {"rejected", "identity_mismatch", "investigation"}
                else "ok",
                "link": {"kind": "payment", "id": payment.id},
            }
        )
    for inbox in inboxes:
        if inbox.attempt_count > 1:
            timeline.append(
                {
                    "id": f"redelivery-{inbox.id}",
                    "at": inbox.updated_at,
                    "type": "redelivery",
                    "title": f"Message delivery retries: {inbox.attempt_count - 1}.",
                    "detail": (
                        "The consumer inbox preserves one logical event across delivery attempts."
                    ),
                    "outcome": "ignored",
                    "link": {"kind": "payment", "id": payment.id},
                }
            )
    audits = list(
        session.scalars(
            select(AuditEvent)
            .where(
                AuditEvent.merchant_id == merchant_id,
                AuditEvent.object_id.in_([payment.id, *operation_ids]),
            )
            .order_by(AuditEvent.created_at, AuditEvent.id)
        ).all()
    )
    for audit in audits:
        timeline.append(
            {
                "id": audit.id,
                "at": audit.created_at,
                "type": "state",
                "title": audit.action.replace(".", " ").replace("_", " ").capitalize() + ".",
                "detail": audit.reason,
                "outcome": "failed" if "failed" in audit.action else "ok",
                "link": {"kind": "payment", "id": payment.id},
            }
        )
    for journal in journals:
        timeline.append(
            {
                "id": f"journal-{journal.id}",
                "at": journal.created_at,
                "type": "journal",
                "title": "Capture journal posted.",
                "detail": f"Journal {journal.id} records the successful capture once.",
                "outcome": "ok",
                "link": {"kind": "journal", "id": journal.id},
            }
        )
    timeline.sort(key=lambda row: (row["at"], row["id"]))
    succeeded = payment.status == "succeeded"
    refunded = sum(row.amount_minor for row in refunds if row.status == "succeeded")
    pending = sum(
        row.amount_minor for row in refunds if row.status in {"accepted", "processing", "unknown"}
    )
    available = balance_view(session, merchant_id)["available_minor"]
    refundable_minor = max(payment.amount_minor - refunded - pending, 0) if succeeded else 0
    blocked = None
    if not succeeded:
        blocked = "Refunds can be requested after the capture succeeds."
    elif refundable_minor <= 0:
        blocked = "No refundable amount remains for this payment."
    elif available <= 0:
        blocked = "No merchant funds are available to reserve for a refund."
    journal_id = journals[0].id if journals else None
    callback_count = len(callback_receipts)
    duplicate_count = sum(item.result == "duplicate" for item in callback_receipts)
    return {
        **summary,
        "fee_rule": payment.fee_rule,
        "journal_id": journal_id,
        "retry_risk_reason": (
            "The processor may already have captured this payment. Retrying with a new "
            "reference could charge twice; inspect or retry the original operation."
            if operation and operation.status == "unknown"
            else None
        ),
        "refundable": {
            "captured_minor": payment.amount_minor if succeeded else 0,
            "refunded_minor": refunded,
            "pending_minor": pending,
            "refundable_minor": refundable_minor,
            "merchant_available_minor": available,
            "max_request_minor": max(min(refundable_minor, available), 0),
            "blocked_reason": blocked,
        },
        "refunds": refund_views,
        "effect": {
            "http_attempts": len(provider_attempts),
            "provider_operations": 1 if operation and operation.provider_operation_id else 0,
            "callbacks_received": callback_count,
            "duplicates_ignored": duplicate_count,
            "journals": len(journals),
            "explanation": _effect_explanation(
                payment.status,
                len(provider_attempts),
                sum(item.result in {"duplicate", "stale"} for item in callback_receipts),
            ),
        },
        "timeline": timeline,
    }


def ledger_accounts(session: Session, merchant_id: str, as_of: datetime | None = None):
    at = as_of or datetime.now(UTC)
    return {"as_of": at, "items": _account_balances(session, merchant_id, at)}


def _date_filters(
    start: datetime | None, end: datetime | None, extra: dict[str, object] | None = None
):
    if (start and start.tzinfo is None) or (end and end.tzinfo is None):
        raise HTTPException(422, detail="timestamp_timezone_required")
    if start and end and start >= end:
        raise HTTPException(422, detail="invalid_period")
    values: dict[str, object] = {
        "from": start.astimezone(UTC).isoformat() if start else None,
        "to": end.astimezone(UTC).isoformat() if end else None,
    }
    if extra:
        values.update(extra)
    return values


def account_postings(
    session: Session,
    merchant_id: str,
    account_id: str,
    *,
    start: datetime | None,
    end: datetime | None,
    limit: int,
    cursor: str | None,
):
    account = session.scalar(
        select(Account).where(Account.id == account_id, Account.merchant_id == merchant_id)
    )
    if account is None:
        return None
    filters = _date_filters(start, end, {"merchant_id": merchant_id, "account_id": account_id})
    stmt = (
        select(Posting, Journal, Operation)
        .join(Journal, Journal.id == Posting.journal_id)
        .join(Operation, Operation.id == Journal.operation_id)
        .where(Posting.account_id == account_id, Posting.merchant_id == merchant_id)
    )
    if start:
        stmt = stmt.where(Posting.created_at >= start)
    if end:
        stmt = stmt.where(Posting.created_at < end)
    if cursor:
        value, row_id = decode_bound_cursor(cursor, filters)
        after_at = datetime.fromisoformat(value)
        stmt = stmt.where(
            or_(
                Posting.created_at > after_at,
                and_(Posting.created_at == after_at, Posting.id > row_id),
            )
        )
    rows = session.execute(stmt.order_by(Posting.created_at, Posting.id).limit(limit + 1)).all()
    has_more = len(rows) > limit
    selected = rows[:limit]
    if not selected:
        return {"items": [], "next_cursor": None}
    first_posting = selected[0][0]
    prior_delta = case(
        (
            Posting.side == ("debit" if account.account_type == "asset" else "credit"),
            Posting.amount_minor,
        ),
        else_=-Posting.amount_minor,
    )
    running = int(
        session.scalar(
            select(func.coalesce(func.sum(prior_delta), 0)).where(
                Posting.account_id == account_id,
                or_(
                    Posting.created_at < first_posting.created_at,
                    and_(
                        Posting.created_at == first_posting.created_at,
                        Posting.id < first_posting.id,
                    ),
                ),
            )
        )
        or 0
    )
    values = []
    for posting, journal, operation in selected:
        delta = (
            posting.amount_minor
            if (posting.side == "debit") == (account.account_type == "asset")
            else -posting.amount_minor
        )
        running += delta
        values.append(
            {
                "posting_id": posting.id,
                "journal_id": journal.id,
                "event_reference": journal.event_reference,
                "kind": operation.kind,
                "side": posting.side,
                "amount_minor": posting.amount_minor,
                "running_balance_minor": running,
                "created_at": posting.created_at,
            }
        )
    next_cursor = (
        encode_bound_cursor(selected[-1][0].created_at.isoformat(), selected[-1][0].id, filters)
        if has_more
        else None
    )
    return {"items": values, "next_cursor": next_cursor}


def _journal_summary(operation: Operation, journal: Journal, total: int) -> dict[str, Any]:
    if operation.kind == "capture":
        source_id = operation.payment_id
        source_kind = "payment"
    elif operation.kind == "refund":
        source_id = operation.refund_id
        source_kind = "refund"
    else:
        source_id = operation.payout_id
        source_kind = "payout"
    return {
        "id": journal.id,
        "operation_id": operation.id,
        "event_reference": journal.event_reference,
        "kind": operation.kind,
        "currency": journal.currency,
        "total_minor": total,
        "created_at": journal.created_at,
        "source": {"kind": source_kind, "id": source_id or ""},
    }


def list_journals(
    session: Session,
    merchant_id: str,
    *,
    start: datetime | None,
    end: datetime | None,
    kind: str | None,
    limit: int,
    cursor: str | None,
):
    filters = _date_filters(start, end, {"merchant_id": merchant_id, "kind": kind or ""})
    stmt = (
        select(Journal, Operation)
        .join(Operation, Operation.id == Journal.operation_id)
        .where(Journal.merchant_id == merchant_id)
    )
    if start:
        stmt = stmt.where(Journal.created_at >= start)
    if end:
        stmt = stmt.where(Journal.created_at < end)
    if kind:
        stmt = stmt.where(Operation.kind == kind)
    if cursor:
        value, row_id = decode_bound_cursor(cursor, filters)
        before_at = datetime.fromisoformat(value)
        stmt = stmt.where(
            or_(
                Journal.created_at < before_at,
                and_(Journal.created_at == before_at, Journal.id < row_id),
            )
        )
    rows = session.execute(
        stmt.order_by(Journal.created_at.desc(), Journal.id.desc()).limit(limit + 1)
    ).all()
    has_more = len(rows) > limit
    selected = rows[:limit]
    journal_ids = [journal.id for journal, _ in selected]
    totals = (
        dict(
            session.execute(
                select(
                    Posting.journal_id,
                    func.sum(case((Posting.side == "debit", Posting.amount_minor), else_=0)),
                )
                .where(Posting.journal_id.in_(journal_ids))
                .group_by(Posting.journal_id)
            ).all()
        )
        if journal_ids
        else {}
    )
    values = [
        _journal_summary(operation, journal, int(totals.get(journal.id) or 0))
        for journal, operation in selected
    ]
    next_cursor = (
        encode_bound_cursor(selected[-1][0].created_at.isoformat(), selected[-1][0].id, filters)
        if has_more
        else None
    )
    return values, next_cursor


def payout_rows(
    session: Session,
    merchant_id: str,
    *,
    status: str | None,
    limit: int,
    cursor: str | None,
):
    filters: dict[str, object] = {"merchant_id": merchant_id, "status": status or ""}
    statement = select(Payout).where(Payout.merchant_id == merchant_id)
    if status:
        statement = statement.where(Payout.status == status)
    if cursor:
        value, row_id = decode_bound_cursor(cursor, filters)
        before_at = datetime.fromisoformat(value)
        statement = statement.where(
            or_(
                Payout.created_at < before_at,
                and_(Payout.created_at == before_at, Payout.id < row_id),
            )
        )
    rows = list(
        session.scalars(
            statement.order_by(Payout.created_at.desc(), Payout.id.desc()).limit(limit + 1)
        ).all()
    )
    has_more = len(rows) > limit
    selected = rows[:limit]
    next_cursor = (
        encode_bound_cursor(selected[-1].created_at.isoformat(), selected[-1].id, filters)
        if has_more and selected
        else None
    )
    return selected, next_cursor


def journal_detail(session: Session, merchant_id: str, journal_id: str):
    row = session.execute(
        select(Journal, Operation)
        .join(Operation, Operation.id == Journal.operation_id)
        .where(Journal.id == journal_id, Journal.merchant_id == merchant_id)
    ).first()
    if row is None:
        return None
    journal, operation = row
    postings = session.execute(
        select(Posting, Account)
        .join(Account, Account.id == Posting.account_id)
        .where(Posting.journal_id == journal.id)
        .order_by(Account.code, Posting.id)
    ).all()
    total = sum(posting.amount_minor for posting, _ in postings if posting.side == "debit")
    return {
        **_journal_summary(operation, journal, total),
        "postings": [
            {
                "account_id": account.id,
                "account_code": account.code,
                "account_type": account.account_type,
                "side": posting.side,
                "amount_minor": posting.amount_minor,
            }
            for posting, account in postings
        ],
    }


def trial_balance(session: Session, merchant_id: str, as_of: datetime | None = None):
    at = as_of or datetime.now(UTC)
    if at.tzinfo is None:
        raise HTTPException(422, detail="timestamp_timezone_required")
    at = at.astimezone(UTC)
    totals = (
        select(
            Posting.account_id.label("account_id"),
            func.sum(case((Posting.side == "debit", Posting.amount_minor), else_=0)).label(
                "debit_minor"
            ),
            func.sum(case((Posting.side == "credit", Posting.amount_minor), else_=0)).label(
                "credit_minor"
            ),
        )
        .join(Journal, Journal.id == Posting.journal_id)
        .where(Posting.merchant_id == merchant_id, Journal.created_at <= at)
        .group_by(Posting.account_id)
        .subquery()
    )
    accounts = session.execute(
        select(
            Account,
            func.coalesce(totals.c.debit_minor, 0),
            func.coalesce(totals.c.credit_minor, 0),
        )
        .outerjoin(totals, totals.c.account_id == Account.id)
        .where(Account.merchant_id == merchant_id)
        .order_by(Account.code)
    ).all()
    rows_data: list[dict[str, str | int]] = []
    for account, debit_raw, credit_raw in accounts:
        debit, credit = int(debit_raw), int(credit_raw)
        balance = debit - credit if account.account_type == "asset" else credit - debit
        rows_data.append(
            {
                "code": account.code,
                "account_type": account.account_type,
                "debit_minor": debit,
                "credit_minor": credit,
                "balance_minor": balance,
            }
        )
    total_debit = sum(int(row["debit_minor"]) for row in rows_data)
    total_credit = sum(int(row["credit_minor"]) for row in rows_data)
    journal_count = int(
        session.scalar(
            select(func.count())
            .select_from(Journal)
            .where(Journal.merchant_id == merchant_id, Journal.created_at <= at)
        )
        or 0
    )
    posting_count = int(
        session.scalar(
            select(func.count())
            .select_from(Posting)
            .join(Journal, Journal.id == Posting.journal_id)
            .where(Posting.merchant_id == merchant_id, Journal.created_at <= at)
        )
        or 0
    )
    return {
        "as_of": at,
        "rows": rows_data,
        "total_debit_minor": total_debit,
        "total_credit_minor": total_credit,
        "balanced": total_debit == total_credit,
        "journal_count": journal_count,
        "posting_count": posting_count,
    }


def export_journals(session: Session, merchant_id: str, fmt: str, start: datetime, end: datetime):
    if start.tzinfo is None or end.tzinfo is None or start >= end:
        raise HTTPException(422, detail="invalid_period")
    if (end - start).days > 3660:
        raise HTTPException(422, detail="period_too_large")
    rows = session.execute(
        select(Journal, Operation, Posting, Account)
        .join(Operation, Operation.id == Journal.operation_id)
        .join(Posting, Posting.journal_id == Journal.id)
        .join(Account, Account.id == Posting.account_id)
        .where(
            Journal.merchant_id == merchant_id,
            Journal.created_at >= start,
            Journal.created_at < end,
        )
        .order_by(Journal.created_at, Journal.id, Account.code, Posting.id)
    ).all()
    records = [
        {
            "journal_id": journal.id,
            "operation_id": operation.id,
            "event_reference": _safe_text(journal.event_reference),
            "kind": operation.kind,
            "source_id": operation.payment_id or operation.refund_id or operation.payout_id,
            "currency": journal.currency,
            "account_code": account.code,
            "account_type": account.account_type,
            "side": posting.side,
            "amount_minor": posting.amount_minor,
            "created_at": journal.created_at.isoformat(),
        }
        for journal, operation, posting, account in rows
    ]
    if fmt == "json":
        body = json.dumps(
            {
                "merchant_id": merchant_id,
                "from": start.isoformat(),
                "to": end.isoformat(),
                "items": records,
            },
            separators=(",", ":"),
        )
        return body, "application/json", "journals.json"
    stream = io.StringIO(newline="")
    writer = csv.DictWriter(
        stream,
        fieldnames=list(records[0])
        if records
        else [
            "journal_id",
            "operation_id",
            "event_reference",
            "kind",
            "source_id",
            "currency",
            "account_code",
            "account_type",
            "side",
            "amount_minor",
            "created_at",
        ],
    )
    writer.writeheader()
    writer.writerows(records)
    return stream.getvalue(), "text/csv; charset=utf-8", "journals.csv"


def _safe_text(value: Any) -> str:
    text = str(value)
    return "'" + text if text.startswith(("=", "+", "-", "@", "\t", "\r")) else text
