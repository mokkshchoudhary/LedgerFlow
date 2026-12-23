# ruff: noqa: B008
"""Authenticated dashboard routes for resumable demo runs and sanitized evidence."""

from __future__ import annotations

from contextvars import copy_context
from typing import Any

import httpx
from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import and_, or_, select
from sqlalchemy.orm import Session

from ledgerflow.api.deps import session_dep
from ledgerflow.api.pagination import decode_cursor, encode_cursor
from ledgerflow.api.schemas import (
    DemoEvidenceBundle,
    DemoRunPage,
    DemoRunView,
    ErrorResponse,
    Pagination,
)
from ledgerflow.auth.users import authenticate_session, check_csrf
from ledgerflow.domain.demo import (
    DemoError,
    claim_demo_step,
    create_demo_run,
    demo_evidence,
    perform_demo_step,
    recover_expired_demo_step,
)
from ledgerflow.persistence.models import DemoRun, DemoStep, Membership, Merchant, User


def _require_demo_enabled(request: Request) -> None:
    if not request.app.state.settings.ledgerflow_demo_enabled:
        raise HTTPException(404, detail="not_found")


router = APIRouter(
    prefix="/v1/demo/runs",
    tags=["demo lab"],
    dependencies=[Depends(_require_demo_enabled)],
)
errors: dict[int | str, dict[str, Any]] = {
    401: {"model": ErrorResponse},
    403: {"model": ErrorResponse},
    404: {"model": ErrorResponse},
    409: {"model": ErrorResponse},
    422: {"model": ErrorResponse},
}


class DemoStartBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    scenario: str = Field(pattern="^lost-response$")


def _current_user(request: Request, session: Session, *, mutation: bool):
    origin = request.headers.get("origin")
    allowed = {
        item.strip()
        for item in request.app.state.settings.ledgerflow_allowed_origins.split(",")
        if item.strip()
    }
    if origin and origin not in allowed:
        raise HTTPException(403, detail="origin_not_allowed")
    token = request.cookies.get("lf_session")
    authenticated = authenticate_session(session, token, factory=request.app.state.session_factory)
    if authenticated is None:
        raise HTTPException(401, detail="unauthorized")
    user, session_row, memberships = authenticated
    if mutation:
        if session_row.session_kind == "showcase":
            raise HTTPException(403, detail="showcase_read_only")
        if not check_csrf(session_row, request.headers.get("x-csrf-token")):
            raise HTTPException(403, detail="csrf_failed")
    return user, session_row, memberships


def _run_access(session: Session, run: DemoRun, user: User, session_kind: str) -> bool:
    if session_kind == "showcase":
        return run.status == "passed" and bool(
            session.scalar(
                select(Membership.id).where(
                    Membership.user_id == user.id,
                    Membership.merchant_id == run.merchant_id,
                    Membership.revoked_at.is_(None),
                )
            )
        )
    return user.id in {run.created_by_user_id, run.operator_user_id, run.reviewer_user_id}


def _role_for(run: DemoRun, user: User) -> str | None:
    if user.id == run.operator_user_id:
        return "operator"
    if user.id == run.reviewer_user_id:
        return "reviewer"
    return None


def _format_runs(session: Session, runs: list[DemoRun], user: User) -> list[dict[str, Any]]:
    if not runs:
        return []
    run_ids = [run.id for run in runs]
    merchant_ids = [run.merchant_id for run in runs]
    merchants = {
        row.id: row.name
        for row in session.scalars(select(Merchant).where(Merchant.id.in_(merchant_ids)))
    }
    steps_by_run: dict[str, list[DemoStep]] = {run_id: [] for run_id in run_ids}
    for step in session.scalars(
        select(DemoStep)
        .where(DemoStep.run_id.in_(run_ids))
        .order_by(DemoStep.run_id, DemoStep.number)
    ):
        steps_by_run[step.run_id].append(step)
    output = []
    for run in runs:
        step_rows = steps_by_run[run.id]
        active = next(
            (item for item in step_rows if item.status in {"ready", "running", "waiting"}), None
        )
        next_action = None
        if active is not None and run.status == "in_progress":
            label = active.title
            detail = active.why
            if active.number == 4 and active.phase == "resolve":
                label = "Resolve the statement exception"
                detail = (
                    "Use the corrected statement run as evidence to resolve the original "
                    "discrepancy."
                )
            elif active.number == 5 and active.phase == "approve":
                label = "Approve the simulated payout"
                detail = "Review and approve the operator's reserved payout in a separate session."
            caller_role = _role_for(run, user)
            can_act = caller_role == active.required_role and active.status in {"ready", "waiting"}
            blocked_reason = None
            if caller_role != active.required_role:
                blocked_reason = (
                    "The reviewer must sign in to take this action."
                    if active.required_role == "reviewer"
                    else "The operator must sign in to take this action."
                )
            elif active.status == "running":
                can_act = False
                blocked_reason = "This action is already running."
            if user.username == "ledgerflow-showcase":
                can_act = False
                blocked_reason = "The showcase session is read-only."
            next_action = {
                "step": active.number,
                "label": label,
                "detail": detail,
                "required_role": active.required_role,
                "can_act": can_act,
                "blocked_reason": blocked_reason,
            }
        output.append(
            {
                "id": run.id,
                "scenario": run.scenario,
                "merchant_id": run.merchant_id,
                "merchant_name": merchants.get(run.merchant_id, "Willow Books"),
                "created_at": run.created_at,
                "status": run.status,
                "next_action": next_action,
                "steps": [
                    {
                        "number": step.number,
                        "key": step.key,
                        "title": step.title,
                        "why": step.why,
                        "status": step.status,
                        "checks": step.checks,
                        "events": step.events,
                        "evidence": step.evidence,
                    }
                    for step in step_rows
                ],
            }
        )
    return output


@router.post(
    "",
    status_code=201,
    response_model=DemoRunView,
    operation_id="createDemoRun",
    responses=errors,
)
def create_run(
    body: DemoStartBody,
    request: Request,
    session: Session = Depends(session_dep),
):
    user, _, memberships = _current_user(request, session, mutation=True)
    source = next((row for row in memberships if row.role in {"owner", "operator"}), None)
    if source is None:
        raise HTTPException(403, detail="demo_run_forbidden")
    if source.role == "operator":
        operator_id = user.id
    else:
        operator_id = session.scalar(
            select(Membership.user_id)
            .where(
                Membership.merchant_id == source.merchant_id,
                Membership.role == "operator",
                Membership.revoked_at.is_(None),
            )
            .order_by(Membership.created_at, Membership.user_id)
            .limit(1)
        )
    reviewer_id = session.scalar(
        select(Membership.user_id)
        .where(
            Membership.merchant_id == source.merchant_id,
            Membership.role == "reviewer",
            Membership.revoked_at.is_(None),
        )
        .order_by(Membership.created_at, Membership.user_id)
        .limit(1)
    )
    if operator_id is None or reviewer_id is None or operator_id == reviewer_id:
        raise HTTPException(409, detail="demo_needs_distinct_operator_and_reviewer")
    try:
        run = create_demo_run(
            session,
            created_by_user_id=user.id,
            source_organisation_id=source.organisation_id,
            operator_user_id=operator_id,
            reviewer_user_id=reviewer_id,
        )
        session.commit()
    except RuntimeError as exc:
        session.rollback()
        raise HTTPException(409, detail=str(exc)) from None
    return _format_runs(session, [run], user)[0]


@router.get("", response_model=DemoRunPage, operation_id="listDemoRuns", responses=errors)
def list_runs(
    request: Request,
    pagination: Pagination = Depends(),
    session: Session = Depends(session_dep),
):
    user, session_row, _ = _current_user(request, session, mutation=False)
    membership_run = (
        select(Membership.id)
        .where(
            Membership.user_id == user.id,
            Membership.merchant_id == DemoRun.merchant_id,
            Membership.revoked_at.is_(None),
        )
        .exists()
    )
    stmt = select(DemoRun).where(
        or_(
            DemoRun.created_by_user_id == user.id,
            DemoRun.operator_user_id == user.id,
            DemoRun.reviewer_user_id == user.id,
            and_(
                session_row.session_kind == "showcase",
                DemoRun.status == "passed",
                membership_run,
            ),
        )
    )
    if pagination.cursor:
        created_at, row_id = decode_cursor(pagination.cursor)
        stmt = stmt.where(
            or_(
                DemoRun.created_at < created_at,
                and_(DemoRun.created_at == created_at, DemoRun.id < row_id),
            )
        )
    rows = session.scalars(
        stmt.order_by(DemoRun.created_at.desc(), DemoRun.id.desc()).limit(pagination.limit + 1)
    ).all()
    has_more = len(rows) > pagination.limit
    selected = list(rows[: pagination.limit])
    next_cursor = (
        encode_cursor(selected[-1].created_at, selected[-1].id) if has_more and selected else None
    )
    return {"items": _format_runs(session, selected, user), "next_cursor": next_cursor}


@router.get("/{run_id}", response_model=DemoRunView, operation_id="getDemoRun", responses=errors)
def get_run(run_id: str, request: Request, session: Session = Depends(session_dep)):
    user, session_row, _ = _current_user(request, session, mutation=False)
    run = session.get(DemoRun, run_id)
    if run is None or not _run_access(session, run, user, session_row.session_kind):
        raise HTTPException(404, detail="not_found")
    should_recover = recover_expired_demo_step(request.app.state.session_factory, run_id=run.id)
    if should_recover:
        with request.app.state.session_factory.begin() as write:
            current = write.get(DemoRun, run.id)
            if current is not None:
                step = write.scalar(
                    select(DemoStep).where(DemoStep.run_id == run.id, DemoStep.status == "running")
                )
                if step is not None:
                    actor_id = (
                        current.operator_user_id
                        if step.required_role == "operator"
                        else current.reviewer_user_id
                    )
                    claimed = claim_demo_step(write, run_id=run.id, actor_id=actor_id)
                    if claimed:
                        claimed_run, claimed_step, token = claimed
                        request.app.state.demo_executor.submit(
                            copy_context().run,
                            perform_demo_step,
                            request.app.state.session_factory,
                            request.app.state.settings,
                            claimed_run.id,
                            claimed_step.id,
                            token,
                        )
    run = session.get(DemoRun, run_id)
    if run is None:
        raise HTTPException(404, detail="not_found")
    return _format_runs(session, [run], user)[0]


@router.post(
    "/{run_id}/advance",
    response_model=DemoRunView,
    operation_id="advanceDemoRun",
    responses={**errors, 409: {"model": ErrorResponse}},
)
def advance_run(
    run_id: str,
    request: Request,
    session: Session = Depends(session_dep),
):
    user, session_row, _ = _current_user(request, session, mutation=True)
    run = session.get(DemoRun, run_id)
    if run is None or not _run_access(session, run, user, session_row.session_kind):
        raise HTTPException(404, detail="not_found")
    if session_row.session_kind == "showcase":
        raise HTTPException(403, detail="showcase_read_only")
    try:
        claimed = claim_demo_step(session, run_id=run.id, actor_id=user.id)
        session.commit()
    except PermissionError:
        session.rollback()
        raise HTTPException(403, detail="wrong_role") from None
    if claimed is not None:
        claimed_run, claimed_step, token = claimed
        request.app.state.demo_executor.submit(
            copy_context().run,
            perform_demo_step,
            request.app.state.session_factory,
            request.app.state.settings,
            claimed_run.id,
            claimed_step.id,
            token,
        )
    current = session.get(DemoRun, run_id)
    if current is None:
        raise HTTPException(404, detail="not_found")
    return _format_runs(session, [current], user)[0]


@router.get(
    "/{run_id}/evidence",
    response_model=DemoEvidenceBundle,
    operation_id="exportDemoEvidence",
    responses=errors,
)
def export_evidence(
    run_id: str,
    request: Request,
    session: Session = Depends(session_dep),
):
    user, session_row, _ = _current_user(request, session, mutation=False)
    run = session.get(DemoRun, run_id)
    if run is None or not _run_access(session, run, user, session_row.session_kind):
        raise HTTPException(404, detail="not_found")
    try:
        evidence = demo_evidence(
            request.app.state.session_factory, request.app.state.settings, run.id
        )
    except (DemoError, httpx.HTTPError):
        raise HTTPException(503, detail="processor_inspector_unavailable") from None
    if evidence is None:
        raise HTTPException(404, detail="not_found")
    filename = f"ledgerflow-demo-{run.id}.json"
    typed_evidence = DemoEvidenceBundle.model_validate(evidence)
    return JSONResponse(
        typed_evidence.model_dump(mode="json"),
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )
