"""Read-only HTML and JSON processor inspection routes."""

from __future__ import annotations

from collections.abc import Callable
from datetime import UTC, datetime
from typing import Any

from fastapi import Depends, FastAPI, Query
from fastapi.responses import HTMLResponse
from sqlalchemy import select
from sqlalchemy.orm import selectinload

from processor_sim.db import SessionLocal
from processor_sim.models import CallbackEvent, Operation
from processor_sim.operations import operation_json


def iso(value: datetime) -> str:
    return value.astimezone(UTC).isoformat(timespec="auto").replace("+00:00", "Z")


def register_inspector_routes(app: FastAPI, auth_dependency: Callable[..., None]) -> None:
    def _safe(s: object) -> str:
        return (
            str(s)
            .replace("&", "&amp;")
            .replace("<", "&lt;")
            .replace(">", "&gt;")
            .replace('"', "&quot;")
            .replace("'", "&#x27;")
        )

    @app.get("/inspector", response_class=HTMLResponse)
    def inspector(merchant_id: str = Query(pattern=r"^[A-Za-z0-9_-]{1,64}$")) -> str:
        with SessionLocal() as db:
            ops = db.scalars(
                select(Operation)
                .where(Operation.merchant_id == merchant_id)
                .order_by(Operation.recorded_at)
                .options(
                    selectinload(Operation.attempts),
                    selectinload(Operation.callbacks).selectinload(CallbackEvent.deliveries),
                )
            ).all()

            def callback_statuses(op: Operation) -> str:
                summaries = (f"{event.state}:{len(event.deliveries)}" for event in op.callbacks)
                return _safe(", ".join(summaries))

            entries = "".join(
                "<tr>"
                f"<td>{_safe(op.reference)}</td><td>{_safe(op.kind)}</td>"
                f"<td>{_safe(op.status)}</td><td>{op.amount_minor}</td>"
                f"<td>{len(op.attempts)}</td>"
                f"<td>{callback_statuses(op)}</td>"
                "</tr>"
                for op in ops
            )
        return (
            "<!doctype html><html><meta charset='utf-8'><title>Processor inspector</title>"
            "<h1>Processor operations</h1>"
            f"<p>Merchant {_safe(merchant_id)}</p>"
            "<table><thead><tr><th>Reference</th><th>Kind</th><th>Status</th><th>Pence</th>"
            "<th>Attempts</th><th>Callbacks state/deliveries</th>"
            f"</tr></thead><tbody>{entries}</tbody></table></html>"
        )

    @app.get("/inspector/operations")
    def inspector_json(
        merchant_id: str = Query(pattern=r"^[A-Za-z0-9_-]{1,64}$"),
        _: None = Depends(auth_dependency),
    ) -> dict[str, list[dict[str, Any]]]:
        with SessionLocal() as db:
            ops = db.scalars(
                select(Operation)
                .where(Operation.merchant_id == merchant_id)
                .options(
                    selectinload(Operation.attempts),
                    selectinload(Operation.callbacks).selectinload(CallbackEvent.deliveries),
                )
            ).all()
            return {
                "items": [
                    {
                        **operation_json(op),
                        "attempt_count": len(op.attempts),
                        "callbacks": [
                            {
                                "event_id": e.id,
                                "type": e.event_type,
                                "state": e.state,
                                "deliveries": [
                                    {
                                        "delivery_id": d.id,
                                        "at": iso(d.at),
                                        "status_code": d.status_code,
                                        "error": d.error,
                                    }
                                    for d in sorted(e.deliveries, key=lambda x: x.at)
                                ],
                            }
                            for e in op.callbacks
                        ],
                    }
                    for op in ops
                ]
            }
