# ruff: noqa: B008
"""One actor dependency and the complete merchant route role matrix."""

from collections.abc import Callable
from dataclasses import dataclass

from fastapi import HTTPException, Request
from sqlalchemy import select
from sqlalchemy.orm import Session

from ledgerflow.auth.keys import authenticate
from ledgerflow.auth.users import authenticate_session, check_csrf
from ledgerflow.persistence.models import DemoRun

ROLE_PERMISSIONS: dict[str, frozenset[str]] = {
    "owner": frozenset({"read", "manage_members", "manage_keys", "manage_demo", "redrive"}),
    "operator": frozenset(
        {
            "read",
            "create_payment",
            "request_refund",
            "request_payout",
            "redrive",
            "investigate",
            "statements.import",
            "exceptions.investigate",
            "demo.run",
        }
    ),
    "reviewer": frozenset(
        {
            "read",
            "approve_payout",
            "reject_payout",
            "resolve_investigation",
            "exceptions.resolve",
            "demo.run",
        }
    ),
    "viewer": frozenset({"read"}),
}

KEY_SCOPE_PERMISSIONS = {
    "read": "read",
    "payments.create": "create_payment",
    "refunds.request": "request_refund",
    "payouts.request": "request_payout",
    "payments:read": "read",
    "ledger:read": "read",
    "create_payment": "create_payment",
    "payments:write": "create_payment",
    "request_refund": "request_refund",
    "refunds:write": "request_refund",
    "request_payout": "request_payout",
    "payouts:write": "request_payout",
}
KEY_FORBIDDEN_PERMISSIONS = frozenset(
    {
        "approve_payout",
        "payouts.decide",
        "reject_payout",
        "redrive",
        "manage_members",
        "manage_keys",
        "manage_demo",
        "statements.import",
        "exceptions.investigate",
        "exceptions.resolve",
        "investigate",
        "resolve",
        "demo.run",
    }
)

# Keyed by OpenAPI operationId so the route inventory test catches every merchant route.
ROUTE_PERMISSIONS: dict[str, str] = {
    "createPayment": "create_payment",
    "listPayments": "read",
    "getPayment": "read",
    "getOverview": "read",
    "getOperation": "read",
    "getBalances": "read",
    "listJournals": "read",
    "getJournal": "read",
    "listAccounts": "read",
    "listAccountPostings": "read",
    "getTrialBalance": "read",
    "exportJournals": "read",
    "requestRefund": "request_refund",
    "listRefunds": "read",
    "getRefund": "read",
    "requestPayout": "request_payout",
    "listPayouts": "read",
    "getPayout": "read",
    "approvePayout": "approve_payout",
    "rejectPayout": "reject_payout",
    "getActivity": "read",
    "listMerchantDeadLetters": "read",
    "redriveMerchantDeadLetter": "redrive",
    "listMembers": "read",
    "createMember": "manage_members",
    "updateMember": "manage_members",
    "removeMember": "manage_members",
    "listApiKeys": "manage_keys",
    "createApiKey": "manage_keys",
    "rotateApiKey": "manage_keys",
    "revokeApiKey": "manage_keys",
    "listAudit": "read",
    "merchantEvents": "read",
    "importStatement": "statements.import",
    "getStatementImport": "read",
    "listStatements": "read",
    "getStatement": "read",
    "listStatementLines": "read",
    "compareStatements": "read",
    "createReconciliationRun": "exceptions.investigate",
    "listReconciliationRuns": "read",
    "getReconciliationRun": "read",
    "listReconciliationMatches": "read",
    "exportReconciliationRun": "read",
    "listReconciliationExceptions": "read",
    "getReconciliationException": "read",
    "assignReconciliationException": "exceptions.investigate",
    "noteReconciliationException": "exceptions.investigate",
    "resolveReconciliationException": "exceptions.resolve",
}


@dataclass(frozen=True)
class Actor:
    actor_type: str
    merchant_id: str
    organisation_id: str
    permissions: frozenset[str]
    user_id: str | None = None
    key_id: str | None = None
    role: str | None = None
    session_id: str | None = None
    session_kind: str = "standard"


def _allowed_origin(request: Request) -> None:
    origin = request.headers.get("origin")
    allowed = {
        item.strip()
        for item in request.app.state.settings.ledgerflow_allowed_origins.split(",")
        if item.strip()
    }
    if origin and origin not in allowed:
        raise HTTPException(403, detail="origin_not_allowed")


def require_actor(
    request: Request,
    session: Session,
    merchant_id: str,
    permission: str,
) -> Actor:
    authorization = request.headers.get("authorization")
    cookie = request.cookies.get("lf_session")
    if authorization and cookie:
        raise HTTPException(400, detail="ambiguous_credentials")
    if not authorization and not cookie:
        raise HTTPException(401, detail="unauthorized")
    if authorization:
        if not authorization.startswith("Bearer "):
            raise HTTPException(401, detail="unauthorized")
        principal = authenticate(session, authorization[7:])
        if principal is None:
            raise HTTPException(401, detail="unauthorized")
        if principal.merchant_id != merchant_id:
            raise HTTPException(404, detail="not_found")
        mapped = frozenset(
            KEY_SCOPE_PERMISSIONS[scope]
            for scope in principal.scopes
            if scope in KEY_SCOPE_PERMISSIONS
        )
        if permission in KEY_FORBIDDEN_PERMISSIONS or permission not in mapped:
            raise HTTPException(403, detail="forbidden")
        return Actor(
            actor_type="api_key",
            merchant_id=principal.merchant_id,
            organisation_id=principal.organisation_id,
            permissions=mapped,
            key_id=principal.key_id,
        )

    _allowed_origin(request)
    authenticated = authenticate_session(
        session,
        cookie,
        factory=request.app.state.session_factory,
    )
    if authenticated is None:
        raise HTTPException(401, detail="unauthorized")
    user, session_row, memberships = authenticated
    if session_row.session_kind == "showcase":
        published = set(
            session.scalars(select(DemoRun.merchant_id).where(DemoRun.status == "passed")).all()
        )
        memberships = [item for item in memberships if item.merchant_id in published]
    if session_row.session_kind == "showcase" and request.method.upper() not in {
        "GET",
        "HEAD",
        "OPTIONS",
    }:
        raise HTTPException(403, detail="showcase_read_only")
    membership = next((row for row in memberships if row.merchant_id == merchant_id), None)
    if membership is None:
        raise HTTPException(404, detail="not_found")
    permissions = ROLE_PERMISSIONS.get(membership.role, frozenset())
    if permission not in permissions:
        raise HTTPException(403, detail="forbidden")
    if request.method.upper() not in {"GET", "HEAD", "OPTIONS"} and not check_csrf(
        session_row, request.headers.get("x-csrf-token")
    ):
        raise HTTPException(403, detail="csrf_failed")
    return Actor(
        actor_type="user",
        merchant_id=merchant_id,
        organisation_id=membership.organisation_id,
        permissions=permissions,
        user_id=user.id,
        role=membership.role,
        session_id=session_row.id,
        session_kind=session_row.session_kind,
    )


def actor_dependency(permission: str) -> Callable:
    def dependency(
        request: Request,
        merchant_id: str,
    ) -> Actor:
        with request.app.state.session_factory() as session:
            actor = require_actor(request, session, merchant_id, permission)
        request.state.actor = actor
        return actor

    dependency.__name__ = f"require_{permission}"
    return dependency


def human_actor(request: Request, session: Session, merchant_id: str, action: str) -> Actor:
    """Compatibility helper for direct service routes; all HTTP routes use actor_dependency."""
    permission = {
        "read": "read",
        "approve": "approve_payout",
        "reject": "reject_payout",
        "redrive": "redrive",
    }.get(action, action)
    actor = require_actor(request, session, merchant_id, permission)
    if actor.actor_type != "user":
        raise HTTPException(403, detail="human_actor_required")
    return actor
