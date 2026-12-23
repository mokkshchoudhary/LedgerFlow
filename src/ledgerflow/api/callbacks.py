import hashlib
import hmac
import re
import time
from datetime import datetime, timedelta
from typing import Annotated

from fastapi import APIRouter, Depends, Header, HTTPException, Request
from pydantic import BaseModel, ConfigDict, Field, StrictInt, ValidationError, field_validator
from sqlalchemy import func, select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.orm import Session
from starlette.concurrency import run_in_threadpool

from ledgerflow.api.deps import session_dep
from ledgerflow.api.schemas import ErrorResponse
from ledgerflow.domain.transitions import (
    apply_provider_fact,
    lock_operation,
    record_investigation,
)
from ledgerflow.ids import new_id
from ledgerflow.persistence.models import (
    CallbackReceipt,
    DeliveryAttempt,
    Operation,
)

router = APIRouter(prefix="/internal/processor", tags=["processor callbacks"])


class CallbackBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    schema_version: StrictInt = Field(ge=1, le=1)
    event_id: str = Field(pattern=r"^evt_[A-Za-z0-9_-]{1,36}$")
    type: str = Field(pattern=r"^operation\.(processing|succeeded|failed)$")
    merchant_id: str = Field(pattern=r"^mer_[A-Za-z0-9_-]{1,36}$")
    operation_reference: str = Field(pattern=r"^(cap|ref|pay)_[A-Za-z0-9_-]{1,58}$")
    kind: str = Field(pattern=r"^(capture|refund|payout)$")
    amount_minor: StrictInt = Field(gt=0, le=10_000_000_000)
    currency: str = Field(pattern="^GBP$")
    provider_operation_id: str = Field(min_length=1, max_length=80)
    failure_code: str | None = Field(default=None, max_length=80)
    effective_at: datetime
    occurred_at: datetime

    @field_validator("effective_at", "occurred_at")
    @classmethod
    def require_utc_timestamp(cls, value: datetime) -> datetime:
        if value.tzinfo is None or value.utcoffset() != timedelta(0):
            raise ValueError("timestamp_must_be_utc")
        return value


@router.post(
    "/callbacks",
    status_code=202,
    response_model=dict[str, str],
    operation_id="receiveProcessorCallback",
    responses={
        401: {"model": ErrorResponse},
        413: {"model": ErrorResponse},
        422: {"model": ErrorResponse},
        500: {"model": ErrorResponse},
        503: {"model": ErrorResponse},
    },
)
# ruff: noqa: B008
async def receive_callback(
    request: Request,
    x_sim_timestamp: Annotated[str, Header(min_length=1, max_length=16)],
    x_sim_delivery_id: Annotated[str, Header(min_length=1, max_length=80)],
    x_sim_signature: Annotated[str, Header(min_length=1, max_length=67)],
    x_correlation_id: Annotated[str | None, Header(max_length=40)] = None,
    session: Session = Depends(session_dep),
) -> dict[str, str]:
    raw = bytearray()
    async for chunk in request.stream():
        raw.extend(chunk)
        if len(raw) > 16_384:
            raise HTTPException(413, "callback_too_large")
    correlation_id = x_correlation_id or new_id("cor")
    settings = request.app.state.settings
    return await run_in_threadpool(
        _handle_callback,
        bytes(raw),
        x_sim_timestamp,
        x_sim_delivery_id,
        x_sim_signature,
        correlation_id,
        session,
        settings,
    )


