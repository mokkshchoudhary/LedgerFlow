import logging
import re
import time

from fastapi import FastAPI, HTTPException, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from opentelemetry.trace import SpanKind, Status, StatusCode
from sqlalchemy.exc import OperationalError
from sqlalchemy.exc import TimeoutError as PoolTimeoutError

from ledgerflow.domain.payments import DomainConflict
from ledgerflow.observability.logging import reset_correlation_id, set_correlation_id
from ledgerflow.observability.tracing import (
    current_trace_context,
    extract_trace_context,
    start_span,
)

logger = logging.getLogger("ledgerflow")


def error_payload(request: Request, code: str, message: str, details=None) -> dict:
    result = {"code": code, "message": message, "correlation_id": request.state.correlation_id}
    if details:
        result["details"] = details
    return {"error": result}


def install_error_handlers(app: FastAPI) -> None:
    @app.exception_handler(RequestValidationError)
    def validation_error(request: Request, exc: RequestValidationError):
        details = []
        for item in exc.errors():
            loc = item.get("loc", ())
            field = ".".join(
                str(part) for part in loc if part not in {"body", "query", "path", "header"}
            )
            details.append(
                {
                    "field": f"body.{field}" if loc and loc[0] == "body" else field or "request",
                    "code": item.get("type", "invalid"),
                }
            )
        return JSONResponse(
            error_payload(request, "validation_error", "Request validation failed.", details),
            status_code=422,
        )

    @app.exception_handler(HTTPException)
    def http_error(request: Request, exc: HTTPException):
        status = exc.status_code
        code, message = {
            400: ("bad_request", "Request could not be read."),
            401: ("unauthorized", "Valid credentials are required."),
            403: ("forbidden", "Action is not permitted."),
            404: ("not_found", "Resource was not found."),
            405: ("method_not_allowed", "Method is not allowed for this route."),
            409: ("conflict", "Request conflicts with current state."),
            413: ("request_too_large", "Request body exceeds the limit."),
            422: ("validation_error", "Request validation failed."),
            429: ("rate_limited", "Too many requests."),
            503: ("unavailable", "Service is temporarily unavailable."),
        }.get(status, ("request_failed", "Request could not be completed."))
        if status == 403 and exc.detail == "csrf_failed":
            code, message = "csrf_failed", "A valid CSRF token is required for this action."
        elif status == 403 and exc.detail == "origin_not_allowed":
            code, message = "origin_not_allowed", "Request origin is not permitted."
        elif status == 403 and exc.detail == "wrong_role":
            code, message = "wrong_role", "The next demo action requires another role."
        elif status == 403 and exc.detail == "showcase_read_only":
            code, message = "showcase_read_only", "The showcase session is read-only."
        return JSONResponse(
            error_payload(request, code, message), status_code=status, headers=exc.headers
        )

    @app.exception_handler(DomainConflict)
    def conflict_error(request: Request, exc: DomainConflict):
        messages = {
            "idempotency_key_reuse": "Idempotency key was used with a different request.",
            "order_already_submitted": "Order already has a payment command.",
            "insufficient_funds": "Insufficient available merchant funds.",
            "refund_capacity_exceeded": "Refund exceeds the remaining refundable amount.",
            "payment_not_refundable": "Payment has not completed successfully.",
            "self_approval_forbidden": "A payout requester cannot approve their own payout.",
            "payout_reservation_missing": "Payout reservation is no longer active.",
            "reconciliation_hold": "Payout is blocked by unresolved reconciliation exceptions.",
            "statement_superseded": "A newer revision of this statement exists. Use that one.",
            "exception_already_resolved": "Exception is already resolved.",
            "later_evidence_required": "Evidence must be later than the last run that saw it.",
            "evidence_does_not_prove_match": "That run does not prove that the problem is gone.",
            "last_owner_required": "At least one active owner must remain on the merchant.",
            "membership_exists": "That user is already an active merchant member.",
            "self_rejection_forbidden": "A payout requester cannot reject their own payout.",
            "key_scope_not_allowed": "One or more requested API key scopes are not allowed.",
            "api_key_revoked": "A revoked API key cannot be rotated.",
            "payout_not_pending": "This payout is no longer awaiting a decision.",
        }
        return JSONResponse(
            error_payload(
                request,
                exc.code,
                messages.get(exc.code, "Request conflicts with current state."),
                [{"field": key, "code": str(value)} for key, value in exc.details.items()] or None,
            ),
            status_code=409,
        )

    @app.exception_handler(OperationalError)
    @app.exception_handler(PoolTimeoutError)
    def database_unavailable(request: Request, exc: Exception):
        # Lost connection, no free connection, or a lock held longer than the limit. All are
        # rolled back, so the same request with the same idempotency key is safe to send again.
        logger.warning(
            "database_unavailable",
            extra={
                "correlation_id": getattr(request.state, "correlation_id", ""),
                "error_type": type(getattr(exc, "orig", None) or exc).__name__,
            },
        )
        return JSONResponse(
            error_payload(
                request, "unavailable", "Service is busy or unavailable. Try the request again."
            ),
            status_code=503,
            headers={"Retry-After": "2"},
        )

    @app.exception_handler(Exception)
    def safe_error(request: Request, exc: Exception):
        logger.exception(
            "request_failed", extra={"correlation_id": getattr(request.state, "correlation_id", "")}
        )
        return JSONResponse(
            error_payload(request, "internal_error", "Request could not be completed."),
            status_code=500,
        )


