# ruff: noqa: B008
"""Merchant-scoped refunds, payouts and dead-letter operations."""

from typing import Any

from fastapi import APIRouter, Depends, Header, HTTPException, Query, Request, Response
from sqlalchemy import select
from sqlalchemy.orm import Session

from ledgerflow.api.deps import body_dependency, session_dep
from ledgerflow.api.pagination import page_query
from ledgerflow.api.schemas import (
    ErrorResponse,
    FinancialAmount,
    Pagination,
    PayoutDecision,
    PayoutPageView,
    PayoutView,
    RefundPageView,
    RefundView,
)
from ledgerflow.auth.authorization import Actor, actor_dependency
from ledgerflow.domain.financial import decide_payout, request_payout, request_refund
from ledgerflow.persistence.models import (
    ApiKey,
    AuditEvent,
    Journal,
    Operation,
    Payment,
    Payout,
    Refund,
    Reservation,
    User,
)
from ledgerflow.services.dashboard import payout_rows

router = APIRouter(prefix="/v1/merchants/{merchant_id}", tags=["refunds and payouts"])
errors: dict[int | str, dict[str, Any]] = {
    400: {"model": ErrorResponse},
    401: {"model": ErrorResponse},
    403: {"model": ErrorResponse},
    404: {"model": ErrorResponse},
    409: {"model": ErrorResponse},
    422: {"model": ErrorResponse},
    429: {"model": ErrorResponse},
    503: {"model": ErrorResponse},
}


def _actor_view(session: Session, user_id: str | None, key_id: str | None) -> dict[str, str]:
    if key_id:
        key = session.get(ApiKey, key_id)
        return {"type": "api_key", "id": key_id, "name": key.label if key else "Revoked key"}
    if user_id:
        user = session.get(User, user_id)
        return {"type": "user", "id": user_id, "name": user.username if user else "Removed user"}
    return {"type": "system", "id": "system", "name": "LedgerFlow"}


def _actors(
    session: Session, users: set[str | None], keys: set[str | None]
) -> dict[tuple[str, str], dict[str, str]]:
    user_ids = {value for value in users if value}
    key_ids = {value for value in keys if value}
    people = (
        {row.id: row for row in session.scalars(select(User).where(User.id.in_(user_ids)))}
        if user_ids
        else {}
    )
    credentials = (
        {row.id: row for row in session.scalars(select(ApiKey).where(ApiKey.id.in_(key_ids)))}
        if key_ids
        else {}
    )
    result = {
        ("user", user_id): {
            "type": "user",
            "id": user_id,
            "name": user.username if user else "Removed user",
        }
        for user_id, user in people.items()
    }
    result.update(
        {
            ("api_key", key_id): {
                "type": "api_key",
                "id": key_id,
                "name": key.label if key else "Revoked key",
            }
            for key_id, key in credentials.items()
        }
    )
    return result


def _refund_views(session: Session, rows: list[Refund]) -> list[dict[str, Any]]:
    if not rows:
        return []
    ids = [row.id for row in rows]
    payments = {
        row.id: row
        for row in session.scalars(
            select(Payment).where(Payment.id.in_([refund.payment_id for refund in rows]))
        )
    }
    operations = session.scalars(select(Operation).where(Operation.refund_id.in_(ids))).all()
    operation_by_refund = {row.refund_id: row for row in operations}
    reservations = session.scalars(
        select(Reservation)
        .where(Reservation.refund_id.in_(ids))
        .order_by(Reservation.created_at.desc())
    ).all()
    reservation_by_refund = {row.refund_id: row for row in reservations}
    operation_ids = [row.id for row in operations]
    journals = (
        session.scalars(select(Journal).where(Journal.operation_id.in_(operation_ids))).all()
        if operation_ids
        else []
    )
    journal_by_operation = {row.operation_id: row.id for row in journals}
    audits = session.scalars(
        select(AuditEvent)
        .where(AuditEvent.object_type == "refund", AuditEvent.object_id.in_(ids))
        .order_by(AuditEvent.created_at)
    ).all()
    audits_by_refund: dict[str, list[AuditEvent]] = {}
    for audit in audits:
        audits_by_refund.setdefault(audit.object_id, []).append(audit)
    actors = _actors(
        session,
        {row.requested_by_user_id for row in rows},
        {row.requested_by_key_id for row in rows},
    )
    result = []
    for row in rows:
        operation = operation_by_refund.get(row.id)
        reservation = reservation_by_refund.get(row.id)
        payment = payments.get(row.payment_id)
        result.append(
            {
                "refund_id": row.id,
                "payment_id": row.payment_id,
                "order_reference": payment.order_reference if payment else "",
                "amount_minor": row.amount_minor,
                "currency": row.currency,
                "status": row.status,
                "created_at": row.created_at,
                "operation_id": operation.id if operation else None,
                "provider_reference": operation.provider_reference if operation else None,
                "requested_by": actors.get(("api_key", row.requested_by_key_id or ""))
                or actors.get(("user", row.requested_by_user_id or ""))
                or {"type": "system", "id": "system", "name": "LedgerFlow"},
                "reservation": {
                    "status": reservation.status,
                    "amount_minor": reservation.amount_minor,
                    "changed_at": reservation.changed_at,
                }
                if reservation
                else None,
                "journal_id": journal_by_operation.get(operation.id) if operation else None,
                "failure_code": row.failure_code,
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
                        "link": {"kind": "refund", "id": row.id},
                    }
                    for audit in audits_by_refund.get(row.id, [])
                ],
            }
        )
    return result


