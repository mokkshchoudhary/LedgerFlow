"""Overview route for the operator dashboard."""

# ruff: noqa: B008

from datetime import datetime
from typing import Any

from fastapi import APIRouter, Depends, Query
from sqlalchemy.orm import Session

from ledgerflow.api.deps import session_dep
from ledgerflow.api.schemas import ErrorResponse, OverviewView
from ledgerflow.auth.authorization import Actor, actor_dependency
from ledgerflow.services.dashboard import overview

router = APIRouter(prefix="/v1/merchants/{merchant_id}", tags=["dashboard"])
errors: dict[int | str, dict[str, Any]] = {
    401: {"model": ErrorResponse},
    403: {"model": ErrorResponse},
    404: {"model": ErrorResponse},
    422: {"model": ErrorResponse},
    503: {"model": ErrorResponse},
}


@router.get("/overview", response_model=OverviewView, operation_id="getOverview", responses=errors)
def merchant_overview(
    merchant_id: str,
    from_: datetime | None = Query(default=None, alias="from"),
    to: datetime | None = None,
    actor: Actor = Depends(actor_dependency("read")),
    session: Session = Depends(session_dep),
):
    del actor
    return overview(session, merchant_id, from_, to)
