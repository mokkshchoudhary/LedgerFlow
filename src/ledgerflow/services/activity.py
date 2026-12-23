"""Operational queue and exception summaries, independent of the HTTP routes."""

from datetime import UTC, datetime, timedelta
from typing import Any

import pika
from sqlalchemy import case, func, or_, select
from sqlalchemy.orm import Session

from ledgerflow.config import Settings
from ledgerflow.messaging.broker import (
    DEAD_QUEUE,
    RETRY_LEVELS,
    activity_queue,
    connection,
    resource_name,
    retry_queue,
    work_queue,
)
from ledgerflow.persistence.models import (
    AuditEvent,
    DeadLetter,
    DeliveryAttempt,
    InboxEvent,
    Investigation,
    Operation,
    OutboxEvent,
    User,
)
from ledgerflow.verification import check_invariants


def queue_status(settings: Settings) -> list[dict[str, Any]]:
    names = [
        (work_queue(settings), "Provider operation requests"),
        (activity_queue(settings), "Status notifications, kept for up to one day"),
        *(
            (retry_queue(level, settings), f"Delayed retry queue ({level}s)")
            for level in RETRY_LEVELS
        ),
        (resource_name(DEAD_QUEUE, settings), "Poison messages awaiting redrive"),
    ]
    result = []
    connection_obj = None
    try:
        connection_obj = connection(settings, connect_timeout=2)
        channel = connection_obj.channel()
        for name, purpose in names:
            method = channel.queue_declare(queue=name, passive=True).method
            result.append(
                {
                    "name": name,
                    "purpose": purpose,
                    "messages": int(method.message_count or 0),
                    "available": True,
                }
            )
    except (pika.exceptions.AMQPError, OSError, TimeoutError):
        return [
            {"name": name, "purpose": purpose, "messages": None, "available": False}
            for name, purpose in names
        ]
    finally:
        if connection_obj is not None and connection_obj.is_open:
            connection_obj.close()
    return result


def system_activity(
    session: Session, merchant_id: str, settings: Settings, now: datetime | None = None
) -> dict[str, Any]:
    at = now or datetime.now(UTC)
    outbox_count, oldest_at = session.execute(
        select(func.count(OutboxEvent.id), func.min(OutboxEvent.created_at)).where(
            OutboxEvent.merchant_id == merchant_id, OutboxEvent.published_at.is_(None)
        )
    ).one()
    pending = int(outbox_count or 0)
    oldest = max(0, int((at - oldest_at).total_seconds())) if oldest_at else None
    processing = int(
        session.scalar(
            select(func.count())
            .select_from(Operation)
            .where(
                Operation.merchant_id == merchant_id,
                Operation.status.in_(("accepted", "processing")),
            )
        )
        or 0
    )
    unknown = int(
        session.scalar(
            select(func.count())
            .select_from(Operation)
            .where(Operation.merchant_id == merchant_id, Operation.status == "unknown")
        )
        or 0
    )
    needs_attention = int(
        session.scalar(
            select(func.count())
            .select_from(Operation)
            .where(Operation.merchant_id == merchant_id, Operation.needs_attention.is_(True))
        )
        or 0
    )
    recent_cutoff = at - timedelta(hours=1)
    unresolved = or_(
        Operation.status.in_(("accepted", "processing", "unknown")),
        Operation.needs_attention.is_(True),
    )
    operation_rows = list(
        session.scalars(
            select(Operation)
            .where(
                Operation.merchant_id == merchant_id,
                or_(unresolved, Operation.updated_at >= recent_cutoff),
            )
            # Unresolved work first, oldest at the top; then what finished most recently.
            .order_by(
                case((unresolved, 0), else_=1),
                case((unresolved, Operation.created_at)),
                Operation.updated_at.desc(),
                Operation.id,
            )
            .limit(100)
        ).all()
    )
    operation_ids = [row.id for row in operation_rows]
    attempts = (
        session.execute(
            select(DeliveryAttempt.operation_id, func.count())
            .where(
                DeliveryAttempt.operation_id.in_(operation_ids),
                DeliveryAttempt.channel == "provider_http",
            )
            .group_by(DeliveryAttempt.operation_id)
        ).all()
        if operation_ids
        else []
    )
    attempts_by_operation = {operation_id: int(count) for operation_id, count in attempts}
    investigations = (
        session.scalars(
            select(Investigation)
            .where(Investigation.operation_id.in_(operation_ids))
            .order_by(Investigation.created_at.desc(), Investigation.id.desc())
        ).all()
        if operation_ids
        else []
    )
    reason_by_operation: dict[str, str] = {}
    for item in investigations:
        reason_by_operation.setdefault(
            item.operation_id, item.reason.replace("_", " ").capitalize() + "."
        )
    items = []
    for op in operation_rows:
        if op.payment_id:
            href = f"/payments/{op.payment_id}"
        elif op.refund_id:
            href = f"/refunds/{op.refund_id}"
        else:
            href = f"/payouts/{op.payout_id}"
        items.append(
            {
                "operation_id": op.id,
                "kind": op.kind,
                "status": op.status,
                "provider_reference": op.provider_reference,
                "amount_minor": op.amount_minor,
                "age_seconds": max(0, int((at - op.created_at).total_seconds())),
                "attempts": attempts_by_operation.get(op.id, 0),
                "next_check_at": op.next_check_at,
                "reason": reason_by_operation.get(op.id),
                "href": href,
            }
        )
    violations = check_invariants(session, merchant_id)
    return {
        "as_of": at,
        "outbox": {"pending": pending, "oldest_seconds": oldest},
        "queues": queue_status(settings),
        "operations": {
            "processing": processing,
            "unknown": unknown,
            "needs_attention": needs_attention,
        },
        "items": items,
        "invariants": {
            "checked_at": at,
            "ok": not violations,
            "failures": [{"code": item.code, "detail": item.detail} for item in violations],
        },
    }


