"""Single provider client and result resolver shared by worker and scheduler."""

from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any, Literal, cast

import httpx
from opentelemetry.trace import SpanKind
from pydantic import BaseModel, ConfigDict, Field, StrictInt, ValidationError
from sqlalchemy import func, select

from ledgerflow.config import Settings
from ledgerflow.domain.financial import (
    account_balance,
    active_reserved,
    reconciliation_hold,
)
from ledgerflow.domain.transitions import (
    apply_provider_fact,
    lock_operation,
    record_investigation,
)
from ledgerflow.ids import new_id
from ledgerflow.observability.tracing import inject_current, start_span
from ledgerflow.persistence.models import (
    DeliveryAttempt,
    Operation,
    Payment,
    Refund,
    Reservation,
)


class ProviderResult(BaseModel):
    model_config = ConfigDict(extra="forbid")
    reference: str = Field(min_length=5, max_length=64)
    provider_operation_id: str = Field(min_length=1, max_length=80)
    kind: Literal["capture", "refund", "payout"]
    status: Literal["succeeded", "failed"]
    failure_code: str | None
    merchant_id: str = Field(min_length=5, max_length=40)
    amount_minor: StrictInt = Field(gt=0, le=10_000_000_000)
    currency: Literal["GBP"]
    original_reference: str | None
    effective_at: datetime
    recorded_at: datetime


@dataclass(frozen=True)
class ResolveResult:
    outcome: Literal[
        "applied",
        "duplicate",
        "stale",
        "investigation",
        "held",
        "unavailable",
        "invalid_response",
        "rejected",
    ]
    http_status: int | None = None


def _operation_snapshot(factory, operation_id: str) -> dict[str, Any] | None:
    with factory() as session:
        operation = session.scalar(select(Operation).where(Operation.id == operation_id))
        if operation is None:
            return None
        payment = session.get(Payment, operation.payment_id) if operation.payment_id else None
        original_reference = None
        if operation.refund_id:
            refund = session.get(Refund, operation.refund_id)
            if refund is not None:
                original_reference = session.scalar(
                    select(Operation.provider_reference).where(
                        Operation.payment_id == refund.payment_id, Operation.kind == "capture"
                    )
                )
        return {
            "id": operation.id,
            "merchant_id": operation.merchant_id,
            "reference": operation.provider_reference,
            "kind": operation.kind,
            "amount_minor": operation.amount_minor,
            "currency": operation.currency,
            "status": operation.status,
            "payment_method": payment.payment_method if payment else "sim_success",
            "original_reference": original_reference,
        }


def _start_attempt(
    factory,
    operation_id: str,
    method: str,
    path: str,
    now: datetime,
    correlation_id: str,
) -> tuple[str | None, str | None]:
    """Create a durable attempt and make the first payout dispatch check under row locks."""
    with factory.begin() as session:
        operation = lock_operation(session, operation_id)
        if operation is None:
            return None, None
        prior_attempts = int(
            session.scalar(
                select(func.count())
                .select_from(DeliveryAttempt)
                .where(
                    DeliveryAttempt.operation_id == operation_id,
                    DeliveryAttempt.channel == "provider_http",
                )
            )
            or 0
        )
        if operation.kind == "payout" and prior_attempts == 0 and operation.status == "accepted":
            reservation = session.scalar(
                select(Reservation)
                .where(Reservation.payout_id == operation.payout_id)
                .with_for_update()
                .execution_options(populate_existing=True)
            )
            held = reservation is None or reservation.status != "active"
            reason = "payout_dispatch_reservation_missing"
            if not held and reservation is not None:
                payable = account_balance(session, operation.merchant_id, "merchant_payable")
                other_holds = (
                    active_reserved(session, operation.merchant_id) - reservation.amount_minor
                )
                held = operation.amount_minor > payable - other_holds
                if held:
                    reason = "payout_dispatch_funds_changed"
            if not held and reconciliation_hold(session, operation.merchant_id):
                held = True
                reason = "payout_dispatch_reconciliation_hold"
            if held:
                record_investigation(
                    session, operation, reason, {"source": "first_provider_attempt"}
                )
                operation.next_check_at = now + timedelta(seconds=5)
                operation.needs_attention = False
                return None, "held"

        if operation.status == "accepted":
            apply_provider_fact(
                session,
                operation_id=operation.id,
                status="processing",
                correlation_id=correlation_id,
            )

        attempt_no = int(
            session.scalar(
                select(func.coalesce(func.max(DeliveryAttempt.attempt_no), 0) + 1).where(
                    DeliveryAttempt.operation_id == operation_id,
                    DeliveryAttempt.channel == "provider_http",
                )
            )
            or 1
        )
        attempt_id = new_id("att")
        session.add(
            DeliveryAttempt(
                id=attempt_id,
                operation_id=operation.id,
                merchant_id=operation.merchant_id,
                organisation_id=operation.organisation_id,
                channel="provider_http",
                attempt_no=attempt_no,
                outcome="started",
                http_status=None,
                details={"method": method, "path": path},
            )
        )
        return attempt_id, None


