"""Ledger read routes backed by derived posting queries."""

# ruff: noqa: B008

from datetime import datetime
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Query, Response
from sqlalchemy.orm import Session

from ledgerflow.api.deps import session_dep
from ledgerflow.api.schemas import (
    AccountList,
    AccountPostingPage,
    BalanceContract,
    JournalDetailView,
    JournalPageView,
    Pagination,
    TrialBalanceView,
)
from ledgerflow.api.schemas import ErrorResponse as ErrorBody
from ledgerflow.auth.authorization import Actor, actor_dependency
from ledgerflow.services.dashboard import (
    account_postings,
    balance_view,
    export_journals,
    journal_detail,
    ledger_accounts,
    list_journals,
    trial_balance,
)

router = APIRouter(prefix="/v1/merchants/{merchant_id}", tags=["ledger"])
errors: dict[int | str, dict[str, Any]] = {
    401: {"model": ErrorBody},
    403: {"model": ErrorBody},
    404: {"model": ErrorBody},
    409: {"model": ErrorBody},
    422: {"model": ErrorBody},
    503: {"model": ErrorBody},
}


@router.get(
    "/balances", response_model=BalanceContract, operation_id="getBalances", responses=errors
)
def balances(
    merchant_id: str,
    actor: Actor = Depends(actor_dependency("read")),
    session: Session = Depends(session_dep),
):
    del actor
    return balance_view(session, merchant_id)


@router.get("/accounts", response_model=AccountList, operation_id="listAccounts", responses=errors)
def accounts(
    merchant_id: str,
    actor: Actor = Depends(actor_dependency("read")),
    session: Session = Depends(session_dep),
):
    del actor
    return ledger_accounts(session, merchant_id)


@router.get(
    "/accounts/{account_id}/postings",
    response_model=AccountPostingPage,
    operation_id="listAccountPostings",
    responses=errors,
)
def postings(
    merchant_id: str,
    account_id: str,
    pagination: Pagination = Depends(),
    from_: datetime | None = Query(default=None, alias="from"),
    to: datetime | None = None,
    actor: Actor = Depends(actor_dependency("read")),
    session: Session = Depends(session_dep),
):
    del actor
    result = account_postings(
        session,
        merchant_id,
        account_id,
        start=from_,
        end=to,
        limit=pagination.limit,
        cursor=pagination.cursor,
    )
    if result is None:
        raise HTTPException(404, detail="not_found")
    return result


@router.get(
    "/journals", response_model=JournalPageView, operation_id="listJournals", responses=errors
)
def journals(
    merchant_id: str,
    pagination: Pagination = Depends(),
    from_: datetime | None = Query(default=None, alias="from"),
    to: datetime | None = None,
    kind: str | None = Query(default=None, pattern="^(capture|refund|payout)$"),
    actor: Actor = Depends(actor_dependency("read")),
    session: Session = Depends(session_dep),
):
    del actor
    items, next_cursor = list_journals(
        session,
        merchant_id,
        start=from_,
        end=to,
        kind=kind,
        limit=pagination.limit,
        cursor=pagination.cursor,
    )
    return {"items": items, "next_cursor": next_cursor}


@router.get(
    "/journals/export",
    operation_id="exportJournals",
    responses={**errors, 200: {"description": "CSV or JSON journal postings export"}},
)
def journal_export(
    merchant_id: str,
    format: str = Query(pattern="^(csv|json)$"),
    from_: datetime = Query(alias="from"),
    to: datetime = Query(),
    actor: Actor = Depends(actor_dependency("read")),
    session: Session = Depends(session_dep),
):
    del actor
    content, media_type, filename = export_journals(session, merchant_id, format, from_, to)
    return Response(
        content=content,
        media_type=media_type,
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )


@router.get(
    "/journals/{journal_id}",
    response_model=JournalDetailView,
    operation_id="getJournal",
    responses=errors,
)
def journal(
    merchant_id: str,
    journal_id: str,
    actor: Actor = Depends(actor_dependency("read")),
    session: Session = Depends(session_dep),
):
    del actor
    result = journal_detail(session, merchant_id, journal_id)
    if result is None:
        raise HTTPException(404, detail="not_found")
    return result


@router.get(
    "/trial-balance",
    response_model=TrialBalanceView,
    operation_id="getTrialBalance",
    responses=errors,
)
def trial(
    merchant_id: str,
    as_of: datetime | None = None,
    actor: Actor = Depends(actor_dependency("read")),
    session: Session = Depends(session_dep),
):
    del actor
    return trial_balance(session, merchant_id, as_of)