def list_dead_letters(session: Session, merchant_id: str, limit: int, cursor: str | None):
    from ledgerflow.api.pagination import page_query

    rows, next_cursor = page_query(session, DeadLetter, merchant_id, limit, cursor)
    event_ids = [row.event_id for row in rows]
    attempts = (
        {
            event_id: int(count)
            for event_id, count in session.execute(
                select(InboxEvent.event_id, InboxEvent.attempt_count).where(
                    InboxEvent.event_id.in_(event_ids)
                )
            ).all()
        }
        if event_ids
        else {}
    )
    operations = (
        {
            row.id: row
            for row in session.scalars(
                select(Operation).where(
                    Operation.id.in_([row.operation_id for row in rows if row.operation_id])
                )
            )
        }
        if any(row.operation_id for row in rows)
        else {}
    )
    events = (
        list(
            session.scalars(
                select(AuditEvent)
                .where(
                    AuditEvent.merchant_id == merchant_id,
                    AuditEvent.action == "dead_letter.redriven",
                    AuditEvent.details["dead_letter_id"].as_string().in_([row.id for row in rows]),
                )
                .order_by(AuditEvent.created_at.desc())
            ).all()
        )
        if rows
        else []
    )
    redrive_by_id = {
        str(event.details.get("dead_letter_id")): event
        for event in events
        if isinstance(event.details, dict) and event.details.get("dead_letter_id")
    }
    users = (
        {
            row.id: row
            for row in session.scalars(
                select(User).where(
                    User.id.in_(
                        [
                            event.actor_id
                            for event in redrive_by_id.values()
                            if event.actor_type == "user"
                        ]
                    )
                )
            )
        }
        if redrive_by_id
        else {}
    )
    items = []
    for row in rows:
        redrive_event = redrive_by_id.get(row.id)
        operation = operations.get(row.operation_id) if row.operation_id else None
        blocked = (
            "This message has already been redriven."
            if row.redriven_at
            else "The linked operation already has a terminal provider result."
            if operation is not None and operation.status in {"succeeded", "failed"}
            else None
        )
        items.append(
            {
                "id": row.id,
                "event_id": row.event_id,
                "operation_id": row.operation_id,
                "reason": row.reason,
                "attempts": attempts.get(row.event_id, 0),
                "created_at": row.created_at,
                "redriven_at": row.redriven_at,
                "redriven_by": {
                    "type": "user",
                    "id": redrive_event.actor_id,
                    "name": users[redrive_event.actor_id].username
                    if redrive_event.actor_id in users
                    else "Removed user",
                }
                if redrive_event
                else None,
                "redrive_blocked_reason": blocked,
            }
        )
    return items, next_cursor