def _handle_callback(
    raw: bytes,
    x_sim_timestamp: str,
    x_sim_delivery_id: str,
    x_sim_signature: str,
    correlation_id: str,
    session: Session,
    settings,
) -> dict[str, str]:
    try:
        timestamp_bytes = x_sim_timestamp.encode("ascii")
        signature_bytes = x_sim_signature.encode("ascii")
        delivery_bytes = x_sim_delivery_id.encode("ascii")
        correlation_id.encode("ascii")
    except UnicodeEncodeError:
        _save_rejected_receipt(session, x_sim_delivery_id, "invalid_header_encoding")
        raise HTTPException(401, "invalid_callback_signature") from None
    if not re.fullmatch(rb"[0-9]{1,16}", timestamp_bytes):
        _save_rejected_receipt(session, x_sim_delivery_id, "invalid_timestamp")
        raise HTTPException(401, "invalid_callback_signature")
    if not re.fullmatch(rb"[A-Za-z0-9_-]{1,80}", delivery_bytes):
        _save_rejected_receipt(session, x_sim_delivery_id, "invalid_delivery_id")
        raise HTTPException(401, "invalid_callback_signature")
    if not re.fullmatch(rb"cor_[A-Za-z0-9_-]{1,36}", correlation_id.encode("ascii")):
        correlation_id = new_id("cor")
    try:
        timestamp = int(timestamp_bytes)
    except ValueError:
        _save_rejected_receipt(session, x_sim_delivery_id, "invalid_timestamp")
        raise HTTPException(401, "invalid_callback_signature") from None
    if abs(int(time.time()) - timestamp) > 300:
        _save_rejected_receipt(session, x_sim_delivery_id, "expired_timestamp")
        raise HTTPException(401, "expired_callback_timestamp")
    if not signature_bytes.startswith(b"v1=") or not re.fullmatch(
        rb"v1=[0-9a-fA-F]{64}", signature_bytes
    ):
        _save_rejected_receipt(session, x_sim_delivery_id, "invalid_signature_format")
        raise HTTPException(401, "invalid_callback_signature")
    signed = signature_bytes[3:]
    expected = hmac.new(
        settings.secret("callback_signing_secret").encode(),
        timestamp_bytes + b"." + raw,
        hashlib.sha256,
    ).hexdigest()
    if not hmac.compare_digest(expected.encode("ascii"), signed.lower()):
        _save_rejected_receipt(session, x_sim_delivery_id, "invalid_signature")
        raise HTTPException(401, "invalid_callback_signature")
    try:
        body = CallbackBody.model_validate_json(raw)
    except ValidationError:
        _save_rejected_receipt(session, x_sim_delivery_id, "invalid_body")
        raise HTTPException(422, "invalid_callback_body") from None
    operation_id = session.scalar(
        select(Operation.id).where(Operation.provider_reference == body.operation_reference)
    )
    op = lock_operation(session, operation_id) if operation_id else None
    result = "accepted"
    if op is None:
        result = "identity_mismatch"
    else:
        mismatch = (
            op.merchant_id != body.merchant_id
            or op.kind != body.kind
            or op.amount_minor != body.amount_minor
            or op.currency != body.currency
            or (
                op.provider_operation_id is not None
                and op.provider_operation_id != body.provider_operation_id
            )
        )
        if mismatch:
            record_investigation(
                session,
                op,
                "provider_identity_mismatch",
                {"source": "callback"},
            )
            result = "identity_mismatch"
        else:
            event_status = body.type.removeprefix("operation.")
            result = apply_provider_fact(
                session,
                operation_id=op.id,
                status=event_status,
                failure_code=body.failure_code,
                effective_at=body.effective_at.isoformat(),
                provider_operation_id=body.provider_operation_id,
                occurred_at=body.occurred_at.isoformat(),
                merchant_id=body.merchant_id,
                kind=body.kind,
                amount_minor=body.amount_minor,
                currency=body.currency,
                correlation_id=correlation_id,
            )
    inserted = session.execute(
        insert(CallbackReceipt)
        .values(
            id=new_id("cb"),
            event_id=body.event_id,
            delivery_id=x_sim_delivery_id,
            operation_id=op.id if op else None,
            merchant_id=op.merchant_id if op else None,
            organisation_id=op.organisation_id if op else None,
            result=result,
            receipt_metadata={"kind": body.kind, "signature_valid": True},
        )
        .on_conflict_do_nothing(index_elements=["delivery_id"])
        .returning(CallbackReceipt.id)
    ).scalar_one_or_none()
    if inserted and op is not None:
        count = (
            session.scalar(
                select(func.coalesce(func.max(DeliveryAttempt.attempt_no), 0)).where(
                    DeliveryAttempt.operation_id == op.id,
                    DeliveryAttempt.channel == "callback",
                )
            )
            or 0
        )
        session.add(
            DeliveryAttempt(
                id=new_id("att"),
                operation_id=op.id,
                merchant_id=op.merchant_id,
                organisation_id=op.organisation_id,
                channel="callback",
                attempt_no=int(count) + 1,
                outcome=result,
                http_status=202,
                details={"event_id": body.event_id, "delivery_id": x_sim_delivery_id},
            )
        )
    if result == "identity_mismatch":
        session.commit()
        raise HTTPException(422, "callback_operation_mismatch")
    session.commit()
    return {"status": result}


def _save_rejected_receipt(session: Session, delivery_id: str, reason: str) -> None:
    safe_id = hashlib.sha256(delivery_id.encode("utf-8", errors="replace")).hexdigest()[:40]
    session.execute(
        insert(CallbackReceipt)
        .values(
            id=new_id("cb"),
            event_id="unverified",
            delivery_id=f"reject_{safe_id}",
            operation_id=None,
            result="rejected",
            receipt_metadata={"reason": reason},
        )
        .on_conflict_do_nothing(index_elements=["delivery_id"])
    )
    session.commit()
