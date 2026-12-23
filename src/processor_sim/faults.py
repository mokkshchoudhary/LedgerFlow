"""Deterministic, transaction-scoped simulator fault selection."""

from __future__ import annotations

from datetime import UTC, datetime

from sqlalchemy import select
from sqlalchemy.orm import Session

from processor_sim.models import Fault


def utc_now() -> datetime:
    return datetime.now(UTC)


def integer_param(params: dict[str, object], key: str, default: int) -> int:
    value = params.get(key, default)
    return value if isinstance(value, int) and not isinstance(value, bool) else default


def _take_fault(
    db: Session, merchant: str, name: str, *, consume: bool = True, kind: str | None = None
) -> Fault | None:
    now = utc_now()
    stmt = (
        select(Fault)
        .where(
            Fault.merchant_id == merchant,
            Fault.fault == name,
            Fault.expires_at > now,
            Fault.count_remaining > 0,
            *([Fault.params["kind"].astext == kind] if kind is not None else []),
        )
        .order_by(Fault.created_at, Fault.id)
        .with_for_update(skip_locked=True)
    )
    fault = db.scalar(stmt)
    if fault is not None and consume:
        fault.count_remaining -= 1
        db.flush()
    return fault


def _consume_op_faults(db: Session, merchant: str, kind: str) -> tuple[bool, int]:
    decline = _take_fault(db, merchant, "decline", kind=kind)
    if decline:
        return True, 0
    mismatch = _take_fault(db, merchant, "callback_amount_mismatch")
    return False, integer_param(mismatch.params, "amount_delta_minor", 1) if mismatch else 0
