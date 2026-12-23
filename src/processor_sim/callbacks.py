"""Asynchronous callback delivery worker for the independent processor."""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
import secrets
import time
from datetime import UTC, datetime, timedelta
from threading import Event
from typing import Any

import httpx
from opentelemetry.context import Context
from opentelemetry.trace import SpanKind
from sqlalchemy import func, select

from processor_sim.config import get_settings
from processor_sim.db import SessionLocal
from processor_sim.models import CallbackDelivery, CallbackEvent, Operation, new_id
from processor_sim.observability import (
    current_context,
    extract,
    link,
    tracer,
)
from processor_sim.trace_context import operation_context


def utc_now() -> datetime:
    return datetime.now(UTC)


def iso(value: datetime) -> str:
    return value.astimezone(UTC).isoformat(timespec="auto").replace("+00:00", "Z")


settings = get_settings()


async def callback_worker(stop: Event) -> None:
    """Claim due callback rows with short leases; HTTP is always outside the DB transaction."""
    client = httpx.AsyncClient(
        timeout=httpx.Timeout(
            settings.callback_read_timeout, connect=settings.callback_connect_timeout
        )
    )
    try:
        while not stop.is_set():
            claimed: list[tuple[str, str, int, int, bool, dict[str, Any]]] = []
            with SessionLocal.begin() as db:
                now = utc_now()
                rows = db.scalars(
                    select(CallbackEvent)
                    .where(
                        CallbackEvent.state == "queued",
                        CallbackEvent.next_attempt_at <= now,
                        (CallbackEvent.lease_until.is_(None) | (CallbackEvent.lease_until < now)),
                    )
                    .order_by(CallbackEvent.next_attempt_at)
                    .limit(16)
                    .with_for_update(skip_locked=True)
                ).all()
                for event in rows:
                    op = db.get(Operation, event.operation_id)
                    if not op:
                        event.state = "failed"
                        continue
                    event.lease_token = new_id("lease")
                    event.lease_until = now + timedelta(
                        seconds=max(
                            120,
                            settings.callback_connect_timeout + settings.callback_read_timeout + 1,
                        )
                    )
                    attempt = (
                        db.scalar(
                            select(func.count())
                            .select_from(CallbackDelivery)
                            .where(CallbackDelivery.event_id == event.id)
                        )
                        or 0
                    )
                    body = {
                        "schema_version": 1,
                        "event_id": event.id,
                        "type": event.event_type,
                        "merchant_id": op.merchant_id,
                        "operation_reference": op.reference,
                        "kind": op.kind,
                        "amount_minor": op.amount_minor + event.amount_delta_minor,
                        "currency": op.currency,
                        "provider_operation_id": op.id,
                        "failure_code": op.failure_code,
                        "effective_at": iso(op.effective_at),
                        "occurred_at": iso(op.recorded_at),
                    }
                    claimed.append(
                        (
                            event.id,
                            event.lease_token,
                            attempt,
                            event.copies,
                            event.bad_signature_first,
                            body,
                        )
                    )
            if not claimed:
                await asyncio.sleep(settings.callback_poll_seconds)
                continue

            async def deliver(claim: tuple[str, str, int, int, bool, dict[str, Any]]) -> None:
                event_id, lease, previous, copies, bad_first, body = claim
                requested_copies = max(copies, 2) if bad_first else copies
                delivery_copies = min(requested_copies, max(0, 8 - previous))
                for copy_no in range(delivery_copies):
                    attempt_no = previous + copy_no + 1
                    raw = json.dumps(body, separators=(",", ":"), ensure_ascii=False).encode()
                    timestamp = str(int(time.time()))
                    delivery_id = new_id("cdl")
                    message = timestamp.encode() + b"." + raw
                    signature = hmac.new(
                        settings.callback_signing_secret.get_secret_value().encode(),
                        message,
                        hashlib.sha256,
                    ).hexdigest()
                    if bad_first and copy_no == 0:
                        signature = "0" * 64
                    headers = {
                        "X-Sim-Timestamp": timestamp,
                        "X-Sim-Delivery-Id": delivery_id,
                        "X-Sim-Signature": f"v1={signature}",
                        "Content-Type": "application/json",
                    }
                    origin, correlation = operation_context(body["provider_operation_id"]) or (
                        {},
                        new_id("cor"),
                    )
                    headers["X-Correlation-Id"] = correlation
                    if attempt_no == 1:
                        span_context = extract(origin)
                        span_name = "callback.deliver"
                        links = []
                    else:
                        span_context = Context()
                        span_name = "callback.retry"
                        links = link(origin)
                    code: int | None = None
                    detail: str | None = None
                    retry = False
                    try:
                        with tracer().start_as_current_span(
                            span_name,
                            context=span_context,
                            links=links,
                            kind=SpanKind.PRODUCER,
                            attributes={"callback.retry": attempt_no > 1},
                            record_exception=False,
                            set_status_on_exception=False,
                        ):
                            headers.update(current_context())
                            response = await client.post(
                                settings.ledgerflow_callback_url, content=raw, headers=headers
                            )
                        code = response.status_code
                        retry = code >= 500 or code == 429
                        if bad_first and copy_no == 0 and code == 401:
                            retry = False
                            detail = "intentional bad-signature probe"
                        elif bad_first and copy_no == 0:
                            retry = True
                        detail = f"HTTP {code}" if retry else None
                    except httpx.HTTPError as exc:
                        retry, detail = True, type(exc).__name__
                    with SessionLocal.begin() as db:
                        loaded_event = db.get(CallbackEvent, event_id)
                        if not loaded_event or loaded_event.lease_token != lease:
                            break
                        db.add(
                            CallbackDelivery(
                                id=delivery_id,
                                event_id=event_id,
                                attempt_no=attempt_no,
                                status_code=code,
                                error=detail,
                            )
                        )
                        if retry and attempt_no < loaded_event.max_attempts:
                            loaded_event.next_attempt_at = utc_now() + timedelta(
                                seconds=min(
                                    60,
                                    0.25
                                    * (2 ** (attempt_no - 1))
                                    * (0.75 + secrets.randbelow(5001) / 10_000),
                                )
                            )
                            loaded_event.lease_until = None
                            loaded_event.lease_token = None
                            break
                        if bad_first and copy_no == 0:
                            continue
                        refused = retry or (code is not None and 400 <= code < 500)
                        if not refused and copy_no < delivery_copies - 1:
                            continue  # Keep the lease until the last copy is recorded.
                        loaded_event.state = (
                            "failed" if retry else "rejected" if refused else "delivered"
                        )
                        loaded_event.lease_until = None
                        loaded_event.lease_token = None
                        break

            for offset in range(0, len(claimed), 4):
                await asyncio.gather(*(deliver(item) for item in claimed[offset : offset + 4]))
    finally:
        await client.aclose()
