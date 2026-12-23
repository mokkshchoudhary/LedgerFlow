"""Immutable statement issuing and download routes."""

from __future__ import annotations

import csv
import hashlib
import io
from collections.abc import Callable
from datetime import UTC, datetime
from typing import Any

from fastapi import Depends, FastAPI, Query, Response
from fastapi.responses import JSONResponse
from sqlalchemy import case, func, select, text
from sqlalchemy.orm import selectinload

from processor_sim.db import SessionLocal
from processor_sim.faults import _take_fault, integer_param, utc_now
from processor_sim.models import Fault, Operation, StatementLine, StatementRevision, new_id
from processor_sim.schemas import StatementInput

CSV_HEADER = "line_id,operation_reference,kind,amount_minor,currency,effective_at"


def register_statement_routes(
    app: FastAPI,
    auth_dependency: Callable[..., None],
    error: Callable[..., JSONResponse],
    iso: Callable[[datetime], str],
) -> None:
    def _statement_body(revision: StatementRevision) -> dict[str, Any]:
        lines = sorted(
            revision.lines, key=lambda line: (line.effective_at, line.operation_reference)
        )
        return {
            "statement_id": revision.statement_id,
            "revision": revision.revision,
            "merchant_id": revision.merchant_id,
            "currency": revision.currency,
            "start": iso(revision.start),
            "end": iso(revision.end),
            "opening_balance_minor": revision.opening_balance_minor,
            "closing_balance_minor": revision.closing_balance_minor,
            "issued_at": iso(revision.issued_at),
            "checksum": revision.checksum,
            "lines": [
                {
                    "line_id": line.line_id,
                    "operation_reference": line.operation_reference,
                    "kind": line.kind,
                    "amount_minor": line.amount_minor,
                    "currency": line.currency,
                    "effective_at": iso(line.effective_at),
                }
                for line in lines
            ],
        }

    @app.post("/statements")
    def create_statement(data: StatementInput, _: None = Depends(auth_dependency)) -> Response:
        start, end = data.start.astimezone(UTC), data.end.astimezone(UTC)
        stmt_key = hashlib.sha256(
            f"{data.merchant_id}|{data.currency}|{iso(start)}|{iso(end)}".encode()
        ).hexdigest()[:26]
        statement_id = f"stmt_{stmt_key}"
        with SessionLocal.begin() as db:
            db.execute(
                text("SELECT pg_advisory_xact_lock(hashtextextended(:merchant, 0))"),
                {"merchant": data.merchant_id},
            )
            previous = db.scalar(
                select(StatementRevision)
                .where(StatementRevision.statement_id == statement_id)
                .order_by(StatementRevision.revision.desc())
                .options(selectinload(StatementRevision.lines))
                .limit(1)
            )
            ops = db.scalars(
                select(Operation)
                .where(
                    Operation.merchant_id == data.merchant_id,
                    Operation.currency == data.currency,
                    Operation.status == "succeeded",
                    Operation.effective_at >= start,
                    Operation.effective_at < end,
                )
                .order_by(Operation.effective_at, Operation.reference)
            ).all()
            if len(ops) > 10_000:
                return JSONResponse(
                    status_code=422,
                    content={
                        "error": {
                            "code": "too_many_lines",
                            "message": "Statement exceeds 10000 lines",
                            "correlation_id": new_id("cor"),
                        }
                    },
                )
            opening = int(
                db.execute(
                    select(
                        func.coalesce(
                            func.sum(
                                case(
                                    (Operation.kind == "capture", Operation.amount_minor),
                                    else_=-Operation.amount_minor,
                                )
                            ),
                            0,
                        )
                    ).where(
                        Operation.merchant_id == data.merchant_id,
                        Operation.currency == data.currency,
                        Operation.status == "succeeded",
                        Operation.effective_at < start,
                    )
                ).scalar_one()
            )
            lines: list[dict[str, Any]] = []
            fault: Fault | None = None
            fault_applied = False
            for ix, op in enumerate(ops, 1):
                amount = op.amount_minor if op.kind == "capture" else -op.amount_minor
                if fault is None and not fault_applied:
                    fault = _take_fault(
                        db, data.merchant_id, "statement_amount_error", kind=op.kind
                    )
                if fault:
                    amount += integer_param(fault.params, "amount_delta_minor", 0)
                    fault = None
                    fault_applied = True
                lines.append(
                    {
                        "line_id": f"L{ix}",
                        "operation_reference": op.reference,
                        "kind": op.kind,
                        "amount_minor": amount,
                        "currency": op.currency,
                        "effective_at": iso(op.effective_at),
                    }
                )
            closing = opening + sum(line["amount_minor"] for line in lines)
            csv_buffer = io.StringIO(newline="")
            writer = csv.writer(csv_buffer, lineterminator="\n")
            writer.writerow(CSV_HEADER.split(","))
            for line in lines:
                writer.writerow(
                    [
                        line["line_id"],
                        line["operation_reference"],
                        line["kind"],
                        line["amount_minor"],
                        line["currency"],
                        line["effective_at"],
                    ]
                )
            csv_bytes = csv_buffer.getvalue().encode()
            checksum = hashlib.sha256(csv_bytes).hexdigest()
            if (
                previous
                and previous.checksum == checksum
                and previous.opening_balance_minor == opening
                and previous.closing_balance_minor == closing
            ):
                return JSONResponse(_statement_body(previous))
            revision = StatementRevision(
                id=new_id("stm"),
                statement_id=statement_id,
                revision=1 if not previous else previous.revision + 1,
                merchant_id=data.merchant_id,
                currency=data.currency,
                start=start,
                end=end,
                opening_balance_minor=opening,
                closing_balance_minor=closing,
                issued_at=utc_now(),
                checksum=checksum,
            )
            db.add(revision)
            db.flush()
            for line in lines:
                db.add(
                    StatementLine(
                        revision_id=revision.id,
                        line_id=line["line_id"],
                        operation_reference=line["operation_reference"],
                        kind=line["kind"],
                        amount_minor=line["amount_minor"],
                        currency=line["currency"],
                        effective_at=datetime.fromisoformat(
                            line["effective_at"].replace("Z", "+00:00")
                        ),
                    )
                )
            db.flush()
            return JSONResponse(_statement_body(revision))

    @app.get("/statements/{statement_id}/revisions/{revision_number}")
    def get_statement(
        statement_id: str,
        revision_number: int,
        format: str = Query("json", pattern="^(json|csv)$"),
        _: None = Depends(auth_dependency),
    ) -> Response:
        with SessionLocal() as db:
            revision = db.scalar(
                select(StatementRevision)
                .where(
                    StatementRevision.statement_id == statement_id,
                    StatementRevision.revision == revision_number,
                )
                .options(selectinload(StatementRevision.lines))
            )
            if not revision:
                return error("unknown_statement", "Statement revision not found", new_id("cor"))
            body = _statement_body(revision)
        headers = {
            "X-Statement-Id": statement_id,
            "X-Statement-Revision": str(revision_number),
            "X-Statement-Opening": str(body["opening_balance_minor"]),
            "X-Statement-Closing": str(body["closing_balance_minor"]),
            "X-Statement-Start": body["start"],
            "X-Statement-End": body["end"],
            "X-Statement-Currency": body["currency"],
        }
        if format == "json":
            return JSONResponse(body, headers=headers)
        out = io.StringIO(newline="")
        writer = csv.writer(out, lineterminator="\n")
        writer.writerow(CSV_HEADER.split(","))
        for line in body["lines"]:
            writer.writerow(
                [
                    line[k]
                    for k in (
                        "line_id",
                        "operation_reference",
                        "kind",
                        "amount_minor",
                        "currency",
                        "effective_at",
                    )
                ]
            )
        return Response(out.getvalue(), media_type="text/csv; charset=utf-8", headers=headers)
