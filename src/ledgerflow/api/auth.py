# ruff: noqa: B008
"""Browser session login endpoints with origin and CSRF protection."""

import hashlib
import secrets
from datetime import UTC, datetime, timedelta

from fastapi import APIRouter, Depends, HTTPException, Request, Response
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import select
from sqlalchemy.orm import Session

from ledgerflow.api.deps import session_dep
from ledgerflow.api.schemas import ErrorResponse, SessionView
from ledgerflow.auth.authorization import ROLE_PERMISSIONS
from ledgerflow.auth.users import (
    LoginRateLimited,
    authenticate_session,
    check_csrf,
    csrf_token_for_session,
    login,
)
from ledgerflow.config import Settings
from ledgerflow.ids import new_id
from ledgerflow.persistence.models import DemoRun, Membership, Merchant, User, UserSession

router = APIRouter(prefix="/v1/auth", tags=["authentication"])

_CONTRACT_PERMISSION = {
    "read": "read",
    "create_payment": "payments.create",
    "request_refund": "refunds.request",
    "request_payout": "payouts.request",
    "approve_payout": "payouts.decide",
    "reject_payout": "payouts.decide",
    "statements.import": "statements.import",
    "investigate": "exceptions.investigate",
    "exceptions.investigate": "exceptions.investigate",
    "resolve_investigation": "exceptions.resolve",
    "exceptions.resolve": "exceptions.resolve",
    "redrive": "deadletters.redrive",
    "manage_members": "members.manage",
    "manage_keys": "keys.manage",
    "manage_demo": "demo.run",
    "demo.run": "demo.run",
}


def _membership_views(session: Session, memberships: list[Membership]) -> list[dict]:
    if not memberships:
        return []
    merchants = {
        merchant.id: merchant
        for merchant in session.scalars(
            select(Merchant).where(Merchant.id.in_([item.merchant_id for item in memberships]))
        )
    }
    result = []
    for membership in memberships:
        permissions = sorted(
            {
                _CONTRACT_PERMISSION[permission]
                for permission in ROLE_PERMISSIONS.get(membership.role, frozenset())
                if permission in _CONTRACT_PERMISSION
            }
        )
        merchant = merchants.get(membership.merchant_id)
        result.append(
            {
                "merchant_id": membership.merchant_id,
                "merchant_name": merchant.name if merchant else "",
                "role": membership.role,
                "permissions": permissions,
                "is_demo_run": bool(merchant.is_demo_run) if merchant else False,
            }
        )
    return result


def _session_view(session, user, memberships, csrf: str, session_kind: str = "standard") -> dict:
    return {
        "user": {"id": user.id, "username": user.username},
        "session_kind": session_kind,
        "csrf_token": csrf,
        "memberships": _membership_views(session, memberships),
    }


class LoginBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    username: str = Field(min_length=1, max_length=120)
    password: str = Field(min_length=1, max_length=1024)


def _origins(request: Request) -> set[str]:
    settings: Settings = request.app.state.settings
    return {x.strip() for x in settings.ledgerflow_allowed_origins.split(",") if x.strip()}


@router.post(
    "/login",
    response_model=SessionView,
    operation_id="loginUser",
    responses={
        401: {"model": ErrorResponse},
        422: {"model": ErrorResponse},
        429: {"model": ErrorResponse},
    },
)
def login_user(
    body: LoginBody, request: Request, response: Response, session: Session = Depends(session_dep)
):
    origin = request.headers.get("origin")
    if origin and origin not in _origins(request):
        raise HTTPException(403, "origin_not_allowed")
    remote = request.client.host if request.client is not None else "unknown"
    forwarded = request.headers.get("x-forwarded-for", "")
    trusted_proxy = request.app.state.settings.ledgerflow_trusted_proxy
    if trusted_proxy and remote == trusted_proxy and forwarded:
        remote = forwarded.split(",", 1)[0].strip() or remote
    try:
        result = login(
            session,
            body.username,
            body.password,
            factory=request.app.state.session_factory,
            client_address=remote,
        )
    except LoginRateLimited as exc:
        raise HTTPException(
            429, "rate_limited", headers={"Retry-After": str(exc.retry_after)}
        ) from None
    if result is None:
        raise HTTPException(401, "unauthorized")
    user, token, csrf, session_row, memberships = result
    response.set_cookie(
        "lf_session",
        token,
        httponly=True,
        samesite="strict",
        secure=request.url.scheme == "https",
        max_age=43200,
        path="/",
    )
    session.commit()
    return _session_view(session, user, memberships, csrf)


