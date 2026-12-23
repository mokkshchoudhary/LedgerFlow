# ruff: noqa: B008
from typing import Any

from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy import select
from sqlalchemy.orm import Session

from ledgerflow.api.deps import session_dep
from ledgerflow.api.schemas import ErrorResponse, OperationDetail
from ledgerflow.auth.authorization import Actor, actor_dependency
from ledgerflow.persistence.models import Operation

router = APIRouter(prefix="/v1/merchants/{merchant_id}/operations", tags=["operations"])
Errors: dict[int | str, dict[str, Any]] = {
    401: {"model": ErrorResponse},
    403: {"model": ErrorResponse},
    404: {"model": ErrorResponse},
    405: {"model": ErrorResponse},
    422: {"model": ErrorResponse},
    500: {"model": ErrorResponse},
    503: {"model": ErrorResponse},
}


@router.get(
    "/{operation_id}",
    response_model=OperationDetail,
    operation_id="getOperation",
    responses=Errors,
    openapi_extra={
        "examples": {
            "operation": {
                "value": {
                    "id": "op_demo",
                    "payment_id": "pay_demo",
                    "provider_reference": "cap_demo",
                    "kind": "capture",
                    "status": "accepted",
                    "amount_minor": 12500,
                    "currency": "GBP",
                }
            }
        }
    },
)
def operation_detail(
    merchant_id: str,
    operation_id: str,
    actor: Actor = Depends(actor_dependency("read")),
    session: Session = Depends(session_dep),
):
    del actor
    op = session.scalar(
        select(Operation).where(Operation.id == operation_id, Operation.merchant_id == merchant_id)
    )
    if op is None:
        raise HTTPException(404, "not_found")
    return {
        "id": op.id,
        "payment_id": op.payment_id,
        "provider_reference": op.provider_reference,
        "kind": op.kind,
        "status": op.status,
        "amount_minor": op.amount_minor,
        "currency": op.currency,
    }