class RequestContextAndLimit:
    """Pure ASGI request IDs, W3C tracing and a streaming request body limit."""

    def __init__(
        self,
        app,
        max_body: int = 16384,
        statement_import_body: int = 1_100_000,
        metrics=None,
    ):
        self.app = app
        self.max_body = max_body
        self.statement_import_body = statement_import_body
        self.metrics = metrics

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        from ledgerflow.ids import new_id

        headers = {
            key.lower().decode("latin1"): value.decode("latin1")
            for key, value in scope.get("headers", [])
        }
        max_body = (
            self.statement_import_body
            if scope.get("path", "").endswith("/statements/import")
            else self.max_body
        )
        raw_correlation = headers.get("x-correlation-id", "")
        correlation = (
            raw_correlation
            if re.fullmatch(r"cor_[A-Za-z0-9_-]{1,36}", raw_correlation)
            else new_id("cor")
        )
        scope.setdefault("state", {})["correlation_id"] = correlation
        started = time.perf_counter()
        status_code = 500
        latency: float | None = None

        async def send_with_correlation(message):
            nonlocal status_code, latency
            if message["type"] == "http.response.start":
                status_code = int(message["status"])
                # Up to the first byte: an event stream stays open for minutes and is not slow.
                latency = time.perf_counter() - started
                message = {
                    **message,
                    "headers": [
                        *message.get("headers", []),
                        (b"x-correlation-id", correlation.encode()),
                    ],
                }
            await send(message)

        parent = extract_trace_context(headers)
        method = scope.get("method", "OTHER")
        if method not in {"GET", "HEAD", "POST", "PUT", "PATCH", "DELETE", "OPTIONS"}:
            method = "OTHER"
        with start_span(
            f"HTTP {method}",
            parent=parent,
            kind=SpanKind.SERVER,
            attributes={"http.request.method": method},
        ) as span:
            scope["state"]["trace_context"] = current_trace_context()
            token = set_correlation_id(correlation)
            try:
                await self._dispatch(scope, receive, send_with_correlation, headers, max_body)
            finally:
                route = getattr(scope.get("route"), "path", None) or "unmatched"
                span.set_attribute("http.route", route)
                span.set_attribute("http.response.status_code", status_code)
                if status_code >= 500:
                    span.set_status(Status(StatusCode.ERROR))
                if self.metrics is not None:
                    self.metrics.observe_http(
                        route,
                        method,
                        status_code,
                        latency if latency is not None else time.perf_counter() - started,
                    )
                reset_correlation_id(token)

    async def _dispatch(self, scope, receive, send, headers, max_body):
        raw_length = headers.get("content-length")
        invalid_length = raw_length is not None and not raw_length.isdigit()
        too_large = raw_length is not None and raw_length.isdigit() and int(raw_length) > max_body

        received = 0
        exceeded = invalid_length or too_large

        async def limited_receive():
            nonlocal received, exceeded
            message = await receive()
            if message["type"] == "http.request":
                received += len(message.get("body", b""))
                exceeded = exceeded or received > max_body
            return message

        if not exceeded:
            chunks = []
            more = True
            while more:
                msg = await limited_receive()
                chunks.append(msg.get("body", b""))
                more = msg.get("more_body", False)
                if exceeded:
                    break
            if not exceeded:
                data = b"".join(chunks)
                sent = False

                async def replay():
                    nonlocal sent
                    if not sent:
                        sent = True
                        return {"type": "http.request", "body": data, "more_body": False}
                    # Streaming responses keep a receive task open while sending. Preserve the
                    # underlying connection signal instead of cancelling the stream immediately.
                    return await receive()

                await self.app(scope, replay, send)
                return
        status = 400 if invalid_length else 413
        payload = {
            "error": {
                "code": "bad_request" if invalid_length else "request_too_large",
                "message": "Invalid Content-Length header."
                if invalid_length
                else "Request body exceeds the limit.",
                "correlation_id": scope["state"]["correlation_id"],
            }
        }
        body = __import__("json").dumps(payload).encode()
        await send(
            {
                "type": "http.response.start",
                "status": status,
                "headers": [
                    (b"content-type", b"application/json"),
                    (b"content-length", str(len(body)).encode()),
                    (b"x-correlation-id", scope["state"]["correlation_id"].encode()),
                ],
            }
        )
        await send({"type": "http.response.body", "body": body})