@router.get(
    "/me",
    response_model=SessionView,
    operation_id="getCurrentUser",
    responses={401: {"model": ErrorResponse}, 422: {"model": ErrorResponse}},
)
def me(request: Request, session: Session = Depends(session_dep)):
    result = authenticate_session(
        session, request.cookies.get("lf_session"), factory=request.app.state.session_factory
    )
    if result is None:
        raise HTTPException(401, "unauthorized")
    user, row, memberships = result
    if row.session_kind == "showcase":
        published = set(
            session.scalars(select(DemoRun.merchant_id).where(DemoRun.status == "passed")).all()
        )
        memberships = [item for item in memberships if item.merchant_id in published]
    return _session_view(
        session,
        user,
        memberships,
        csrf_token_for_session(request.cookies["lf_session"]),
        row.session_kind,
    )


@router.post(
    "/showcase",
    response_model=SessionView,
    operation_id="startShowcaseSession",
    responses={
        401: {"model": ErrorResponse},
        404: {"model": ErrorResponse},
        422: {"model": ErrorResponse},
    },
)
def start_showcase(request: Request, response: Response, session: Session = Depends(session_dep)):
    """Start a server-enforced read-only session over completed synthetic demo runs."""
    origin = request.headers.get("origin")
    if origin and origin not in _origins(request):
        raise HTTPException(403, "origin_not_allowed")
    current = authenticate_session(
        session, request.cookies.get("lf_session"), factory=request.app.state.session_factory
    )
    if current is not None and current[1].session_kind == "showcase":
        raise HTTPException(403, "showcase_read_only")
    showcase = session.scalar(select(User).where(User.username == "ledgerflow-showcase"))
    if showcase is None:
        raise HTTPException(404, "showcase_not_available")
    memberships = session.scalars(
        select(Membership).where(
            Membership.user_id == showcase.id,
            Membership.revoked_at.is_(None),
            Membership.merchant_id.in_(
                select(DemoRun.merchant_id).where(DemoRun.status == "passed")
            ),
        )
    ).all()
    if not memberships:
        raise HTTPException(404, "showcase_not_available")
    token = secrets.token_urlsafe(32)
    csrf = csrf_token_for_session(token)
    session.add(
        UserSession(
            id=new_id("ses"),
            user_id=showcase.id,
            token_digest=hashlib.sha256(token.encode()).digest(),
            csrf_digest=hashlib.sha256(csrf.encode()).digest(),
            expires_at=datetime.now(UTC) + timedelta(hours=12),
            session_kind="showcase",
        )
    )
    response.set_cookie(
        "lf_session",
        token,
        httponly=True,
        samesite="strict",
        secure=request.url.scheme == "https",
        max_age=43200,
        path="/",
    )
    session.commit()
    return _session_view(session, showcase, memberships, csrf, "showcase")


@router.post(
    "/logout",
    response_model=dict,
    operation_id="logoutUser",
    responses={
        401: {"model": ErrorResponse},
        403: {"model": ErrorResponse},
        422: {"model": ErrorResponse},
    },
)
def logout(request: Request, response: Response, session: Session = Depends(session_dep)):
    origin = request.headers.get("origin")
    if origin and origin not in _origins(request):
        raise HTTPException(403, "origin_not_allowed")
    row = session.scalar(
        select(UserSession)
        .where(
            UserSession.token_digest
            == hashlib.sha256(request.cookies.get("lf_session", "").encode()).digest()
        )
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    csrf = request.headers.get("x-csrf-token")
    if row is None or not check_csrf(row, csrf):
        raise HTTPException(403, "csrf_failed")
    if row.session_kind == "showcase":
        raise HTTPException(403, "showcase_read_only")
    row.revoked_at = datetime.now(UTC)
    session.commit()
    response.delete_cookie("lf_session", path="/", httponly=True, samesite="strict")
    return {"status": "logged_out"}
