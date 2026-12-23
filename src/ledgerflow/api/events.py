# ruff: noqa: B008
"""Authenticated database-backed server-sent event stream."""

import asyncio
import json
import time
from datetime import UTC, datetime, timedelta

from fastapi import APIRouter, Depends, Header, HTTPException, Request
from fastapi.responses import StreamingResponse
from sqlalchemy import func, select
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session
from starlette.concurrency import run_in_threadpool

from ledgerflow.api.deps import session_dep
from ledgerflow.auth.authorization import Actor, actor_dependency
from ledgerflow.persistence.models import AuditEvent, Membership, User, UserSession

POLL_SECONDS = 1.0
BATCH = 200
# created_at is the start of the writing transaction, so a slow one commits behind newer events.
OVERLAP = timedelta(seconds=15)

router = APIRouter(prefix="/v1/merchants/{merchant_id}", tags=["live updates"])


def _read_since(
    session: Session, merchant_id: str, since: datetime, sent: dict[str, datetime]
) -> list[AuditEvent]:
    return list(
        session.scalars(
            select(AuditEvent)
            .where(
                AuditEvent.merchant_id == merchant_id,
                AuditEvent.created_at >= since,
                AuditEvent.id.not_in(list(sent)),
            )
            .order_by(AuditEvent.created_at, AuditEvent.id)
            .limit(BATCH)
        ).all()
    )


def _stream_state(session: Session, session_id: str, user_id: str, merchant_id: str) -> str | None:
    now = datetime.now(UTC)
    row = session.scalar(
        select(UserSession).where(UserSession.id == session_id, UserSession.user_id == user_id)
    )
    if (
        row is None
        or row.revoked_at is not None
        or row.expires_at <= now
        or row.last_seen_at <= now - timedelta(minutes=30)
    ):
        return "session"
    user = session.get(User, user_id)
    if user is None or user.disabled_at is not None:
        return "session"
    membership = session.scalar(
        select(Membership.id).where(
            Membership.user_id == user_id,
            Membership.merchant_id == merchant_id,
            Membership.revoked_at.is_(None),
        )
    )
    return None if membership else "membership"


def _sse(event: str, data: dict, event_id: str | None = None) -> str:
    prefix = f"id: {event_id}\n" if event_id else ""
    return prefix + f"event: {event}\ndata: {json.dumps(data, separators=(',', ':'))}\n\n"


@router.get(
    "/events",
    response_class=StreamingResponse,
    operation_id="merchantEvents",
    responses={
        200: {
            "description": "Authenticated change notifications.",
            "content": {"text/event-stream": {"schema": {"type": "string"}}},
        },
        401: {"description": "Unauthenticated"},
        403: {"description": "Forbidden"},
        404: {"description": "Not found"},
        422: {"description": "Invalid event cursor"},
    },
)
def merchant_events(
    merchant_id: str,
    request: Request,
    actor: Actor = Depends(actor_dependency("read")),
    session: Session = Depends(session_dep),
    last_event_id: str | None = Header(default=None, alias="Last-Event-ID", max_length=40),
):
    # A new stream starts at now, because the screen has just read its data.
    sent: dict[str, datetime] = {}
    if last_event_id:
        position = session.scalar(
            select(AuditEvent.created_at).where(
                AuditEvent.id == last_event_id, AuditEvent.merchant_id == merchant_id
            )
        )
        if position is None:
            raise HTTPException(422, detail="invalid_cursor")
        sent[last_event_id] = position
    else:
        position = session.execute(select(func.now())).scalar_one()
    # The request's transaction must not stay open for the lifetime of the stream.
    session.close()
    gate = request.app.state.event_stream_gate
    settings = request.app.state.settings
    factory = request.app.state.session_factory
    session_id = actor.session_id or ""
    user_id = actor.user_id or ""

    def poll(since: datetime) -> tuple[str | None, list[AuditEvent]]:
        with factory() as reader:
            reason = _stream_state(reader, session_id, user_id, merchant_id)
            return reason, [] if reason else _read_since(reader, merchant_id, since, sent)

    async def events():
        # Taken here, not in the route: this never runs for a client that has already left.
        if not gate.acquire(blocking=False):
            yield _sse("closed", {"reason": "capacity"})
            return
        since = position - OVERLAP
        opened = written = time.monotonic()
        try:
            yield ": connected\n\n"
            while True:
                try:
                    reason, rows = await run_in_threadpool(poll, since)
                except SQLAlchemyError:
                    return  # The browser reconnects, and polls until it can.
                if reason:
                    yield _sse("closed", {"reason": reason})
                    return
                for row in rows:
                    sent[row.id] = row.created_at
                    yield _sse(
                        "change",
                        {
                            "type": row.action,
                            "object_type": row.object_type,
                            "object_id": row.object_id,
                            "at": row.created_at.astimezone(UTC).isoformat().replace("+00:00", "Z"),
                        },
                        row.id,
                    )
                now = time.monotonic()
                if rows:
                    written = now
                    if len(rows) < BATCH:
                        since = max(since, rows[-1].created_at - OVERLAP)
                        for key in [key for key, at in sent.items() if at < since]:
                            del sent[key]
                elif now - written >= settings.event_stream_heartbeat_seconds:
                    written = now
                    yield ": heartbeat\n\n"
                remaining = settings.event_stream_max_seconds - (now - opened)
                if remaining <= 0:
                    yield _sse("closed", {"reason": "duration"})
                    return
                if len(rows) < BATCH:
                    await asyncio.sleep(min(POLL_SECONDS, remaining))
        finally:
            gate.release()

    return StreamingResponse(
        events(),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )
