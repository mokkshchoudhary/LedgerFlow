import base64
import hashlib
import json
from datetime import UTC, datetime

from fastapi import HTTPException
from sqlalchemy import and_, or_, select
from sqlalchemy.orm import Session


def encode_cursor(created_at: datetime, row_id: str) -> str:
    value = f"{created_at.astimezone(UTC).isoformat()}|{row_id}"
    return base64.urlsafe_b64encode(value.encode()).decode().rstrip("=")


def decode_cursor(cursor: str) -> tuple[datetime, str]:
    try:
        raw = base64.urlsafe_b64decode(cursor + "=" * (-len(cursor) % 4)).decode()
        timestamp, row_id = raw.rsplit("|", 1)
        created_at = datetime.fromisoformat(timestamp)
        if created_at.tzinfo is None or not row_id or len(row_id) > 40:
            raise ValueError
        return created_at, row_id
    except (ValueError, UnicodeDecodeError):
        raise HTTPException(status_code=422, detail="invalid_cursor") from None


def page_query(session: Session, model, merchant_id: str, limit: int, cursor: str | None):
    stmt = select(model).where(model.merchant_id == merchant_id)
    if cursor:
        created_at, row_id = decode_cursor(cursor)
        stmt = stmt.where(
            or_(
                model.created_at < created_at,
                and_(model.created_at == created_at, model.id < row_id),
            )
        )
    rows = session.scalars(
        stmt.order_by(model.created_at.desc(), model.id.desc()).limit(limit + 1)
    ).all()
    has_more = len(rows) > limit
    selected = rows[:limit]
    next_cursor = (
        encode_cursor(selected[-1].created_at, selected[-1].id) if has_more and selected else None
    )
    return selected, next_cursor


def encode_bound_cursor(value: str, row_id: str, filters: dict[str, object]) -> str:
    fingerprint = hashlib.sha256(
        json.dumps(filters, sort_keys=True, separators=(",", ":")).encode()
    ).hexdigest()
    payload = json.dumps(
        {"v": 1, "value": value, "id": row_id, "filters": fingerprint},
        sort_keys=True,
        separators=(",", ":"),
    ).encode()
    return base64.urlsafe_b64encode(payload).decode().rstrip("=")


def decode_bound_cursor(cursor: str, filters: dict[str, object]) -> tuple[str, str]:
    try:
        payload = json.loads(base64.urlsafe_b64decode(cursor + "=" * (-len(cursor) % 4)).decode())
        fingerprint = hashlib.sha256(
            json.dumps(filters, sort_keys=True, separators=(",", ":")).encode()
        ).hexdigest()
        if (
            payload.get("v") != 1
            or payload.get("filters") != fingerprint
            or not isinstance(payload.get("value"), str)
            or not isinstance(payload.get("id"), str)
            or len(payload["id"]) > 40
        ):
            raise ValueError
        return payload["value"], payload["id"]
    except (ValueError, UnicodeDecodeError, json.JSONDecodeError, TypeError):
        raise HTTPException(status_code=422, detail="invalid_cursor") from None
