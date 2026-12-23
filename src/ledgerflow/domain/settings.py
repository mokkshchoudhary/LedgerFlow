"""Membership, API key and audit queries and commands for the operator console."""

import secrets
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from ledgerflow.auth.keys import issue_key
from ledgerflow.auth.users import password_hash
from ledgerflow.domain.payments import DomainConflict
from ledgerflow.ids import new_id
from ledgerflow.persistence.models import ApiKey, AuditEvent, Membership, Merchant, User

ALLOWED_KEY_SCOPES = frozenset({"read", "payments.create", "refunds.request", "payouts.request"})


def _audit(
    session: Session,
    *,
    merchant: Merchant,
    actor_id: str,
    correlation_id: str,
    action: str,
    object_type: str,
    object_id: str,
    details: dict[str, Any] | None = None,
    reason: str | None = None,
) -> None:
    session.add(
        AuditEvent(
            id=new_id("aud"),
            organisation_id=merchant.organisation_id,
            merchant_id=merchant.id,
            actor_type="user",
            actor_id=actor_id,
            action=action,
            reason=reason,
            object_type=object_type,
            object_id=object_id,
            correlation_id=correlation_id,
            details=details or {},
        )
    )


def lock_owner_rows(session: Session, merchant_id: str) -> list[Membership]:
    """Serialize owner changes in a deterministic order before inspecting the set."""
    return list(
        session.scalars(
            select(Membership)
            .where(
                Membership.merchant_id == merchant_id,
                Membership.role == "owner",
                Membership.revoked_at.is_(None),
            )
            .order_by(Membership.id)
            .with_for_update()
            .execution_options(populate_existing=True)
        ).all()
    )


def list_members(session: Session, merchant_id: str, limit: int, cursor: str | None):
    from sqlalchemy import and_, or_

    from ledgerflow.api.pagination import decode_bound_cursor, encode_bound_cursor

    filters: dict[str, object] = {"merchant_id": merchant_id, "active": True, "order": "username"}
    stmt = (
        select(Membership, User)
        .join(User, User.id == Membership.user_id)
        .where(Membership.merchant_id == merchant_id, Membership.revoked_at.is_(None))
    )
    if cursor:
        username, user_id = decode_bound_cursor(cursor, filters)
        stmt = stmt.where(
            or_(User.username > username, and_(User.username == username, User.id > user_id))
        )
    selected = session.execute(stmt.order_by(User.username, User.id).limit(limit + 1)).all()
    has_more = len(selected) > limit
    rows = selected[:limit]
    next_cursor = (
        encode_bound_cursor(rows[-1][1].username, rows[-1][1].id, filters)
        if has_more and rows
        else None
    )
    return [
        {
            "user_id": user.id,
            "username": user.username,
            "role": membership.role,
            "created_at": membership.created_at,
        }
        for membership, user in rows
    ], next_cursor


