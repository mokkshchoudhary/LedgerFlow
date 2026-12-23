"""Independent fictional payment processor HTTP service."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Any

from alembic.config import Config as AlembicConfig
from alembic.script import ScriptDirectory
from fastapi import Depends, Query, Request, Response
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from sqlalchemy import select, text
from starlette.exceptions import HTTPException as StarletteHTTPException

from processor_sim.app_factory import create_app
from processor_sim.config import get_settings
from processor_sim.db import SessionLocal, engine
from processor_sim.faults import utc_now
from processor_sim.inspector import register_inspector_routes
from processor_sim.models import (
    CallbackEvent,
    Fault,
    Operation,
    new_id,
)
from processor_sim.operations import operation_json
from processor_sim.routes import (
    AuthError,
    DropConnection,
    HiddenAdmin,
    _admin,
    _auth,
    register_operation_routes,
)
from processor_sim.schemas import REF_RE, FaultInput, ReleaseInput
from processor_sim.statements import register_statement_routes

settings = get_settings()
CSV_HEADER = "line_id,operation_reference,kind,amount_minor,currency,effective_at"


def iso(value: datetime) -> str:
    return value.astimezone(UTC).isoformat(timespec="auto").replace("+00:00", "Z")


def error(code: str, message: str, correlation_id: str) -> JSONResponse:
    status_code = {
        "reference_conflict": 409,
        "unknown_reference": 404,
        "unknown_statement": 404,
        "unknown_fault": 404,
        "unavailable": 503,
    }.get(code, 422)
    return JSONResponse(
        status_code=status_code,
        content={"error": {"code": code, "message": message, "correlation_id": correlation_id}},
        headers={"X-Correlation-Id": correlation_id},
    )


app = create_app()


@app.exception_handler(RequestValidationError)
async def validation_error(_: Request, exc: RequestValidationError) -> JSONResponse:
    fields = sorted(
        {
            ".".join(str(part) for part in item["loc"] if part != "body") or "request"
            for item in exc.errors()
        }
    )
    return JSONResponse(
        status_code=422,
        content={
            "error": {
                "code": "validation_error",
                "message": "Invalid request fields: " + ", ".join(fields),
                "correlation_id": new_id("cor"),
            }
        },
    )


@app.exception_handler(StarletteHTTPException)
async def http_error(_: Request, exc: StarletteHTTPException) -> JSONResponse:
    if exc.status_code == 404:
        code, message = "not_found", "Not found"
    elif exc.status_code == 405:
        code, message = "method_not_allowed", "Method not allowed"
    else:
        code, message = "http_error", "Request failed"
    return JSONResponse(
        status_code=exc.status_code,
        content={"error": {"code": code, "message": message, "correlation_id": new_id("cor")}},
    )


class BodyTooLarge(Exception):
    pass


@app.middleware("http")
async def request_safety(request: Request, call_next: Any) -> Response:
    corr = request.headers.get("x-correlation-id")
    if corr is not None and not REF_RE.fullmatch(corr):
        return error("invalid_correlation_id", "Invalid correlation_id", new_id("cor"))
    size = request.headers.get("content-length")
    if size and size.isdecimal() and int(size) > 65_536:
        return JSONResponse(
            status_code=413,
            content={
                "error": {
                    "code": "body_too_large",
                    "message": "Request body exceeds 64 KiB",
                    "correlation_id": new_id("cor"),
                }
            },
        )
    total = 0
    receive = request.receive

    async def limited_receive() -> Any:
        nonlocal total
        message = await receive()
        if message["type"] == "http.request":
            total += len(message.get("body", b""))
            if total > 65_536:
                raise BodyTooLarge
        return message

    try:
        request._receive = limited_receive
        return await call_next(request)
    except BodyTooLarge:
        return JSONResponse(
            status_code=413,
            content={
                "error": {
                    "code": "body_too_large",
                    "message": "Request body exceeds 64 KiB",
                    "correlation_id": new_id("cor"),
                }
            },
        )


@app.exception_handler(DropConnection)
async def drop_connection(request: Request, _: DropConnection) -> Response:
    abort = request.scope.get("extensions", {}).get("processor.abort")
    if abort is not None:
        abort()
    return Response(status_code=204)


@app.exception_handler(AuthError)
def auth_handler(_: Request, __: AuthError) -> JSONResponse:
    return JSONResponse(
        status_code=401,
        content={
            "error": {
                "code": "unauthorized",
                "message": "Invalid credentials",
                "correlation_id": new_id("cor"),
            }
        },
    )


@app.exception_handler(HiddenAdmin)
def hidden_handler(_: Request, __: HiddenAdmin) -> JSONResponse:
    return JSONResponse(
        status_code=404,
        content={
            "error": {
                "code": "not_found",
                "message": "Not found",
                "correlation_id": new_id("cor"),
            }
        },
    )


@app.get("/health/live")
def live() -> dict[str, str]:
    return {"status": "live"}


@app.get("/health/ready")
def ready() -> JSONResponse:
    try:
        with engine.connect() as conn:
            conn.execute(text("SELECT 1"))
            rev = conn.execute(text("SELECT version_num FROM alembic_version")).scalar_one()
        config = AlembicConfig("migrations/processor/alembic.ini")
        head = ScriptDirectory.from_config(config).get_current_head()
        if rev != head:
            return JSONResponse(status_code=503, content={"status": "not_ready", "revision": rev})
        return JSONResponse({"status": "ready", "revision": rev})
    except Exception:
        return JSONResponse(status_code=503, content={"status": "not_ready"})


register_operation_routes(app, error)


@app.get("/operations/{reference}")
def get_operation(reference: str, _: None = Depends(_auth)) -> Response:
    with SessionLocal() as db:
        op = db.scalar(select(Operation).where(Operation.reference == reference))
        if not op:
            return error(
                "unknown_reference", "No operation exists for this reference", new_id("cor")
            )
        return JSONResponse(operation_json(op))


register_statement_routes(app, _auth, error, iso)


@app.post("/admin/faults", status_code=201)
def create_fault(data: FaultInput, _: None = Depends(_admin)) -> dict[str, str]:
    with SessionLocal.begin() as db:
        fault = Fault(
            merchant_id=data.merchant_id,
            fault=data.fault,
            count_remaining=1 if data.fault == "hold_callbacks" else data.count,
            params=data.params,
            expires_at=utc_now() + timedelta(seconds=data.expires_in_seconds),
        )
        db.add(fault)
        db.flush()
        return {"fault_id": fault.id}


@app.get("/admin/faults")
def list_faults(
    merchant_id: str = Query(pattern=r"^[A-Za-z0-9_-]{1,64}$"), _: None = Depends(_admin)
) -> dict[str, list[dict[str, Any]]]:
    with SessionLocal() as db:
        rows = db.scalars(
            select(Fault).where(Fault.merchant_id == merchant_id).order_by(Fault.created_at)
        ).all()
        return {
            "items": [
                {
                    "fault_id": f.id,
                    "merchant_id": f.merchant_id,
                    "fault": f.fault,
                    "count_remaining": f.count_remaining,
                    "params": f.params,
                    "expires_at": iso(f.expires_at),
                }
                for f in rows
            ]
        }


@app.delete("/admin/faults/{fault_id}", status_code=204)
def delete_fault(fault_id: str, _: None = Depends(_admin)) -> Response:
    with SessionLocal.begin() as db:
        row = db.get(Fault, fault_id)
        if not row:
            return error("unknown_fault", "Fault not found", new_id("cor"))
        db.delete(row)
    return Response(status_code=204)


@app.post("/admin/callbacks/release")
def release_callbacks(data: ReleaseInput, _: None = Depends(_admin)) -> dict[str, int]:
    with SessionLocal.begin() as db:
        rows = db.scalars(
            select(CallbackEvent)
            .join(Operation)
            .where(Operation.merchant_id == data.merchant_id, CallbackEvent.state == "held")
            .with_for_update(of=CallbackEvent)
        ).all()
        for row in rows:
            row.state = "queued"
            row.next_attempt_at = utc_now()
        hold_faults = db.scalars(
            select(Fault).where(
                Fault.merchant_id == data.merchant_id,
                Fault.fault == "hold_callbacks",
            )
        ).all()
        for fault in hold_faults:
            db.delete(fault)
    return {"released": len(rows)}


register_inspector_routes(app, _auth)


@app.middleware("http")
async def correlation_header(request: Request, call_next: Any) -> Response:
    response = await call_next(request)
    response.headers.setdefault("X-Correlation-Id", new_id("cor"))
    return response