def _payout_views(session: Session, rows: list[Payout], actor: Actor) -> list[dict[str, Any]]:
    if not rows:
        return []
    ids = [row.id for row in rows]
    operations = session.scalars(select(Operation).where(Operation.payout_id.in_(ids))).all()
    operation_by_payout = {row.payout_id: row for row in operations}
    journals = (
        session.scalars(
            select(Journal).where(Journal.operation_id.in_([row.id for row in operations]))
        ).all()
        if operations
        else []
    )
    journal_by_operation = {row.operation_id: row.id for row in journals}
    reservations = session.scalars(
        select(Reservation)
        .where(Reservation.payout_id.in_(ids))
        .order_by(Reservation.created_at.desc())
    ).all()
    reservation_by_payout = {row.payout_id: row for row in reservations}
    audits = session.scalars(
        select(AuditEvent)
        .where(AuditEvent.object_type == "payout", AuditEvent.object_id.in_(ids))
        .order_by(AuditEvent.created_at)
    ).all()
    audits_by_payout: dict[str, list[AuditEvent]] = {}
    for audit in audits:
        audits_by_payout.setdefault(audit.object_id, []).append(audit)
    actors = _actors(
        session,
        {row.requested_by_user_id for row in rows} | {row.decided_by_user_id for row in rows},
        {row.requested_by_key_id for row in rows},
    )
    result = []
    for row in rows:
        operation = operation_by_payout.get(row.id)
        reservation = reservation_by_payout.get(row.id)
        allowed = "approve_payout" in actor.permissions or "reject_payout" in actor.permissions
        can_decide = (
            allowed
            and row.status == "awaiting_approval"
            and actor.user_id != row.requested_by_user_id
        )
        blocked = None
        if not allowed:
            blocked = "Your role does not allow payout decisions."
        elif actor.user_id == row.requested_by_user_id:
            blocked = "You cannot decide a payout you requested."
        elif row.status != "awaiting_approval":
            blocked = "This payout is no longer awaiting a decision."
        result.append(
            {
                "payout_id": row.id,
                "amount_minor": row.amount_minor,
                "currency": row.currency,
                "status": row.status,
                "created_at": row.created_at,
                "expires_at": row.expires_at,
                "operation_id": operation.id if operation else None,
                "provider_reference": operation.provider_reference if operation else None,
                "requested_by": actors.get(("api_key", row.requested_by_key_id or ""))
                or actors.get(("user", row.requested_by_user_id or ""))
                or {"type": "system", "id": "system", "name": "LedgerFlow"},
                "decided_by": actors.get(("user", row.decided_by_user_id or "")),
                "decided_at": row.decided_at,
                "decision_reason": row.reason,
                "reservation": {
                    "status": reservation.status,
                    "amount_minor": reservation.amount_minor,
                    "changed_at": reservation.changed_at,
                }
                if reservation
                else None,
                "journal_id": journal_by_operation.get(operation.id) if operation else None,
                "failure_code": row.failure_code,
                "can_decide": can_decide,
                "decide_blocked_reason": blocked,
                "timeline": [
                    {
                        "id": audit.id,
                        "at": audit.created_at,
                        "type": "decision"
                        if "approved" in audit.action or "rejected" in audit.action
                        else "state",
                        "title": audit.action.replace(".", " ").replace("_", " ").capitalize()
                        + ".",
                        "detail": audit.reason,
                        "outcome": "failed"
                        if "rejected" in audit.action or "failed" in audit.action
                        else "ok",
                        "link": {"kind": "payout", "id": row.id},
                    }
                    for audit in audits_by_payout.get(row.id, [])
                ],
            }
        )
    return result