def add_member(
    session: Session,
    *,
    merchant_id: str,
    username: str,
    role: str,
    actor_id: str,
    correlation_id: str,
) -> dict[str, Any]:
    lock_owner_rows(session, merchant_id)
    merchant = session.get(Merchant, merchant_id)
    if merchant is None:
        raise LookupError("not_found")
    user = session.scalar(select(User).where(User.username == username))
    initial_password = None
    if user is None:
        initial_password = secrets.token_urlsafe(18)
        user = User(
            id=new_id("usr"), username=username, password_hash=password_hash(initial_password)
        )
        session.add(user)
        session.flush()
    membership = session.scalar(
        select(Membership)
        .where(Membership.user_id == user.id, Membership.merchant_id == merchant_id)
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    if membership is not None and membership.revoked_at is None:
        raise DomainConflict("membership_exists")
    if membership is None:
        membership = Membership(
            id=new_id("mem"),
            user_id=user.id,
            merchant_id=merchant_id,
            organisation_id=merchant.organisation_id,
            role=role,
        )
        session.add(membership)
    else:
        membership.role = role
        membership.revoked_at = None
    session.flush()
    _audit(
        session,
        merchant=merchant,
        actor_id=actor_id,
        correlation_id=correlation_id,
        action="membership.added",
        object_type="membership",
        object_id=membership.id,
        details={"user_id": user.id, "role": role},
    )
    return {
        "user_id": user.id,
        "username": user.username,
        "role": membership.role,
        "created_at": membership.created_at,
        "initial_password": initial_password,
    }


def change_member(
    session: Session,
    *,
    merchant_id: str,
    user_id: str,
    role: str,
    actor_id: str,
    correlation_id: str,
) -> dict[str, Any]:
    owners = lock_owner_rows(session, merchant_id)
    membership = session.scalar(
        select(Membership)
        .where(
            Membership.user_id == user_id,
            Membership.merchant_id == merchant_id,
            Membership.revoked_at.is_(None),
        )
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    if membership is None:
        raise LookupError("not_found")
    if membership.role == "owner" and role != "owner" and len(owners) <= 1:
        raise DomainConflict("last_owner_required")
    user = session.get(User, user_id)
    merchant = session.get(Merchant, merchant_id)
    if user is None or merchant is None:
        raise LookupError("not_found")
    membership.role = role
    _audit(
        session,
        merchant=merchant,
        actor_id=actor_id,
        correlation_id=correlation_id,
        action="membership.changed",
        object_type="membership",
        object_id=membership.id,
        details={"user_id": user.id, "role": role},
    )
    session.flush()
    return {
        "user_id": user.id,
        "username": user.username,
        "role": role,
        "created_at": membership.created_at,
    }


def remove_member(
    session: Session,
    *,
    merchant_id: str,
    user_id: str,
    actor_id: str,
    correlation_id: str,
) -> dict[str, str]:
    owners = lock_owner_rows(session, merchant_id)
    membership = session.scalar(
        select(Membership)
        .where(
            Membership.user_id == user_id,
            Membership.merchant_id == merchant_id,
            Membership.revoked_at.is_(None),
        )
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    if membership is None:
        raise LookupError("not_found")
    if membership.role == "owner" and len(owners) <= 1:
        raise DomainConflict("last_owner_required")
    merchant = session.get(Merchant, merchant_id)
    if merchant is None:
        raise LookupError("not_found")
    membership.revoked_at = datetime.now(UTC)
    _audit(
        session,
        merchant=merchant,
        actor_id=actor_id,
        correlation_id=correlation_id,
        action="membership.revoked",
        object_type="membership",
        object_id=membership.id,
        details={"user_id": user_id},
    )
    return {"user_id": user_id, "status": "revoked"}


def _key_view(
    session: Session, row: ApiKey, users: dict[str, User] | None = None
) -> dict[str, Any]:
    creator = (
        users.get(row.created_by_user_id)
        if users is not None and row.created_by_user_id
        else session.get(User, row.created_by_user_id)
        if row.created_by_user_id
        else None
    )
    return {
        "id": row.id,
        "label": row.label,
        "prefix": row.prefix,
        "scopes": list(row.scopes),
        "created_at": row.created_at,
        "created_by": {"type": "user", "id": creator.id, "name": creator.username}
        if creator
        else None,
        "revoked_at": row.revoked_at,
    }


def list_api_keys(session: Session, merchant_id: str, limit: int, cursor: str | None):
    from ledgerflow.api.pagination import page_query

    rows, next_cursor = page_query(session, ApiKey, merchant_id, limit, cursor)
    user_ids = [row.created_by_user_id for row in rows if row.created_by_user_id]
    users = (
        {user.id: user for user in session.scalars(select(User).where(User.id.in_(user_ids)))}
        if user_ids
        else {}
    )
    return [_key_view(session, row, users) for row in rows], next_cursor


def create_api_key(
    session: Session,
    *,
    merchant_id: str,
    label: str,
    scopes: list[str],
    actor_id: str,
    correlation_id: str,
    rotate: ApiKey | None = None,
) -> dict[str, Any]:
    if not set(scopes) <= ALLOWED_KEY_SCOPES or len(scopes) != len(set(scopes)):
        raise DomainConflict("key_scope_not_allowed")
    merchant = session.get(Merchant, merchant_id)
    if merchant is None:
        raise LookupError("not_found")
    if rotate is not None:
        rotate.revoked_at = datetime.now(UTC)
        label = rotate.label
        scopes = list(rotate.scopes)
    raw, digest = issue_key()
    prefix = raw[:12]
    row = ApiKey(
        id=new_id("key"),
        organisation_id=merchant.organisation_id,
        merchant_id=merchant_id,
        label=label,
        prefix=prefix,
        key_digest=digest,
        scopes=scopes,
        created_by_user_id=actor_id,
    )
    session.add(row)
    session.flush()
    action = "api_key.rotated" if rotate else "api_key.created"
    _audit(
        session,
        merchant=merchant,
        actor_id=actor_id,
        correlation_id=correlation_id,
        action=action,
        object_type="api_key",
        object_id=row.id,
        details={"label": label, "scopes": scopes},
    )
    return {**_key_view(session, row), "secret": raw}


def revoke_api_key(
    session: Session,
    *,
    merchant_id: str,
    key_id: str,
    actor_id: str,
    correlation_id: str,
) -> dict[str, str]:
    row = session.scalar(
        select(ApiKey)
        .where(ApiKey.id == key_id, ApiKey.merchant_id == merchant_id)
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    if row is None:
        raise LookupError("not_found")
    if row.revoked_at is None:
        row.revoked_at = datetime.now(UTC)
    merchant = session.get(Merchant, merchant_id)
    if merchant is not None:
        _audit(
            session,
            merchant=merchant,
            actor_id=actor_id,
            correlation_id=correlation_id,
            action="api_key.revoked",
            object_type="api_key",
            object_id=row.id,
            details={"label": row.label},
        )
    return {"id": row.id, "status": "revoked"}


def rotate_api_key(
    session: Session,
    *,
    merchant_id: str,
    key_id: str,
    actor_id: str,
    correlation_id: str,
) -> dict[str, Any]:
    old = session.scalar(
        select(ApiKey)
        .where(ApiKey.id == key_id, ApiKey.merchant_id == merchant_id)
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    if old is None:
        raise LookupError("not_found")
    if old.revoked_at is not None:
        raise DomainConflict("api_key_revoked")
    return create_api_key(
        session,
        merchant_id=merchant_id,
        label=old.label,
        scopes=list(old.scopes),
        actor_id=actor_id,
        correlation_id=correlation_id,
        rotate=old,
    )


def _redact(value: Any) -> Any:
    if isinstance(value, dict):
        return {
            str(key): "[redacted]"
            if any(
                secret in str(key).casefold()
                for secret in ("secret", "password", "token", "card", "bank")
            )
            else _redact(item)
            for key, item in value.items()
        }
    if isinstance(value, list):
        return [_redact(item) for item in value]
    return value


def audit_views(session: Session, events: list[AuditEvent]) -> list[dict[str, Any]]:
    user_ids = {event.actor_id for event in events if event.actor_type == "user"}
    key_ids = {event.actor_id for event in events if event.actor_type == "api_key"}
    users = (
        {row.id: row for row in session.scalars(select(User).where(User.id.in_(user_ids)))}
        if user_ids
        else {}
    )
    keys = (
        {row.id: row for row in session.scalars(select(ApiKey).where(ApiKey.id.in_(key_ids)))}
        if key_ids
        else {}
    )
    result = []
    for event in events:
        if event.actor_type == "user":
            user = users.get(event.actor_id)
            actor = {
                "type": "user",
                "id": event.actor_id,
                "name": user.username if user else "Removed user",
            }
        elif event.actor_type == "api_key":
            key = keys.get(event.actor_id)
            actor = {
                "type": "api_key",
                "id": event.actor_id,
                "name": key.label if key else "Revoked key",
            }
        else:
            actor = {"type": "system", "id": event.actor_id, "name": "LedgerFlow"}
        result.append(
            {
                "id": event.id,
                "at": event.created_at,
                "actor": actor,
                "action": event.action,
                "object_type": event.object_type,
                "object_id": event.object_id,
                "reason": event.reason,
                "correlation_id": event.correlation_id,
                "details": _redact(event.details),
            }
        )
    return result
