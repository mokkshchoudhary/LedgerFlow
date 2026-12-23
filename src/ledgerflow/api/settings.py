"""Merchant membership, credential and audit routes."""

# ruff: noqa: B008

from datetime import datetime
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from sqlalchemy import and_, or_, select
from sqlalchemy.orm import Session

from ledgerflow.api.deps import body_dependency, body_docs, session_dep
from ledgerflow.api.pagination import decode_bound_cursor, encode_bound_cursor
from ledgerflow.api.schemas import (
    ApiKeyActionResult,
    ApiKeyCreate,
    ApiKeyPage,
    ApiKeyResult,
    AuditPage,
    ErrorResponse,
    MemberChange,
    MemberCreate,
    MemberCreateResult,
    MemberPage,
    MemberRemovalResult,
    Pagination,
)
from ledgerflow.auth.authorization import Actor, actor_dependency
from ledgerflow.domain.settings import (
    add_member,
    audit_views,
    change_member,
    create_api_key,
    list_api_keys,
    list_members,
    remove_member,
    revoke_api_key,
    rotate_api_key,
)
from ledgerflow.persistence.models import ApiKey, AuditEvent, User

router = APIRouter(prefix="/v1/merchants/{merchant_id}", tags=["settings"])
errors: dict[int | str, dict[str, Any]] = {
    401: {"model": ErrorResponse},
    403: {"model": ErrorResponse},
    404: {"model": ErrorResponse},
    409: {"model": ErrorResponse},
    422: {"model": ErrorResponse},
    503: {"model": ErrorResponse},
}


@router.get("/members", response_model=MemberPage, operation_id="listMembers", responses=errors)
def members(
    merchant_id: str,
    pagination: Pagination = Depends(),
    actor: Actor = Depends(actor_dependency("read")),
    session: Session = Depends(session_dep),
):
    del actor
    items, cursor = list_members(session, merchant_id, pagination.limit, pagination.cursor)
    return {"items": items, "next_cursor": cursor}


@router.post(
    "/members",
    status_code=201,
    response_model=MemberCreateResult,
    operation_id="createMember",
    openapi_extra=body_docs(MemberCreate),
    responses=errors,
)
def create_member(
    merchant_id: str,
    request: Request,
    actor: Actor = Depends(actor_dependency("manage_members")),
    body: MemberCreate = Depends(body_dependency(MemberCreate)),
    session: Session = Depends(session_dep),
):
    result = add_member(
        session,
        merchant_id=merchant_id,
        username=body.username,
        role=body.role,
        actor_id=actor.user_id or "",
        correlation_id=request.state.correlation_id,
    )
    session.commit()
    return result


@router.patch(
    "/members/{user_id}",
    response_model=MemberCreateResult,
    operation_id="updateMember",
    openapi_extra=body_docs(MemberChange),
    responses=errors,
)
def update_member(
    merchant_id: str,
    user_id: str,
    request: Request,
    actor: Actor = Depends(actor_dependency("manage_members")),
    body: MemberChange = Depends(body_dependency(MemberChange)),
    session: Session = Depends(session_dep),
):
    result = change_member(
        session,
        merchant_id=merchant_id,
        user_id=user_id,
        role=body.role,
        actor_id=actor.user_id or "",
        correlation_id=request.state.correlation_id,
    )
    session.commit()
    return result


@router.delete(
    "/members/{user_id}",
    response_model=MemberRemovalResult,
    operation_id="removeMember",
    responses=errors,
)
def delete_member(
    merchant_id: str,
    user_id: str,
    request: Request,
    actor: Actor = Depends(actor_dependency("manage_members")),
    session: Session = Depends(session_dep),
):
    result = remove_member(
        session,
        merchant_id=merchant_id,
        user_id=user_id,
        actor_id=actor.user_id or "",
        correlation_id=request.state.correlation_id,
    )
    session.commit()
    return result


@router.get("/api-keys", response_model=ApiKeyPage, operation_id="listApiKeys", responses=errors)
def api_keys(
    merchant_id: str,
    pagination: Pagination = Depends(),
    actor: Actor = Depends(actor_dependency("manage_keys")),
    session: Session = Depends(session_dep),
):
    del actor
    items, cursor = list_api_keys(session, merchant_id, pagination.limit, pagination.cursor)
    return {"items": items, "next_cursor": cursor}


