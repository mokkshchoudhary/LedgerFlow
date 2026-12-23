"""Authenticated operation routes and their local authorization errors."""

from __future__ import annotations

import asyncio
import hmac
from collections.abc import Callable, MutableMapping
from typing import Annotated, Any

from fastapi import Depends, FastAPI, Header, Request, Response
from fastapi.responses import JSONResponse
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError

from processor_sim.config import get_settings
from processor_sim.db import SessionLocal
from processor_sim.faults import _take_fault, integer_param
from processor_sim.models import Operation, OperationAttempt
from processor_sim.observability import current_context
from processor_sim.operations import _execute, operation_json
from processor_sim.schemas import OperationInput
from processor_sim.trace_context import remember_operation_context

settings = get_settings()


class DropConnection(Exception):
    """A deliberate response drop after the provider operation commits."""


class AuthError(Exception):
    pass


class HiddenAdmin(Exception):
    pass


def _auth(authorization: Annotated[str | None, Header()] = None) -> None:
    token = authorization.removeprefix("Bearer ") if authorization else ""
    if not hmac.compare_digest(
        token.encode("utf-8"), settings.processor_api_token.get_secret_value().encode("utf-8")
    ):
        raise AuthError


def _admin(authorization: Annotated[str | None, Header()] = None) -> None:
    token = authorization.removeprefix("Bearer ") if authorization else ""
    if not settings.processor_admin_enabled:
        raise HiddenAdmin
    if not hmac.compare_digest(
        token.encode("utf-8"), settings.processor_admin_token.get_secret_value().encode("utf-8")
    ):
        raise AuthError


def register_operation_routes(app: FastAPI, error: Callable[..., JSONResponse]) -> None:
    def operation_route(kind: str):
        def route(data: OperationInput, request: Request, _: None = Depends(_auth)) -> Response:
            if kind == "capture" and data.payment_method not in {"sim_success", "sim_decline"}:
                return JSONResponse(
                    status_code=422,
                    content={
                        "error": {
                            "code": "invalid_payment_method",
                            "message": "Unsupported simulator payment method",
                            "correlation_id": data.correlation_id,
                        }
                    },
                )
            if kind == "capture" and data.original_reference is not None:
                return JSONResponse(
                    status_code=422,
                    content={
                        "error": {
                            "code": "invalid_operation_data",
                            "message": "Capture cannot have an original reference",
                            "correlation_id": data.correlation_id,
                        }
                    },
                )
            if kind == "refund" and (
                not data.original_reference or data.payment_method is not None
            ):
                return JSONResponse(
                    status_code=422,
                    content={
                        "error": {
                            "code": "invalid_operation_data",
                            "message": "Refund requires an original reference",
                            "correlation_id": data.correlation_id,
                        }
                    },
                )
            if kind == "payout" and (
                data.payment_method is not None or data.original_reference is not None
            ):
                return JSONResponse(
                    status_code=422,
                    content={
                        "error": {
                            "code": "invalid_operation_data",
                            "message": "Payout has no payment method or original reference",
                            "correlation_id": data.correlation_id,
                        }
                    },
                )
            with SessionLocal() as db:
                # Record unavailable attempts, but never store an operation.
                fault = _take_fault(db, data.merchant_id, "unavailable")
                if fault:
                    db.add(
                        OperationAttempt(
                            reference=data.reference,
                            operation_id=None,
                            kind=kind,
                            result="unavailable",
                        )
                    )
                    db.commit()
                    return error(
                        "unavailable", "Simulator temporarily unavailable", data.correlation_id
                    )
                response_drop = None
                delay = None
                try:
                    with db.begin_nested():
                        op, conflict, replayed = _execute(db, kind, data)
                    if op is not None and conflict is None and not replayed:
                        remember_operation_context(op.id, current_context(), data.correlation_id)
                    db.commit()
                except IntegrityError:
                    db.rollback()
                    with SessionLocal() as retry_db:
                        op = retry_db.scalar(
                            select(Operation).where(Operation.reference == data.reference)
                        )
                        if op is None:
                            return error(
                                "reference_conflict",
                                "Reference conflicts with an existing operation",
                                data.correlation_id,
                            )
                        same = (
                            op.merchant_id == data.merchant_id
                            and op.kind == kind
                            and op.amount_minor == data.amount_minor
                            and op.currency == data.currency
                            and op.payment_method == data.payment_method
                            and op.original_reference == data.original_reference
                        )
                        if not same:
                            return error(
                                "reference_conflict",
                                "Reference conflicts with an existing operation",
                                data.correlation_id,
                            )
                        retry_db.add(
                            OperationAttempt(
                                reference=data.reference,
                                operation_id=op.id,
                                kind=kind,
                                result="replayed",
                            )
                        )
                        retry_db.commit()
                        body = operation_json(op)
                    if response_drop:
                        raise DropConnection from None
                    if delay:
                        return DeferredResponse(body, integer_param(delay.params, "delay_ms", 0))
                    return JSONResponse(body, headers={"X-Correlation-Id": data.correlation_id})
                if conflict:
                    db.commit()
                    return error(
                        conflict,
                        "Reference conflicts with an existing operation",
                        data.correlation_id,
                    )
                assert op is not None
                body = operation_json(op)
                # These faults are consumed only after an operation outcome is durable; their
                # effects therefore cannot outlive a rolled-back savepoint.
                with SessionLocal.begin() as fault_db:
                    response_drop = _take_fault(
                        fault_db, data.merchant_id, "accept_then_drop_response"
                    )
                    delay = _take_fault(fault_db, data.merchant_id, "delay_response")
            if response_drop:
                raise DropConnection from None
            if delay:
                return DeferredResponse(body, integer_param(delay.params, "delay_ms", 0))
            return JSONResponse(body, headers={"X-Correlation-Id": data.correlation_id})

        return route

    class DeferredResponse(JSONResponse):
        def __init__(self, body: dict[str, Any], milliseconds: int) -> None:
            super().__init__(content=body, media_type="application/json")
            self.milliseconds = min(max(milliseconds, 0), 30_000)

        async def __call__(self, scope: MutableMapping[str, Any], receive: Any, send: Any) -> None:
            await asyncio.sleep(self.milliseconds / 1000)
            await super().__call__(scope, receive, send)

    app.add_api_route(
        "/captures", operation_route("capture"), methods=["POST"], response_model=None
    )
    app.add_api_route("/refunds", operation_route("refund"), methods=["POST"], response_model=None)
    app.add_api_route("/payouts", operation_route("payout"), methods=["POST"], response_model=None)