def _finish_attempt(factory, attempt_id: str | None, outcome: str, status_code: int | None) -> None:
    if attempt_id is None:
        return
    with factory.begin() as session:
        row = session.get(DeliveryAttempt, attempt_id)
        if row is not None:
            row.outcome = outcome
            row.http_status = status_code


def resolve_provider_operation(
    factory,
    client: httpx.Client,
    operation_id: str,
    settings: Settings,
    correlation_id: str,
    before_apply: Callable[[], None] | None = None,
) -> ResolveResult:
    snapshot = _operation_snapshot(factory, operation_id)
    if snapshot is None:
        return ResolveResult("rejected", 404)
    if snapshot["status"] in {"succeeded", "failed"}:
        return ResolveResult("duplicate", 200)
    base = settings.processor_base_url.rstrip("/")
    headers = {
        "Authorization": f"Bearer {settings.secret('processor_api_token')}",
        "X-Correlation-Id": correlation_id,
    }
    body = {
        "reference": snapshot["reference"],
        "merchant_id": snapshot["merchant_id"],
        "amount_minor": snapshot["amount_minor"],
        "currency": snapshot["currency"],
        "payment_method": snapshot["payment_method"] if snapshot["kind"] == "capture" else None,
        "original_reference": snapshot["original_reference"],
        "correlation_id": correlation_id,
    }

    def call(method: str, path: str, json_body: dict[str, Any] | None = None):
        attempt_id, skipped = _start_attempt(
            factory, operation_id, method, path, datetime.now(UTC), correlation_id
        )
        if skipped:
            return None, None, skipped
        try:
            route = "/operations/{reference}" if method == "GET" else f"/{snapshot['kind']}s"
            with start_span(
                "provider.http",
                kind=SpanKind.CLIENT,
                attributes={"http.request.method": method, "http.route": route},
            ):
                outgoing_headers = dict(headers)
                inject_current(outgoing_headers)
                response = client.request(
                    method,
                    f"{base}{path}",
                    headers=outgoing_headers,
                    json=json_body,
                )
        except httpx.HTTPError:
            _finish_attempt(factory, attempt_id, "network_error", None)
            return None, attempt_id, None
        _finish_attempt(
            factory,
            attempt_id,
            "http_response" if response.status_code < 500 else "http_error",
            response.status_code,
        )
        return response, attempt_id, None

    if snapshot["status"] == "accepted":
        response, attempt_id, skipped = call("POST", f"/{snapshot['kind']}s", body)
        if skipped:
            return ResolveResult("held")
    else:
        response, attempt_id, skipped = call("GET", f"/operations/{snapshot['reference']}")
        if skipped:
            return ResolveResult("held")
        if response is not None and response.status_code == 404:
            response, attempt_id, skipped = call("POST", f"/{snapshot['kind']}s", body)
            if skipped:
                return ResolveResult("held")

    if response is None or response.status_code == 429 or response.status_code >= 500:
        return ResolveResult("unavailable", response.status_code if response is not None else None)
    if response.status_code != 200:
        with factory.begin() as session:
            current = lock_operation(session, operation_id)
            if current is not None:
                record_investigation(
                    session,
                    current,
                    "provider_request_rejected",
                    {"http_status": response.status_code},
                )
        return ResolveResult("rejected", response.status_code)
    try:
        result = ProviderResult.model_validate(response.json())
    except (ValueError, TypeError, ValidationError):
        _finish_attempt(factory, attempt_id, "invalid_response", response.status_code)
        return ResolveResult("invalid_response", response.status_code)

    outcome = "investigation"
    with factory.begin() as session:
        current = lock_operation(session, operation_id)
        if current is None:
            return ResolveResult("rejected", 404)
        matches = (
            result.reference == current.provider_reference
            and result.merchant_id == current.merchant_id
            and result.kind == current.kind
            and result.amount_minor == current.amount_minor
            and result.currency == current.currency
        )
        if not matches:
            record_investigation(
                session,
                current,
                "provider_identity_mismatch",
                {"source": "provider_http", "fields": ["reference_or_operation_data"]},
            )
        else:
            if before_apply is not None:
                before_apply()
            outcome = apply_provider_fact(
                session,
                operation_id=current.id,
                status=result.status,
                failure_code=result.failure_code,
                effective_at=result.effective_at.isoformat(),
                provider_operation_id=result.provider_operation_id,
                occurred_at=result.recorded_at.isoformat(),
                merchant_id=result.merchant_id,
                kind=result.kind,
                amount_minor=result.amount_minor,
                currency=result.currency,
                correlation_id=correlation_id,
            )
    if outcome in {"applied", "duplicate", "stale", "investigation"}:
        return ResolveResult(
            cast(Literal["applied", "duplicate", "stale", "investigation"], outcome),
            200,
        )
    return ResolveResult("investigation", 200)
