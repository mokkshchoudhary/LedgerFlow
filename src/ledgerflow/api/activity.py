"""Queue, invariant and dead-letter routes."""

# ruff: noqa: B008

from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Request
from sqlalchemy.orm import Session

from ledgerflow.api.deps import body_dependency, body_docs, session_dep
from ledgerflow.api.schemas import (
    ActivityView,
    DeadLetterPageV2,
    DeadLetterRedriveBody,
    ErrorResponse,
    Pagination,
    RedriveResult,
)
from ledgerflow.auth.authorization import Actor, actor_dependency
from ledgerflow.services.activity import list_dead_letters, system_activity
from ledgerflow.services.redrive import redrive_dead_letter

router = APIRouter(prefix="/v1/merchants/{merchant_id}", tags=["system activity"])
errors: dict[int | str, dict[str, Any]] = {
    401: {"model": ErrorResponse},
    403: {"model": ErrorResponse},
    404: {"model": ErrorResponse},
    409: {"model": ErrorResponse},
    422: {"model": ErrorResponse},
    503: {"model": ErrorResponse},
}


@router.get("/activity", response_model=ActivityView, operation_id="getActivity", responses=errors)
def activity(
    merchant_id: str,
    request: Request,
    actor: Actor = Depends(actor_dependency("read")),
    session: Session = Depends(session_dep),
):
    del actor
    return system_activity(session, merchant_id, request.app.state.settings)


@router.get(
    "/dead-letters",
    response_model=DeadLetterPageV2,
    operation_id="listMerchantDeadLetters",
    responses=errors,
)
def dead_letters(
    merchant_id: str,
    pagination: Pagination = Depends(),
    actor: Actor = Depends(actor_dependency("read")),
    session: Session = Depends(session_dep),
):
    del actor
    items, cursor = list_dead_letters(session, merchant_id, pagination.limit, pagination.cursor)
    return {"items": items, "next_cursor": cursor}


@router.post(
    "/dead-letters/{dead_letter_id}/redrive",
    response_model=RedriveResult,
    operation_id="redriveMerchantDeadLetter",
    openapi_extra=body_docs(DeadLetterRedriveBody),
    responses=errors,
)
def redrive(
    merchant_id: str,
    dead_letter_id: str,
    request: Request,
    actor: Actor = Depends(actor_dependency("redrive")),
    body: DeadLetterRedriveBody = Depends(body_dependency(DeadLetterRedriveBody)),
    session: Session = Depends(session_dep),
):
    try:
        result = redrive_dead_letter(
            session,
            dead_letter_id=dead_letter_id,
            merchant_id=merchant_id,
            actor_id=actor.user_id or "",
            correlation_id=request.state.correlation_id,
            reason=body.reason,
        )
    except LookupError:
        raise HTTPException(404, detail="not_found") from None
    session.commit()
    return result