@router.post(
    "/api-keys",
    status_code=201,
    response_model=ApiKeyResult,
    operation_id="createApiKey",
    openapi_extra=body_docs(ApiKeyCreate),
    responses=errors,
)
def create_key(
    merchant_id: str,
    request: Request,
    actor: Actor = Depends(actor_dependency("manage_keys")),
    body: ApiKeyCreate = Depends(body_dependency(ApiKeyCreate)),
    session: Session = Depends(session_dep),
):
    result = create_api_key(
        session,
        merchant_id=merchant_id,
        label=body.label,
        scopes=body.scopes,
        actor_id=actor.user_id or "",
        correlation_id=request.state.correlation_id,
    )
    session.commit()
    return result


@router.post(
    "/api-keys/{key_id}/rotate",
    status_code=201,
    response_model=ApiKeyResult,
    operation_id="rotateApiKey",
    responses=errors,
)
def rotate_key(
    merchant_id: str,
    key_id: str,
    request: Request,
    actor: Actor = Depends(actor_dependency("manage_keys")),
    session: Session = Depends(session_dep),
):
    result = rotate_api_key(
        session,
        merchant_id=merchant_id,
        key_id=key_id,
        actor_id=actor.user_id or "",
        correlation_id=request.state.correlation_id,
    )
    session.commit()
    return result


@router.post(
    "/api-keys/{key_id}/revoke",
    response_model=ApiKeyActionResult,
    operation_id="revokeApiKey",
    responses=errors,
)
def revoke_key(
    merchant_id: str,
    key_id: str,
    request: Request,
    actor: Actor = Depends(actor_dependency("manage_keys")),
    session: Session = Depends(session_dep),
):
    result = revoke_api_key(
        session,
        merchant_id=merchant_id,
        key_id=key_id,
        actor_id=actor.user_id or "",
        correlation_id=request.state.correlation_id,
    )
    session.commit()
    return result


@router.get("/audit", response_model=AuditPage, operation_id="listAudit", responses=errors)
def audit(
    merchant_id: str,
    pagination: Pagination = Depends(),
    actor: str | None = Query(default=None, max_length=120),
    action: str | None = Query(default=None, max_length=100),
    object_id: str | None = Query(default=None, max_length=40),
    from_: datetime | None = Query(default=None, alias="from"),
    to: datetime | None = None,
    viewer: Actor = Depends(actor_dependency("read")),
    session: Session = Depends(session_dep),
):
    del viewer
    stmt = select(AuditEvent).where(AuditEvent.merchant_id == merchant_id)
    if actor:
        stmt = (
            stmt.outerjoin(
                User, and_(AuditEvent.actor_type == "user", AuditEvent.actor_id == User.id)
            )
            .outerjoin(
                ApiKey, and_(AuditEvent.actor_type == "api_key", AuditEvent.actor_id == ApiKey.id)
            )
            .where(or_(AuditEvent.actor_id == actor, User.username == actor, ApiKey.label == actor))
        )
    if action:
        stmt = stmt.where(AuditEvent.action == action)
    if object_id:
        stmt = stmt.where(AuditEvent.object_id == object_id)
    if from_ and from_.tzinfo is None or to and to.tzinfo is None:
        raise HTTPException(422, detail="timestamp_timezone_required")
    if from_:
        stmt = stmt.where(AuditEvent.created_at >= from_)
    if to:
        stmt = stmt.where(AuditEvent.created_at < to)
    if from_ and to and from_ >= to:
        raise HTTPException(422, detail="invalid_period")
    filters: dict[str, object] = {
        "merchant_id": merchant_id,
        "actor": actor or "",
        "action": action or "",
        "object_id": object_id or "",
        "from": from_.isoformat() if from_ else None,
        "to": to.isoformat() if to else None,
    }
    if pagination.cursor:
        value, row_id = decode_bound_cursor(pagination.cursor, filters)
        try:
            before_at = datetime.fromisoformat(value)
        except ValueError:
            raise HTTPException(422, detail="invalid_cursor") from None
        stmt = stmt.where(
            or_(
                AuditEvent.created_at < before_at,
                and_(AuditEvent.created_at == before_at, AuditEvent.id < row_id),
            )
        )
    rows = list(
        session.scalars(
            stmt.order_by(AuditEvent.created_at.desc(), AuditEvent.id.desc()).limit(
                pagination.limit + 1
            )
        ).all()
    )
    has_more = len(rows) > pagination.limit
    selected = rows[: pagination.limit]
    cursor = (
        encode_bound_cursor(selected[-1].created_at.isoformat(), selected[-1].id, filters)
        if has_more and selected
        else None
    )
    return {"items": audit_views(session, selected), "next_cursor": cursor}
