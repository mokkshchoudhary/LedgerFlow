import os
from datetime import datetime
from typing import Annotated, Any

# ruff: noqa: B008
from fastapi import APIRouter, Depends, Header, HTTPException, Query, Request, Response
from sqlalchemy.orm import Session

from ledgerflow.api.deps import body_dependency, session_dep
from ledgerflow.api.schemas import (
    ErrorResponse,
    Pagination,
    PaymentAccepted,
    PaymentDetailView,
    PaymentPageView,
    PaymentRequest,
)
from ledgerflow.auth.authorization import Actor, actor_dependency
from ledgerflow.domain.payments import submit_payment
from ledgerflow.services.dashboard import list_payments as query_payments
from ledgerflow.services.dashboard import payment_detail as query_payment_detail

router = APIRouter(prefix="/v1/merchants/{merchant_id}/payments", tags=["payments"])
Errors: dict[int | str, dict[str, Any]] = {
    400: {"model": ErrorResponse},
    401: {"model": ErrorResponse},
    403: {"model": ErrorResponse},
    404: {"model": ErrorResponse},
    405: {"model": ErrorResponse},
    409: {"model": ErrorResponse},
    413: {"model": ErrorResponse},
    422: {"model": ErrorResponse},
    500: {"model": ErrorResponse},
    503: {"model": ErrorResponse},
}


@router.post(
    "",
    status_code=202,
    response_model=PaymentAccepted,
    operation_id="createPayment",
    responses={
        **Errors,
        202: {
            "description": "Payment command accepted",
            "content": {
                "application/json": {
                    "example": {
                        "payment_id": "pay_demo",
                        "operation_id": "op_demo",
                        "status": "accepted",
                        "status_url": "/v1/merchants/mer_demo/payments/pay_demo",
                    }
                }
            },
        },
    },
    openapi_extra={
        "requestBody": {
            "required": True,
            "content": {
                "application/json": {
                    "schema": {
                        "type": "object",
                        "additionalProperties": False,
                        "required": [
                            "order_reference",
                            "amount_minor",
                            "currency",
                            "payment_method",
                        ],
                        "properties": {
                            "order_reference": {"type": "string", "minLength": 1, "maxLength": 100},
                            "amount_minor": {
                                "type": "integer",
                                "minimum": 1,
                                "maximum": 10000000000,
                            },
                            "currency": {"type": "string", "enum": ["GBP"]},
                            "payment_method": {
                                "type": "string",
                                "enum": ["sim_success", "sim_decline"],
                            },
                        },
                    }
                }
            },
        }
    },
)
def create_payment(
    merchant_id: str,
    request: Request,
    response: Response,
    idempotency_key: Annotated[str, Header(alias="Idempotency-Key", min_length=1, max_length=255)],
    actor: Annotated[Actor, Depends(actor_dependency("create_payment"))],
    body: Annotated[PaymentRequest, Depends(body_dependency(PaymentRequest))],
    session: Annotated[Session, Depends(session_dep)],
):
    status, payload = submit_payment(
        session,
        merchant_id=merchant_id,
        idempotency_key=idempotency_key,
        order_reference=body.order_reference,
        amount_minor=body.amount_minor,
        currency=body.currency,
        payment_method=body.payment_method,
        correlation_id=request.state.correlation_id,
        actor_type=actor.actor_type,
        actor_id=(
            actor.key_id or "unknown"
            if actor.actor_type == "api_key"
            else actor.user_id or "unknown"
        ),
    )
    session.commit()
    # Deterministic process loss is available only in isolated test runs. The command
    # transaction is already durable, so the caller observes a dropped connection.
    if (
        os.getenv("LEDGERFLOW_TEST_MODE") == "true"
        and os.getenv("LEDGERFLOW_CRASH_POINT") == "after_payment_commit_before_response"
    ):
        os._exit(91)
    response.status_code = status
    return payload


@router.get(
    "",
    response_model=PaymentPageView,
    operation_id="listPayments",
    responses=Errors,
    openapi_extra={"examples": {"page": {"value": {"items": [], "next_cursor": None}}}},
)
def list_payments(
    merchant_id: str,
    pagination: Pagination = Depends(),
    q: str | None = Query(default=None, max_length=100),
    status: str | None = Query(default=None, max_length=24),
    from_: datetime | None = Query(default=None, alias="from"),
    to: datetime | None = None,
    actor: Actor = Depends(actor_dependency("read")),
    session: Session = Depends(session_dep),
):
    del actor
    items, next_cursor = query_payments(
        session,
        merchant_id,
        query=q,
        status=status,
        start=from_,
        end=to,
        limit=pagination.limit,
        cursor=pagination.cursor,
    )
    return {"items": items, "next_cursor": next_cursor}


@router.get(
    "/{payment_id}",
    response_model=PaymentDetailView,
    operation_id="getPayment",
    responses=Errors,
    openapi_extra={
        "examples": {
            "payment": {
                "value": {
                    "id": "pay_demo",
                    "order_reference": "WB-1042",
                    "amount_minor": 12500,
                    "currency": "GBP",
                    "fee_minor": 250,
                    "fee_rule": "2_percent_half_up_v1",
                    "status": "accepted",
                    "created_at": "2026-01-15T09:00:00Z",
                }
            }
        }
    },
)
def payment_detail(
    merchant_id: str,
    payment_id: str,
    actor: Actor = Depends(actor_dependency("read")),
    session: Session = Depends(session_dep),
):
    del actor
    result = query_payment_detail(session, merchant_id, payment_id)
    if result is None:
        raise HTTPException(404, "not_found")
    return result
