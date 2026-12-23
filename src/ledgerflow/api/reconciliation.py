# ruff: noqa: B008
"""Merchant-scoped statement and reconciliation API."""

from __future__ import annotations

import csv
import hashlib
import io
import json
from collections import defaultdict
from collections.abc import Sequence
from datetime import UTC, datetime
from typing import Any

import httpx
from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response
from sqlalchemy import and_, or_, select
from sqlalchemy.orm import Session

from ledgerflow.api.deps import session_dep
from ledgerflow.api.errors import error_payload
from ledgerflow.api.pagination import decode_cursor, encode_cursor, page_query
from ledgerflow.api.schemas import (
    ErrorResponse,
    ExceptionAssignment,
    ExceptionNote,
    ExceptionResolution,
    Pagination,
    ReconciliationExceptionPage,
    ReconciliationExceptionView,
    ReconciliationExport,
    ReconciliationMatchPage,
    ReconciliationRunAccepted,
    ReconciliationRunPage,
    ReconciliationRunRequest,
    ReconciliationRunView,
    StatementCompare,
    StatementDryRun,
    StatementImportRequest,
    StatementImportResult,
    StatementLinePage,
    StatementPage,
    StatementView,
)
from ledgerflow.auth.authorization import Actor, actor_dependency
from ledgerflow.domain.payments import DomainConflict
from ledgerflow.domain.reconciliation import (
    MAX_STATEMENT_LINES,
    ParsedLine,
    create_reconciliation_run,
    exception_assign,
    exception_note,
    exception_resolve,
    proving_runs,
    statement_csv_bytes,
    validate_statement_csv,
)
from ledgerflow.ids import new_id
from ledgerflow.persistence.models import (
    ReconciliationException,
    ReconciliationExceptionHistory,
    ReconciliationMatch,
    ReconciliationRun,
    StatementImportJob,
    StatementLine,
    StatementVersion,
    User,
)

router = APIRouter(prefix="/v1/merchants/{merchant_id}", tags=["reconciliation"])
errors: dict[int | str, dict[str, Any]] = {
    400: {"model": ErrorResponse},
    401: {"model": ErrorResponse},
    403: {"model": ErrorResponse},
    404: {"model": ErrorResponse},
    409: {"model": ErrorResponse},
    422: {"model": ErrorResponse},
    503: {"model": ErrorResponse},
}


def _rejection(exc: ValueError) -> Exception:
    code = str(exc)
    return HTTPException(422, code) if code.startswith("invalid_") else DomainConflict(code)


def _actor_view(session: Session, actor_type: str, actor_id: str) -> dict[str, str]:
    if actor_type == "user":
        user = session.get(User, actor_id)
        return {"type": "user", "id": actor_id, "name": user.username if user else "User"}
    return {
        "type": actor_type if actor_type in {"api_key", "system"} else "system",
        "id": actor_id,
        "name": "API key" if actor_type == "api_key" else actor_id,
    }


def _statement_view(session: Session, row: StatementVersion) -> dict[str, Any]:
    return {
        "id": row.id,
        "statement_identifier": row.statement_identifier,
        "revision": row.revision,
        "status": row.status,
        "source": row.source,
        "currency": row.currency,
        "opening_balance_minor": row.opening_balance_minor,
        "closing_balance_minor": row.closing_balance_minor,
        "period_start": row.period_start,
        "period_end": row.period_end,
        "checksum": row.checksum,
        "line_count": row.line_count,
        "imported_by": _actor_view(session, row.imported_by_type, row.imported_by_id),
        "created_at": row.created_at,
        "superseded_by": row.superseded_by,
        "latest_run_id": row.latest_run_id,
        "errors": row.errors,
    }


def _run_view(session: Session, row: ReconciliationRun) -> dict[str, Any]:
    statement = session.get(StatementVersion, row.statement_version_id)
    if statement is None:
        raise RuntimeError("reconciliation_statement_missing")
    return {
        "id": row.id,
        "statement_id": statement.id,
        "statement_identifier": statement.statement_identifier,
        "statement_revision": statement.revision,
        "status": row.status,
        "created_at": row.created_at,
        "completed_at": row.completed_at,
        "cutoff_at": row.cutoff_at,
        "grace_seconds": row.grace_seconds,
        "counts": row.counts,
        "provider_closing_minor": row.provider_closing_minor,
        "application_closing_minor": row.application_closing_minor,
        "difference_minor": row.difference_minor,
        "unmatched_provider_minor": row.unmatched_provider_minor,
        "unmatched_application_minor": row.unmatched_application_minor,
        "open_material_exceptions": row.open_material_exceptions,
        "superseded": statement.superseded_by is not None,
    }