@router.post(
    "/payments/{payment_id}/refunds",
    status_code=202,
    response_model=RefundView,
    operation_id="requestRefund",
    responses=errors,
    openapi_extra={
        "requestBody": {
            "required": True,
            "content": {
                "application/json": {
                    "schema": {
                        "type": "object",
                        "required": ["amount_minor"],
                        "properties": {
                            "amount_minor": {
                                "type": "integer",
                                "minimum": 1,
                                "maximum": 10000000000,
                            }
                        },
                    }
                }
            },
        }
    },
)
def refund(
    merchant_id: str,
    payment_id: str,
    request: Request,
    response: Response,
    key: str = Header(alias="Idempotency-Key", min_length=1, max_length=255),
    actor: Actor = Depends(actor_dependency("request_refund")),
    body: FinancialAmount = Depends(body_dependency(FinancialAmount)),
    session: Session = Depends(session_dep),
):
    try:
        result = request_refund(
            session,
            merchant_id=merchant_id,
            payment_id=payment_id,
            amount_minor=body.amount_minor,
            idempotency_key=key,
            correlation_id=request.state.correlation_id,
            actor_id=actor.user_id,
            actor_key_id=actor.key_id,
        )
    except LookupError:
        raise HTTPException(404, "not_found") from None
    session.commit()
    response.status_code = int(result.pop("_status_code", 202))
    refund_row = session.get(Refund, result["refund_id"])
    if refund_row is None:
        raise HTTPException(404, "not_found")
    return _refund_views(session, [refund_row])[0]


@router.get("/refunds", response_model=RefundPageView, operation_id="listRefunds", responses=errors)
def list_refunds(
    merchant_id: str,
    pagination: Pagination = Depends(),
    actor: Actor = Depends(actor_dependency("read")),
    session: Session = Depends(session_dep),
):
    del actor
    rows, cursor = page_query(session, Refund, merchant_id, pagination.limit, pagination.cursor)
    return {"items": _refund_views(session, rows), "next_cursor": cursor}


@router.get(
    "/refunds/{refund_id}", response_model=RefundView, operation_id="getRefund", responses=errors
)
def get_refund(
    merchant_id: str,
    refund_id: str,
    actor: Actor = Depends(actor_dependency("read")),
    session: Session = Depends(session_dep),
):
    del actor
    row = session.scalar(
        select(Refund).where(Refund.id == refund_id, Refund.merchant_id == merchant_id)
    )
    if row is None:
        raise HTTPException(404, "not_found")
    return _refund_views(session, [row])[0]


@router.post(
    "/payouts",
    status_code=202,
    response_model=PayoutView,
    operation_id="requestPayout",
    responses=errors,
    openapi_extra={
        "requestBody": {
            "required": True,
            "content": {
                "application/json": {
                    "schema": {
                        "type": "object",
                        "required": ["amount_minor"],
                        "properties": {
                            "amount_minor": {
                                "type": "integer",
                                "minimum": 1,
                                "maximum": 10000000000,
                            }
                        },
                    }
                }
            },
        }
    },
)
def payout(
    merchant_id: str,
    request: Request,
    response: Response,
    key: str = Header(alias="Idempotency-Key", min_length=1, max_length=255),
    actor: Actor = Depends(actor_dependency("request_payout")),
    body: FinancialAmount = Depends(body_dependency(FinancialAmount)),
    session: Session = Depends(session_dep),
):
    try:
        result = request_payout(
            session,
            merchant_id=merchant_id,
            amount_minor=body.amount_minor,
            idempotency_key=key,
            correlation_id=request.state.correlation_id,
            actor_id=actor.user_id,
            key_id=actor.key_id,
        )
    except LookupError:
        raise HTTPException(404, "not_found") from None
    except PermissionError as exc:
        raise HTTPException(403, detail=str(exc)) from None
    session.commit()
    response.status_code = int(result.pop("_status_code", 202))
    payout_row = session.get(Payout, result["payout_id"])
    if payout_row is None:
        raise HTTPException(404, "not_found")
    return _payout_views(session, [payout_row], actor)[0]


@router.get("/payouts", response_model=PayoutPageView, operation_id="listPayouts", responses=errors)
def list_payouts(
    merchant_id: str,
    pagination: Pagination = Depends(),
    status: str | None = Query(
        default=None,
        pattern="^(awaiting_approval|accepted|processing|unknown|succeeded|failed|rejected|expired)$",
    ),
    actor: Actor = Depends(actor_dependency("read")),
    session: Session = Depends(session_dep),
):
    rows, cursor = payout_rows(
        session,
        merchant_id,
        status=status,
        limit=pagination.limit,
        cursor=pagination.cursor,
    )
    return {"items": _payout_views(session, rows, actor), "next_cursor": cursor}


@router.get(
    "/payouts/{payout_id}", response_model=PayoutView, operation_id="getPayout", responses=errors
)
def get_payout(
    merchant_id: str,
    payout_id: str,
    actor: Actor = Depends(actor_dependency("read")),
    session: Session = Depends(session_dep),
):
    row = session.scalar(
        select(Payout).where(Payout.id == payout_id, Payout.merchant_id == merchant_id)
    )
    if row is None:
        raise HTTPException(404, "not_found")
    return _payout_views(session, [row], actor)[0]


@router.post(
    "/payouts/{payout_id}/approve",
    response_model=PayoutView,
    operation_id="approvePayout",
    responses=errors,
)
def approve(
    merchant_id: str,
    payout_id: str,
    request: Request,
    response: Response,
    key: str = Header(alias="Idempotency-Key", min_length=1, max_length=255),
    actor: Actor = Depends(actor_dependency("approve_payout")),
    session: Session = Depends(session_dep),
):
    try:
        result = decide_payout(
            session,
            merchant_id=merchant_id,
            payout_id=payout_id,
            reviewer_id=actor.user_id or "",
            approve=True,
            reason=None,
            correlation_id=request.state.correlation_id,
            idempotency_key=key,
        )
    except LookupError:
        raise HTTPException(404, "not_found") from None
    session.commit()
    result.pop("_status_code", None)
    payout_row = session.get(Payout, result["payout_id"])
    if payout_row is None:
        raise HTTPException(404, "not_found")
    return _payout_views(session, [payout_row], actor)[0]


@router.post(
    "/payouts/{payout_id}/reject",
    response_model=PayoutView,
    operation_id="rejectPayout",
    responses=errors,
    openapi_extra={
        "requestBody": {
            "required": True,
            "content": {
                "application/json": {
                    "schema": {
                        "type": "object",
                        "required": ["reason"],
                        "properties": {
                            "reason": {"type": "string", "minLength": 3, "maxLength": 500}
                        },
                    }
                }
            },
        }
    },
)
def reject(
    merchant_id: str,
    payout_id: str,
    request: Request,
    response: Response,
    key: str = Header(alias="Idempotency-Key", min_length=1, max_length=255),
    actor: Actor = Depends(actor_dependency("reject_payout")),
    body: PayoutDecision = Depends(body_dependency(PayoutDecision)),
    session: Session = Depends(session_dep),
):
    if not body.reason:
        raise HTTPException(422, detail="reason_required")
    try:
        result = decide_payout(
            session,
            merchant_id=merchant_id,
            payout_id=payout_id,
            reviewer_id=actor.user_id or "",
            approve=False,
            reason=body.reason,
            correlation_id=request.state.correlation_id,
            idempotency_key=key,
        )
    except LookupError:
        raise HTTPException(404, "not_found") from None
    session.commit()
    result.pop("_status_code", None)
    payout_row = session.get(Payout, result["payout_id"])
    if payout_row is None:
        raise HTTPException(404, "not_found")
    return _payout_views(session, [payout_row], actor)[0]