def _line_diagnostics(request: Request, diagnostics: list[dict[str, Any]]) -> Response:
    details = [
        {
            "field": f"row.{item['row']}" if item.get("row") is not None else "statement",
            "code": str(item["code"]),
        }
        for item in diagnostics
    ]
    return Response(
        content=json.dumps(
            error_payload(
                request,
                "statement_invalid",
                "Statement was rejected; inspect the row diagnostics.",
                details,
            )
        ),
        status_code=422,
        media_type="application/json",
    )


def _simulator_statement(
    request: Request, merchant_id: str, body: StatementImportRequest
) -> dict[str, Any]:
    settings = request.app.state.settings
    try:
        token = settings.secret("processor_api_token")
        headers = {
            "Authorization": f"Bearer {token}",
            "X-Correlation-Id": request.state.correlation_id,
        }
        with httpx.Client(timeout=5) as client:
            issued = client.post(
                f"{settings.processor_base_url.rstrip('/')}/statements",
                headers=headers,
                json={
                    "merchant_id": merchant_id,
                    "start": body.period_start.astimezone(UTC).isoformat().replace("+00:00", "Z"),
                    "end": body.period_end.astimezone(UTC).isoformat().replace("+00:00", "Z"),
                    "currency": "GBP",
                },
            )
            if issued.status_code != 200:
                raise HTTPException(
                    503 if issued.status_code >= 500 else 422, "statement_provider_failed"
                )
            payload = issued.json()
            selected_revision = body.revision or payload.get("revision")
            if type(selected_revision) is not int or selected_revision < 1:
                raise HTTPException(503, "invalid_provider_statement")
            if selected_revision != payload.get("revision"):
                response = client.get(
                    f"{settings.processor_base_url.rstrip('/')}/statements/{payload['statement_id']}/revisions/{selected_revision}",
                    params={"format": "json"},
                    headers=headers,
                )
                if response.status_code != 200:
                    raise HTTPException(422, "statement_revision_not_found")
                payload = response.json()
            return payload
    except HTTPException:
        raise
    except (httpx.HTTPError, ValueError, KeyError, TypeError):
        raise HTTPException(503, "statement_provider_unavailable") from None


def _simulator_csv(payload: dict[str, Any]) -> tuple[str, list[ParsedLine]]:
    raw_lines = payload.get("lines")
    if not isinstance(raw_lines, list) or len(raw_lines) > MAX_STATEMENT_LINES:
        raise HTTPException(503, "invalid_provider_statement")
    if not all(
        isinstance(line, dict)
        and type(line.get("amount_minor")) is int
        and isinstance(line.get("line_id"), str)
        and isinstance(line.get("operation_reference"), str)
        and isinstance(line.get("kind"), str)
        and isinstance(line.get("currency"), str)
        and isinstance(line.get("effective_at"), str)
        for line in raw_lines
    ):
        raise HTTPException(503, "invalid_provider_statement")
    raw_bytes = statement_csv_bytes(raw_lines)
    return raw_bytes.decode("utf-8"), [
        ParsedLine(
            row_number=index + 2,
            line_id=line["line_id"],
            operation_reference=line["operation_reference"],
            kind=line["kind"],
            amount_minor=line["amount_minor"],
            currency=line["currency"],
            effective_at=datetime.fromisoformat(
                line["effective_at"].replace("Z", "+00:00")
            ).astimezone(UTC),
        )
        for index, line in enumerate(raw_lines)
    ]


@router.post(
    "/statements/import",
    status_code=202,
    response_model=None,
    operation_id="importStatement",
    responses={**errors, 200: {"model": StatementDryRun}, 202: {"model": StatementImportResult}},
)
def import_statement(
    merchant_id: str,
    body: StatementImportRequest,
    request: Request,
    response: Response,
    dry_run: bool = Query(default=False),
    actor: Actor = Depends(actor_dependency("statements.import")),
    session: Session = Depends(session_dep),
):
    source = body.source
    if source == "csv":
        assert body.csv is not None
        assert body.currency is not None
        assert body.opening_balance_minor is not None
        assert body.closing_balance_minor is not None
        assert body.statement_identifier is not None
        assert body.revision is not None
        csv_text = body.csv
        currency = body.currency
        opening = body.opening_balance_minor
        closing = body.closing_balance_minor
        identifier = body.statement_identifier
        revision = body.revision
        start, end = body.period_start.astimezone(UTC), body.period_end.astimezone(UTC)
        if len(csv_text.encode("utf-8")) > 1_048_576:
            raise HTTPException(422, "statement_file_too_large")
        if dry_run:
            validation = validate_statement_csv(
                csv_text,
                currency=currency,
                opening_balance_minor=opening,
                closing_balance_minor=closing,
                period_start=start,
                period_end=end,
            )
    elif dry_run:
        payload = _simulator_statement(request, merchant_id, body)
        try:
            if payload["merchant_id"] != merchant_id or payload["currency"] != "GBP":
                raise HTTPException(503, "invalid_provider_statement")
            start = datetime.fromisoformat(payload["start"].replace("Z", "+00:00")).astimezone(UTC)
            end = datetime.fromisoformat(payload["end"].replace("Z", "+00:00")).astimezone(UTC)
            opening = payload["opening_balance_minor"]
            closing = payload["closing_balance_minor"]
            identifier = payload["statement_id"]
            revision = payload["revision"]
            currency = payload["currency"]
            csv_text, _ = _simulator_csv(payload)
            checksum = hashlib.sha256(csv_text.encode("utf-8")).hexdigest()
            if payload.get("checksum") != checksum:
                raise HTTPException(503, "invalid_provider_statement")
        except HTTPException:
            raise
        except (KeyError, TypeError, ValueError):
            raise HTTPException(503, "invalid_provider_statement") from None
        validation = validate_statement_csv(
            csv_text,
            currency=currency,
            opening_balance_minor=opening,
            closing_balance_minor=closing,
            period_start=start,
            period_end=end,
        )
    else:
        import_id = new_id("imp")
        job = StatementImportJob(
            id=import_id,
            organisation_id=actor.organisation_id,
            merchant_id=merchant_id,
            source="simulator",
            period_start=body.period_start.astimezone(UTC),
            period_end=body.period_end.astimezone(UTC),
            requested_revision=body.revision,
            actor_type=actor.actor_type,
            actor_id=actor.user_id or actor.key_id or "system",
            imported_by_user_id=actor.user_id,
            correlation_id=request.state.correlation_id,
            status="queued",
            errors=[],
            created_at=datetime.now(UTC),
        )
        session.add(job)
        session.commit()
        return {
            "import_id": job.id,
            "status": job.status,
            "existing": False,
            "statement_id": None,
            "errors": [],
            "created_at": job.created_at,
            "completed_at": None,
        }

    if dry_run:
        response.status_code = 200
        return {
            "valid": validation.valid,
            "errors": validation.errors,
            "summary": {
                "line_count": validation.line_count,
                "opening_balance_minor": opening,
                "closing_balance_minor": closing,
                "lines_total_minor": validation.lines_total_minor,
            }
            if validation.valid
            else None,
        }

    import_id = new_id("imp")
    job = StatementImportJob(
        id=import_id,
        organisation_id=actor.organisation_id,
        merchant_id=merchant_id,
        source="csv",
        period_start=start,
        period_end=end,
        requested_revision=revision,
        statement_identifier=identifier,
        currency=currency,
        opening_balance_minor=opening,
        closing_balance_minor=closing,
        csv_text=csv_text,
        actor_type=actor.actor_type,
        actor_id=actor.user_id or actor.key_id or "system",
        imported_by_user_id=actor.user_id,
        correlation_id=request.state.correlation_id,
        status="queued",
        errors=[],
        created_at=datetime.now(UTC),
    )
    session.add(job)
    session.commit()
    return {
        "import_id": job.id,
        "status": job.status,
        "existing": False,
        "statement_id": None,
        "errors": [],
        "created_at": job.created_at,
        "completed_at": None,
    }


@router.get(
    "/statement-imports/{import_id}",
    response_model=StatementImportResult,
    operation_id="getStatementImport",
    responses=errors,
)
def get_statement_import(
    merchant_id: str,
    import_id: str,
    actor: Actor = Depends(actor_dependency("read")),
    session: Session = Depends(session_dep),
):
    del actor
    job = session.scalar(
        select(StatementImportJob).where(
            StatementImportJob.id == import_id,
            StatementImportJob.merchant_id == merchant_id,
        )
    )
    if job is None:
        raise HTTPException(404, "not_found")
    return {
        "import_id": job.id,
        "status": job.status,
        "existing": job.existing,
        "statement_id": job.statement_id,
        "errors": job.errors,
        "created_at": job.created_at,
        "completed_at": job.completed_at,
    }


@router.get(
    "/statements/compare",
    response_model=StatementCompare,
    operation_id="compareStatements",
    responses=errors,
)
def compare_statements(
    merchant_id: str,
    left: str,
    right: str,
    actor: Actor = Depends(actor_dependency("read")),
    session: Session = Depends(session_dep),
):
    del actor
    versions = session.scalars(
        select(StatementVersion).where(
            StatementVersion.merchant_id == merchant_id,
            StatementVersion.id.in_((left, right)),
        )
    ).all()
    by_id = {row.id: row for row in versions}
    if left not in by_id or right not in by_id:
        raise HTTPException(404, "not_found")
    left_row, right_row = by_id[left], by_id[right]
    line_rows = session.scalars(
        select(StatementLine)
        .where(StatementLine.statement_version_id.in_((left, right)))
        .order_by(StatementLine.row_number)
    ).all()
    amounts: dict[str, dict[tuple[str, str], int]] = {
        left: defaultdict(int),
        right: defaultdict(int),
    }
    for row in line_rows:
        amounts[row.statement_version_id][(row.operation_reference, row.kind)] += row.amount_minor
    keys = sorted(set(amounts[left]) | set(amounts[right]))
    result = []
    for reference, kind in keys:
        l_amount = amounts[left].get((reference, kind))
        r_amount = amounts[right].get((reference, kind))
        change = (
            "same"
            if l_amount == r_amount
            else "changed"
            if l_amount is not None and r_amount is not None
            else "added"
            if r_amount is not None
            else "removed"
        )
        result.append(
            {
                "operation_reference": reference,
                "kind": kind,
                "left_amount_minor": l_amount,
                "right_amount_minor": r_amount,
                "change": change,
            }
        )
    return {
        "left": _statement_view(session, left_row),
        "right": _statement_view(session, right_row),
        "rows": result,
    }


@router.get(
    "/statements", response_model=StatementPage, operation_id="listStatements", responses=errors
)
def list_statements(
    merchant_id: str,
    pagination: Pagination = Depends(),
    actor: Actor = Depends(actor_dependency("read")),
    session: Session = Depends(session_dep),
):
    del actor
    rows, cursor = page_query(
        session, StatementVersion, merchant_id, pagination.limit, pagination.cursor
    )
    return {"items": [_statement_view(session, row) for row in rows], "next_cursor": cursor}


@router.get(
    "/statements/{statement_id}/lines",
    response_model=StatementLinePage,
    operation_id="listStatementLines",
    responses=errors,
)
def list_statement_lines(
    merchant_id: str,
    statement_id: str,
    limit: int = Query(default=25, ge=1, le=100),
    cursor: str | None = Query(default=None),
    actor: Actor = Depends(actor_dependency("read")),
    session: Session = Depends(session_dep),
):
    del actor
    statement = session.scalar(
        select(StatementVersion).where(
            StatementVersion.id == statement_id, StatementVersion.merchant_id == merchant_id
        )
    )
    if statement is None:
        raise HTTPException(404, "not_found")
    after = 1
    if cursor:
        if not cursor.startswith("r") or not cursor[1:].isdigit():
            raise HTTPException(422, "invalid_cursor")
        after = int(cursor[1:]) + 1
    rows = session.scalars(
        select(StatementLine)
        .where(
            StatementLine.statement_version_id == statement_id, StatementLine.row_number >= after
        )
        .order_by(StatementLine.row_number)
        .limit(limit + 1)
    ).all()
    has_more = len(rows) > limit
    rows = rows[:limit]
    return {
        "items": [
            {
                "row": row.row_number,
                "line_id": row.line_id,
                "operation_reference": row.operation_reference,
                "kind": row.kind,
                "amount_minor": row.amount_minor,
                "currency": row.currency,
                "effective_at": row.effective_at,
            }
            for row in rows
        ],
        "next_cursor": f"r{rows[-1].row_number}" if has_more and rows else None,
    }


@router.get(
    "/statements/{statement_id}",
    response_model=StatementView,
    operation_id="getStatement",
    responses=errors,
)
def get_statement(
    merchant_id: str,
    statement_id: str,
    actor: Actor = Depends(actor_dependency("read")),
    session: Session = Depends(session_dep),
):
    del actor
    row = session.scalar(
        select(StatementVersion).where(
            StatementVersion.id == statement_id, StatementVersion.merchant_id == merchant_id
        )
    )
    if row is None:
        raise HTTPException(404, "not_found")
    return _statement_view(session, row)


@router.post(
    "/reconciliation-runs",
    status_code=202,
    response_model=ReconciliationRunAccepted,
    operation_id="createReconciliationRun",
    responses=errors,
)
def create_run(
    merchant_id: str,
    body: ReconciliationRunRequest,
    request: Request,
    actor: Actor = Depends(actor_dependency("exceptions.investigate")),
    session: Session = Depends(session_dep),
):
    statement_id = body.statement_id
    statement = session.scalar(
        select(StatementVersion).where(
            StatementVersion.id == statement_id, StatementVersion.merchant_id == merchant_id
        )
    )
    if statement is None:
        raise HTTPException(404, "not_found")
    try:
        run, existing = create_reconciliation_run(
            session,
            statement,
            actor_type=actor.actor_type,
            actor_id=actor.user_id or actor.key_id or "system",
            now=datetime.now(UTC),
            correlation_id=request.state.correlation_id,
        )
    except ValueError as exc:
        raise _rejection(exc) from None
    session.commit()
    return {"run_id": run.id, "status": run.status, "existing": existing}


@router.get(
    "/reconciliation-runs",
    response_model=ReconciliationRunPage,
    operation_id="listReconciliationRuns",
    responses=errors,
)
def list_runs(
    merchant_id: str,
    pagination: Pagination = Depends(),
    actor: Actor = Depends(actor_dependency("read")),
    session: Session = Depends(session_dep),
):
    del actor
    rows, cursor = page_query(
        session, ReconciliationRun, merchant_id, pagination.limit, pagination.cursor
    )
    return {"items": [_run_view(session, row) for row in rows], "next_cursor": cursor}


@router.get(
    "/reconciliation-runs/{run_id}",
    response_model=ReconciliationRunView,
    operation_id="getReconciliationRun",
    responses=errors,
)
def get_run(
    merchant_id: str,
    run_id: str,
    actor: Actor = Depends(actor_dependency("read")),
    session: Session = Depends(session_dep),
):
    del actor
    row = session.scalar(
        select(ReconciliationRun).where(
            ReconciliationRun.id == run_id, ReconciliationRun.merchant_id == merchant_id
        )
    )
    if row is None:
        raise HTTPException(404, "not_found")
    return _run_view(session, row)


@router.get(
    "/reconciliation-runs/{run_id}/matches",
    response_model=ReconciliationMatchPage,
    operation_id="listReconciliationMatches",
    responses=errors,
)
def list_matches(
    merchant_id: str,
    run_id: str,
    reason: str | None = Query(
        default=None,
        pattern="^(exact|amount_mismatch|missing_at_provider|missing_locally|duplicate|timing_pending|conflicting_identity)$",
    ),
    limit: int = Query(default=25, ge=1, le=100),
    cursor: str | None = Query(default=None),
    actor: Actor = Depends(actor_dependency("read")),
    session: Session = Depends(session_dep),
):
    del actor
    run = session.scalar(
        select(ReconciliationRun).where(
            ReconciliationRun.id == run_id, ReconciliationRun.merchant_id == merchant_id
        )
    )
    if run is None:
        raise HTTPException(404, "not_found")
    stmt = select(ReconciliationMatch).where(ReconciliationMatch.run_id == run_id)
    if reason:
        stmt = stmt.where(ReconciliationMatch.reason == reason)
    if cursor:
        if not cursor.startswith("m") or len(cursor) <= 1:
            raise HTTPException(422, "invalid_cursor")
        stmt = stmt.where(ReconciliationMatch.id > cursor[1:])
    rows = session.scalars(stmt.order_by(ReconciliationMatch.id).limit(limit + 1)).all()
    more = len(rows) > limit
    rows = rows[:limit]
    return {
        "items": [
            {
                "operation_reference": row.operation_reference,
                "kind": row.kind,
                "provider_amount_minor": row.provider_amount_minor,
                "application_amount_minor": row.application_amount_minor,
                "difference_minor": row.difference_minor,
                "reason": row.reason,
                "line_id": row.line_id,
                "journal_id": row.journal_id,
                "exception_id": row.exception_id,
            }
            for row in rows
        ],
        "next_cursor": f"m{rows[-1].id}" if more and rows else None,
    }


@router.get(
    "/reconciliation-runs/{run_id}/export",
    response_model=ReconciliationExport,
    operation_id="exportReconciliationRun",
    responses=errors,
)
def export_run(
    merchant_id: str,
    run_id: str,
    format: str = Query(default="json", pattern="^(csv|json)$"),
    reason: str | None = Query(default=None),
    actor: Actor = Depends(actor_dependency("read")),
    session: Session = Depends(session_dep),
):
    del actor
    run = session.scalar(
        select(ReconciliationRun).where(
            ReconciliationRun.id == run_id, ReconciliationRun.merchant_id == merchant_id
        )
    )
    if run is None:
        raise HTTPException(404, "not_found")
    statement = session.get(StatementVersion, run.statement_version_id)
    if statement is None:
        raise HTTPException(404, "not_found")
    stmt = select(ReconciliationMatch).where(ReconciliationMatch.run_id == run.id)
    if reason:
        stmt = stmt.where(ReconciliationMatch.reason == reason)
    matches = session.scalars(stmt.order_by(ReconciliationMatch.id)).all()

    def safe(value: str) -> str:
        return "'" + value if value.startswith(("=", "+", "-", "@", "\t", "\r")) else value

    scope = {
        "run_id": run.id,
        "statement_id": statement.id,
        "statement_revision": statement.revision,
        "reason": reason,
    }
    if format == "json":
        data = {
            "run_id": safe(run.id),
            "statement_id": safe(statement.id),
            "statement_revision": statement.revision,
            "filter_scope": {"reason": safe(reason) if reason else None},
            "matches": [
                {
                    "operation_reference": safe(row.operation_reference),
                    "kind": safe(row.kind),
                    "provider_amount_minor": row.provider_amount_minor,
                    "application_amount_minor": row.application_amount_minor,
                    "difference_minor": row.difference_minor,
                    "reason": safe(row.reason),
                    "line_id": safe(row.line_id) if row.line_id else None,
                    "journal_id": safe(row.journal_id) if row.journal_id else None,
                }
                for row in matches
            ],
        }
        content = json.dumps(data, separators=(",", ":"))
        media_type = "application/json"
        filename = f"reconciliation-{run.id}.json"
    else:
        output = io.StringIO(newline="")
        writer = csv.writer(output, lineterminator="\n")
        writer.writerow(["run_id", safe(run.id)])
        writer.writerow(["statement_id", safe(statement.id)])
        writer.writerow(["statement_revision", statement.revision])
        writer.writerow(["filter_reason", safe(reason) if reason else ""])
        writer.writerow(
            [
                "operation_reference",
                "kind",
                "provider_amount_minor",
                "application_amount_minor",
                "difference_minor",
                "reason",
                "line_id",
                "journal_id",
            ]
        )
        for row in matches:
            writer.writerow(
                [
                    safe(row.operation_reference),
                    safe(row.kind),
                    row.provider_amount_minor,
                    row.application_amount_minor,
                    row.difference_minor,
                    safe(row.reason),
                    safe(row.line_id or ""),
                    safe(row.journal_id or ""),
                ]
            )
        content = output.getvalue()
        media_type = "text/csv; charset=utf-8"
        filename = f"reconciliation-{run.id}.csv"
    del scope
    return Response(
        content,
        media_type=media_type,
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )


def _exception_views(
    session: Session, exceptions: Sequence[ReconciliationException], actor: Actor
) -> list[dict[str, Any]]:
    unresolved = [row.id for row in exceptions if row.status != "resolved"]
    proofs = proving_runs(session, unresolved) if unresolved else {}
    return [_exception_view(session, row, actor, proofs.get(row.id)) for row in exceptions]


def _exception_view(
    session: Session, exception: ReconciliationException, actor: Actor, proof: str | None
) -> dict[str, Any]:
    history_rows = session.scalars(
        select(ReconciliationExceptionHistory)
        .where(ReconciliationExceptionHistory.exception_id == exception.id)
        .order_by(ReconciliationExceptionHistory.created_at, ReconciliationExceptionHistory.id)
    ).all()
    assigned = (
        session.get(User, exception.assigned_to_user_id) if exception.assigned_to_user_id else None
    )
    resolved_by = (
        session.get(User, exception.resolved_by_user_id) if exception.resolved_by_user_id else None
    )
    allowed = "exceptions.resolve" in actor.permissions
    blocked = None
    if exception.status == "resolved":
        blocked = "This exception is already resolved."
    elif not allowed:
        blocked = "Only a reviewer can resolve an exception."
    elif proof is None:
        blocked = "A later run must show that this problem is gone before it can be resolved."
    return {
        "id": exception.id,
        "run_id": exception.run_id,
        "statement_id": exception.statement_version_id,
        "operation_reference": exception.operation_reference,
        "kind": exception.kind,
        "reason": exception.reason,
        "material": exception.material,
        "provider_amount_minor": exception.provider_amount_minor,
        "application_amount_minor": exception.application_amount_minor,
        "difference_minor": exception.difference_minor,
        "status": exception.status,
        "assigned_to": {"type": "user", "id": assigned.id, "name": assigned.username}
        if assigned
        else None,
        "created_at": exception.created_at,
        "resolved_at": exception.resolved_at,
        "resolved_by": {"type": "user", "id": resolved_by.id, "name": resolved_by.username}
        if resolved_by
        else None,
        "resolution": {
            "reason": exception.resolution_reason,
            "evidence_run_id": exception.evidence_run_id,
        }
        if exception.resolution_reason and exception.evidence_run_id
        else None,
        "evidence_run_id": exception.evidence_run_id or proof,
        "can_resolve": blocked is None,
        "resolve_blocked_reason": blocked,
        "history": [
            {
                "at": row.created_at,
                "actor": _actor_view(session, row.actor_type, row.actor_id),
                "action": row.action,
                "note": row.note,
                "run_id": row.run_id,
            }
            for row in history_rows
        ],
    }


@router.get(
    "/exceptions",
    response_model=ReconciliationExceptionPage,
    operation_id="listReconciliationExceptions",
    responses=errors,
)
def list_exceptions(
    merchant_id: str,
    status: str | None = Query(default=None, pattern="^(open|investigating|resolved)$"),
    reason: str | None = Query(default=None),
    assigned_to: str | None = Query(default=None),
    limit: int = Query(default=25, ge=1, le=100),
    cursor: str | None = Query(default=None),
    actor: Actor = Depends(actor_dependency("read")),
    session: Session = Depends(session_dep),
):
    stmt = select(ReconciliationException).where(ReconciliationException.merchant_id == merchant_id)
    if status:
        stmt = stmt.where(ReconciliationException.status == status)
    if reason:
        stmt = stmt.where(ReconciliationException.reason == reason)
    if assigned_to:
        stmt = stmt.where(ReconciliationException.assigned_to_user_id == assigned_to)
    if cursor:
        at, row_id = decode_cursor(cursor)
        stmt = stmt.where(
            or_(
                ReconciliationException.created_at < at,
                and_(ReconciliationException.created_at == at, ReconciliationException.id < row_id),
            )
        )
    rows = session.scalars(
        stmt.order_by(
            ReconciliationException.created_at.desc(), ReconciliationException.id.desc()
        ).limit(limit + 1)
    ).all()
    more = len(rows) > limit
    rows = rows[:limit]
    next_cursor = encode_cursor(rows[-1].created_at, rows[-1].id) if more and rows else None
    return {
        "items": _exception_views(session, rows, actor),
        "next_cursor": next_cursor,
    }


@router.get(
    "/exceptions/{exception_id}",
    response_model=ReconciliationExceptionView,
    operation_id="getReconciliationException",
    responses=errors,
)
def get_exception(
    merchant_id: str,
    exception_id: str,
    actor: Actor = Depends(actor_dependency("read")),
    session: Session = Depends(session_dep),
):
    exception = session.scalar(
        select(ReconciliationException).where(
            ReconciliationException.id == exception_id,
            ReconciliationException.merchant_id == merchant_id,
        )
    )
    if exception is None:
        raise HTTPException(404, "not_found")
    return _exception_views(session, [exception], actor)[0]


@router.post(
    "/exceptions/{exception_id}/assign",
    response_model=ReconciliationExceptionView,
    operation_id="assignReconciliationException",
    responses=errors,
)
def assign_exception(
    merchant_id: str,
    exception_id: str,
    body: ExceptionAssignment,
    request: Request,
    actor: Actor = Depends(actor_dependency("exceptions.investigate")),
    session: Session = Depends(session_dep),
):
    exception = session.scalar(
        select(ReconciliationException).where(
            ReconciliationException.id == exception_id,
            ReconciliationException.merchant_id == merchant_id,
        )
    )
    if exception is None:
        raise HTTPException(404, "not_found")
    try:
        exception_assign(
            session,
            exception,
            user_id=body.user_id,
            actor_id=actor.user_id or "",
            correlation_id=request.state.correlation_id,
        )
    except LookupError:
        raise HTTPException(404, "not_found") from None
    except ValueError as exc:
        raise _rejection(exc) from None
    session.commit()
    return _exception_views(session, [exception], actor)[0]


@router.post(
    "/exceptions/{exception_id}/notes",
    response_model=ReconciliationExceptionView,
    operation_id="noteReconciliationException",
    responses=errors,
)
def note_exception(
    merchant_id: str,
    exception_id: str,
    body: ExceptionNote,
    request: Request,
    actor: Actor = Depends(actor_dependency("exceptions.investigate")),
    session: Session = Depends(session_dep),
):
    exception = session.scalar(
        select(ReconciliationException).where(
            ReconciliationException.id == exception_id,
            ReconciliationException.merchant_id == merchant_id,
        )
    )
    if exception is None:
        raise HTTPException(404, "not_found")
    try:
        exception_note(
            session,
            exception,
            actor_id=actor.user_id or "",
            text_value=body.text,
            correlation_id=request.state.correlation_id,
        )
    except ValueError as exc:
        raise _rejection(exc) from None
    session.commit()
    return _exception_views(session, [exception], actor)[0]


@router.post(
    "/exceptions/{exception_id}/resolve",
    response_model=ReconciliationExceptionView,
    operation_id="resolveReconciliationException",
    responses=errors,
)
def resolve_exception(
    merchant_id: str,
    exception_id: str,
    body: ExceptionResolution,
    request: Request,
    actor: Actor = Depends(actor_dependency("exceptions.resolve")),
    session: Session = Depends(session_dep),
):
    exception = session.scalar(
        select(ReconciliationException).where(
            ReconciliationException.id == exception_id,
            ReconciliationException.merchant_id == merchant_id,
        )
    )
    if exception is None:
        raise HTTPException(404, "not_found")
    try:
        exception_resolve(
            session,
            exception,
            reviewer_id=actor.user_id or "",
            reason=body.reason,
            evidence_run_id=body.evidence_run_id,
            correlation_id=request.state.correlation_id,
        )
    except ValueError as exc:
        raise _rejection(exc) from None
    session.commit()
    return _exception_views(session, [exception], actor)[0]
