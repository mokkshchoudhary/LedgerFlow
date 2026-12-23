"""Required Milestone 3 concurrency, persistence, identity and recovery checks."""

from __future__ import annotations

import hashlib
import json
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from threading import Barrier, Event
from types import SimpleNamespace

import httpx
import pytest
from fastapi.testclient import TestClient
from hypothesis import HealthCheck, given
from hypothesis import settings as hypothesis_settings
from hypothesis import strategies as st
from sqlalchemy import func, select, text
from sqlalchemy.exc import DBAPIError, IntegrityError

from ledgerflow.api.app import create_app
from ledgerflow.auth.authorization import (
    KEY_FORBIDDEN_PERMISSIONS,
    KEY_SCOPE_PERMISSIONS,
    ROLE_PERMISSIONS,
    ROUTE_PERMISSIONS,
)
from ledgerflow.auth.keys import issue_key
from ledgerflow.auth.users import password_hash
from ledgerflow.domain.financial import (
    account_balance,
    active_reserved,
    decide_payout,
    request_payout,
    request_refund,
)
from ledgerflow.domain.payments import DomainConflict, submit_payment
from ledgerflow.domain.transitions import apply_provider_fact
from ledgerflow.ids import new_id
from ledgerflow.persistence.models import (
    Account,
    ApiKey,
    AuditEvent,
    DeliveryAttempt,
    InboxEvent,
    Investigation,
    Journal,
    Membership,
    Merchant,
    Operation,
    Organisation,
    OutboxEvent,
    Payment,
    Payout,
    Posting,
    Refund,
    Reservation,
    User,
    UserSession,
)

pytestmark = pytest.mark.integration


def _user(db, username: str, role: str = "operator") -> str:
    user_id = new_id("usr")
    with db["factory"].begin() as session:
        session.add(
            User(id=user_id, username=username, password_hash=password_hash("demo-password-123"))
        )
        session.flush()
        session.add(
            Membership(
                id=new_id("mem"),
                user_id=user_id,
                merchant_id=db["merchant"],
                organisation_id=db["org"],
                role=role,
            )
        )
    return user_id


def _login(
    client: TestClient, username: str = "operator", password: str = "demo-password-123"
) -> dict[str, str]:
    response = client.post("/v1/auth/login", json={"username": username, "password": password})
    assert response.status_code == 200, response.text
    return {"X-CSRF-Token": response.json()["csrf_token"]}


def _capture(
    db, order: str = "M3-CAPTURE", gross: int = 12500, *, success: bool = True
) -> tuple[str, str]:
    with db["factory"].begin() as session:
        _, response = submit_payment(
            session,
            merchant_id=db["merchant"],
            idempotency_key=f"capture-{order}",
            order_reference=order,
            amount_minor=gross,
            currency="GBP",
            payment_method="sim_success" if success else "sim_decline",
            correlation_id="cor_m3_required_capture",
        )
        operation_id = response["operation_id"]
        payment_id = response["payment_id"]
    with db["factory"].begin() as session:
        apply_provider_fact(
            session,
            operation_id=operation_id,
            status="succeeded" if success else "failed",
            correlation_id="cor_m3_required_capture",
        )
    return payment_id, operation_id


def _request_refund(db, payment_id: str, amount: int, key: str):
    with db["factory"].begin() as session:
        return request_refund(
            session,
            merchant_id=db["merchant"],
            payment_id=payment_id,
            amount_minor=amount,
            idempotency_key=key,
            correlation_id="cor_m3_required_refund",
            actor_id=None,
        )


def _request_payout(
    db, amount: int, key: str, requester: str | None = None, key_id: str | None = None
):
    with db["factory"].begin() as session:
        return request_payout(
            session,
            merchant_id=db["merchant"],
            amount_minor=amount,
            idempotency_key=key,
            correlation_id="cor_m3_required_payout",
            actor_id=requester,
            key_id=key_id,
        )


def _decide(db, payout_id: str, reviewer_id: str, approve: bool, key: str):
    with db["factory"].begin() as session:
        return decide_payout(
            session,
            merchant_id=db["merchant"],
            payout_id=payout_id,
            reviewer_id=reviewer_id,
            approve=approve,
            reason=None if approve else "reviewed and declined",
            correlation_id="cor_m3_required_decision",
            idempotency_key=key,
        )


def _run_race(count: int, action):
    barrier = Barrier(count)

    def run(index: int):
        barrier.wait(timeout=10)
        return action(index)

    with ThreadPoolExecutor(max_workers=count) as pool:
        return list(pool.map(run, range(count)))


def _service_result(fn):
    try:
        return ("ok", fn())
    except DomainConflict as exc:
        return ("conflict", exc)


def test_two_concurrent_refunds_only_one_reserves(db):
    payment_id, _ = _capture(db, "RACE-REFUND")

    def action(index):
        return _service_result(
            lambda: _request_refund(db, payment_id, 7000, f"refund-race-{index}")
        )

    results = _run_race(2, action)
    assert [kind for kind, _ in results].count("ok") == 1
    assert [kind for kind, _ in results].count("conflict") == 1
    with db["factory"]() as session:
        assert session.scalar(select(func.count()).select_from(Refund)) == 1
        assert active_reserved(session, db["merchant"]) == 7000


def test_refund_races_payout_for_same_funds(db):
    payment_id, _ = _capture(db, "RACE-REFUND-PAYOUT")

    def action(index):
        if index == 0:
            return _service_result(lambda: _request_refund(db, payment_id, 7000, "race-refund"))
        return _service_result(lambda: _request_payout(db, 12250, "race-payout"))

    results = _run_race(2, action)
    assert [kind for kind, _ in results].count("ok") == 1
    with db["factory"]() as session:
        available = account_balance(session, db["merchant"], "merchant_payable") - active_reserved(
            session, db["merchant"]
        )
        assert available >= 0
        assert (
            session.scalar(select(func.count()).select_from(Refund))
            + session.scalar(select(func.count()).select_from(Payout))
            == 1
        )


def test_available_never_negative_under_random_concurrency(db):
    for index in range(8):
        _capture(db, f"RANDOM-RACE-{index}", 12500)

    def action(index):
        amount = 1000 + (index * 977) % 14000
        return _service_result(lambda: _request_payout(db, amount, f"random-payout-{index}"))

    _run_race(16, action)
    with db["factory"]() as session:
        payable = account_balance(session, db["merchant"], "merchant_payable")
        assert payable - active_reserved(session, db["merchant"]) >= 0


def test_concurrent_double_reject_releases_once(db):
    _capture(db, "DOUBLE-REJECT")
    requester = _user(db, "double-reject-requester")
    reviewer = _user(db, "double-reject-reviewer", "reviewer")
    payout_id = _request_payout(db, 7000, "double-reject-request", requester)["payout_id"]

    def action(index):
        return _service_result(lambda: _decide(db, payout_id, reviewer, False, f"reject-{index}"))

    results = _run_race(2, action)
    assert [kind for kind, _ in results].count("ok") == 1
    with db["factory"]() as session:
        payout = session.get(Payout, payout_id)
        reservation = session.scalar(select(Reservation).where(Reservation.payout_id == payout_id))
        assert payout is not None and payout.status == "rejected"
        assert reservation is not None and reservation.status == "released"
        assert active_reserved(session, db["merchant"]) == 0


def test_reject_races_approve_one_decision_wins(db):
    _capture(db, "REJECT-APPROVE")
    requester = _user(db, "reject-approve-requester")
    reviewer = _user(db, "reject-approve-reviewer", "reviewer")
    payout_id = _request_payout(db, 6000, "reject-approve-request", requester)["payout_id"]

    def action(index):
        if index == 0:
            return _service_result(lambda: _decide(db, payout_id, reviewer, False, "race-reject"))
        return _service_result(lambda: _decide(db, payout_id, reviewer, True, "race-approve"))

    results = _run_race(2, action)
    assert [kind for kind, _ in results].count("ok") == 1
    with db["factory"]() as session:
        payout = session.get(Payout, payout_id)
        assert payout is not None and payout.status in {"rejected", "accepted"}
        assert session.scalar(
            select(func.count()).select_from(Operation).where(Operation.payout_id == payout_id)
        ) == (1 if payout.status == "accepted" else 0)


def test_concurrent_double_approve_creates_one_operation(db):
    _capture(db, "DOUBLE-APPROVE")
    requester = _user(db, "double-approve-requester")
    first_reviewer = _user(db, "double-approve-reviewer-a", "reviewer")
    second_reviewer = _user(db, "double-approve-reviewer-b", "reviewer")
    payout_id = _request_payout(db, 6000, "double-approve-request", requester)["payout_id"]

    def action(index):
        reviewer = first_reviewer if index == 0 else second_reviewer
        return _service_result(lambda: _decide(db, payout_id, reviewer, True, f"approve-{index}"))

    results = _run_race(2, action)
    assert [kind for kind, _ in results].count("ok") == 1
    with db["factory"]() as session:
        assert (
            session.scalar(
                select(func.count()).select_from(Operation).where(Operation.payout_id == payout_id)
            )
            == 1
        )


def test_timed_out_payout_keeps_hold_and_blocks_second_payout(db):
    _capture(db, "PAYOUT-TIMEOUT")
    requester = _user(db, "payout-timeout-requester")
    reviewer = _user(db, "payout-timeout-reviewer", "reviewer")
    payout_id = _request_payout(db, 12250, "payout-timeout-request", requester)["payout_id"]
    _decide(db, payout_id, reviewer, True, "payout-timeout-approve")
    with db["factory"]() as session:
        operation_id = session.scalar(select(Operation.id).where(Operation.payout_id == payout_id))
    with db["factory"].begin() as session:
        assert (
            apply_provider_fact(
                session, operation_id=operation_id, status="unknown", correlation_id="cor_timeout"
            )
            == "applied"
        )
    with db["factory"]() as session:
        reservation = session.scalar(select(Reservation).where(Reservation.payout_id == payout_id))
        assert reservation is not None and reservation.status == "active"
    with pytest.raises(DomainConflict) as error:
        _request_payout(db, 1, "payout-timeout-second")
    assert error.value.code == "insufficient_funds"


def test_declined_refund_releases_once(db):
    payment_id, _ = _capture(db, "DECLINED-REFUND")
    refund_id = _request_refund(db, payment_id, 2500, "declined-refund-request")["refund_id"]
    with db["factory"]() as session:
        operation_id = session.scalar(select(Operation.id).where(Operation.refund_id == refund_id))
    for _ in range(2):
        with db["factory"].begin() as session:
            result = apply_provider_fact(
                session,
                operation_id=operation_id,
                status="failed",
                correlation_id="cor_declined_refund",
            )
    assert result in {"applied", "duplicate"}
    with db["factory"]() as session:
        reservation = session.scalar(select(Reservation).where(Reservation.refund_id == refund_id))
        assert reservation is not None and reservation.status == "released"
        assert active_reserved(session, db["merchant"]) == 0


def test_declined_payout_releases_once(db):
    _capture(db, "DECLINED-PAYOUT")
    requester = _user(db, "declined-payout-requester")
    reviewer = _user(db, "declined-payout-reviewer", "reviewer")
    payout_id = _request_payout(db, 5000, "declined-payout-request", requester)["payout_id"]
    _decide(db, payout_id, reviewer, True, "declined-payout-approve")
    with db["factory"]() as session:
        operation_id = session.scalar(select(Operation.id).where(Operation.payout_id == payout_id))
    with db["factory"].begin() as session:
        apply_provider_fact(
            session,
            operation_id=operation_id,
            status="failed",
            correlation_id="cor_declined_payout",
        )
    with db["factory"].begin() as session:
        assert (
            apply_provider_fact(
                session,
                operation_id=operation_id,
                status="failed",
                correlation_id="cor_declined_payout",
            )
            == "duplicate"
        )
    with db["factory"]() as session:
        reservation = session.scalar(select(Reservation).where(Reservation.payout_id == payout_id))
        assert reservation is not None and reservation.status == "released"


def test_full_refund_needs_funds_from_second_capture(db):
    payment_id, _ = _capture(db, "FULL-REFUND-FIRST")
    _capture(db, "FULL-REFUND-SECOND", 500)
    result = _request_refund(db, payment_id, 12500, "full-refund-funded")
    assert result["amount_minor"] == 12500
    assert result["reserved_minor"] == 12500


def test_full_refund_without_funds_is_refused_with_available_amount(db):
    payment_id, _ = _capture(db, "FULL-REFUND-UNFUNDED")
    with pytest.raises(DomainConflict) as error:
        _request_refund(db, payment_id, 12500, "full-refund-unfunded")
    assert error.value.code == "insufficient_funds"
    assert error.value.details["available_minor"] == 12250


def _api_payout(db, payout_id: str, reviewer_id: str, *, username: str, headers: dict[str, str]):
    del reviewer_id
    with TestClient(create_app(db["settings"], db["factory"])) as client:
        login = client.post(
            "/v1/auth/login", json={"username": username, "password": "demo-password-123"}
        )
        assert login.status_code == 200
        headers["X-CSRF-Token"] = login.json()["csrf_token"]
        headers.setdefault("Idempotency-Key", f"self-approval-{new_id('idem')}")
        return client.post(
            f"/v1/merchants/{db['merchant']}/payouts/{payout_id}/approve",
            headers=headers,
        )


def test_self_approval_same_session_refused(db):
    _capture(db, "SELF-SAME")
    requester = _user(db, "self-same-user", "reviewer")
    payout_id = _request_payout(db, 1000, "self-same-request", requester)["payout_id"]
    response = _api_payout(db, payout_id, requester, username="self-same-user", headers={})
    assert response.status_code == 409
    assert response.json()["error"]["code"] == "self_approval_forbidden"


def test_self_approval_new_session_refused(db):
    _capture(db, "SELF-NEW-SESSION")
    requester = _user(db, "self-new-session-user", "reviewer")
    payout_id = _request_payout(db, 1000, "self-new-session-request", requester)["payout_id"]
    response = _api_payout(db, payout_id, requester, username="self-new-session-user", headers={})
    assert response.status_code == 409
    assert response.json()["error"]["code"] == "self_approval_forbidden"


def test_self_approval_after_role_change_refused(db):
    _capture(db, "SELF-ROLE-CHANGE")
    requester = _user(db, "self-role-change-user", "operator")
    payout_id = _request_payout(db, 1000, "self-role-change-request", requester)["payout_id"]
    with db["factory"].begin() as session:
        membership = session.scalar(select(Membership).where(Membership.user_id == requester))
        assert membership is not None
        membership.role = "reviewer"
    response = _api_payout(db, payout_id, requester, username="self-role-change-user", headers={})
    assert response.status_code == 409
    assert response.json()["error"]["code"] == "self_approval_forbidden"


def test_self_approval_through_own_api_key_refused(db):
    _capture(db, "SELF-KEY")
    requester = _user(db, "self-key-owner", "reviewer")
    raw, digest = issue_key()
    with db["factory"].begin() as session:
        row = ApiKey(
            id=new_id("key"),
            organisation_id=db["org"],
            merchant_id=db["merchant"],
            key_digest=digest,
            created_by_user_id=requester,
            scopes=["payouts:write"],
        )
        session.add(row)
        key_id = row.id
    payout_id = _request_payout(db, 1000, "self-key-request", key_id=key_id)["payout_id"]
    with pytest.raises(DomainConflict) as error:
        _decide(db, payout_id, requester, True, "self-key-approve")
    assert error.value.code == "self_approval_forbidden"
    assert raw.startswith("lfk_")


def test_payout_from_key_without_owner_is_refused(db):
    _capture(db, "KEY-NO-CREATOR")
    with pytest.raises(PermissionError, match="payout_key_missing_human_creator"):
        _request_payout(db, 1000, "key-no-owner-payout", key_id=_key_id(db))


def _key_id(db) -> str:
    with db["factory"]() as session:
        return session.scalar(select(ApiKey.id).where(ApiKey.merchant_id == db["merchant"]))


def test_database_rejects_self_approved_payout_row(db):
    user_id = _user(db, "db-self-approval", "reviewer")
    with pytest.raises(IntegrityError), db["factory"].begin() as session:
        session.add(
            Payout(
                id=new_id("pyo"),
                organisation_id=db["org"],
                merchant_id=db["merchant"],
                amount_minor=100,
                currency="GBP",
                status="awaiting_approval",
                requested_by_user_id=user_id,
                approved_by_user_id=user_id,
                expires_at=datetime.now(UTC) + timedelta(hours=1),
            )
        )
        session.flush()


def test_database_rejects_cross_merchant_refund_and_payout_links(db):
    payment_id, _ = _capture(db, "CROSS-MERCHANT-LINK")
    refund_id = _request_refund(db, payment_id, 2000, "cross-refund-parent")["refund_id"]
    payout_id = _request_payout(db, 1000, "cross-payout-parent")["payout_id"]
    org2, merchant2 = new_id("org"), new_id("mer")
    with db["factory"].begin() as session:
        session.add(Organisation(id=org2, name="Other tenant"))
        session.flush()
        session.add(Merchant(id=merchant2, organisation_id=org2, name="Other merchant"))
    with pytest.raises(IntegrityError), db["factory"].begin() as session:
        session.add(
            Operation(
                id=new_id("op"),
                organisation_id=org2,
                merchant_id=merchant2,
                payment_id=None,
                refund_id=refund_id,
                payout_id=None,
                provider_reference="ref_cross_wrong_merchant",
                kind="refund",
                amount_minor=2000,
                currency="GBP",
                status="accepted",
            )
        )
        session.flush()
    with pytest.raises(IntegrityError), db["factory"].begin() as session:
        session.add(
            Reservation(
                id=new_id("rsv"),
                organisation_id=org2,
                merchant_id=merchant2,
                payout_id=payout_id,
                currency="GBP",
                amount_minor=100,
                status="active",
            )
        )
        session.flush()


def test_database_allows_one_reservation_per_parent_ever(db):
    _capture(db, "RESERVATION-ONCE")
    payment_id = db["factory"]().scalar(
        select(Payment.id).where(Payment.order_reference == "RESERVATION-ONCE")
    )
    refund_id = _request_refund(db, payment_id, 1000, "reservation-once-refund")["refund_id"]
    with db["factory"].begin() as session:
        reservation = session.scalar(select(Reservation).where(Reservation.refund_id == refund_id))
        assert reservation is not None
        reservation.status = "consumed"
        reservation.changed_at = datetime.now(UTC)
    with pytest.raises(IntegrityError), db["factory"].begin() as session:
        session.add(
            Reservation(
                id=new_id("rsv"),
                organisation_id=db["org"],
                merchant_id=db["merchant"],
                refund_id=refund_id,
                currency="GBP",
                amount_minor=1000,
                status="active",
            )
        )
        session.flush()


def test_app_role_cannot_rewrite_financial_columns(db):
    payment_id, _ = _capture(db, "APP-GRANTS")
    user_id = _user(db, "app-grants-user")
    refund_id = _request_refund(db, payment_id, 1000, "app-grants-refund")["refund_id"]
    payout_id = _request_payout(db, 1000, "app-grants-payout", user_id)["payout_id"]
    with db["factory"]() as session:
        reservation_id = session.scalar(
            select(Reservation.id).where(Reservation.payout_id == payout_id)
        )
        account_id = session.scalar(select(Account.id).where(Account.merchant_id == db["merchant"]))
        membership_id = session.scalar(select(Membership.id).where(Membership.user_id == user_id))
    attempts = [
        ("UPDATE users SET password_hash='x' WHERE id=:id", user_id),
        ("UPDATE memberships SET user_id=:other WHERE id=:id", membership_id),
        ("UPDATE refunds SET amount_minor=999 WHERE id=:id", refund_id),
        ("UPDATE payouts SET amount_minor=999 WHERE id=:id", payout_id),
        ("UPDATE reservations SET amount_minor=999 WHERE id=:id", reservation_id),
        ("UPDATE accounts SET code='merchant_payable' WHERE id=:id", account_id),
    ]
    for statement, row_id in attempts:
        with pytest.raises(DBAPIError), db["engine"].begin() as connection:
            connection.execute(text(statement), {"id": row_id, "other": user_id})


def test_role_matrix_every_route():
    assert set(ROUTE_PERMISSIONS.values()) <= {
        "read",
        "create_payment",
        "request_refund",
        "request_payout",
        "approve_payout",
        "reject_payout",
        "redrive",
        "manage_members",
        "manage_keys",
        "manage_demo",
        "demo.run",
        "statements.import",
        "exceptions.investigate",
        "exceptions.resolve",
    }
    expected = {
        "owner": {"read", "manage_members", "manage_keys", "manage_demo", "redrive"},
        "operator": {
            "read",
            "create_payment",
            "request_refund",
            "request_payout",
            "redrive",
            "investigate",
            "statements.import",
            "exceptions.investigate",
            "demo.run",
        },
        "reviewer": {
            "read",
            "approve_payout",
            "reject_payout",
            "resolve_investigation",
            "exceptions.resolve",
            "demo.run",
        },
        "viewer": {"read"},
    }
    for role, permissions in expected.items():
        assert ROLE_PERMISSIONS[role] == frozenset(permissions)
        for operation_id, required in ROUTE_PERMISSIONS.items():
            assert (required in permissions) is (required in ROLE_PERMISSIONS[role]), operation_id
    assert not (KEY_FORBIDDEN_PERMISSIONS & set(KEY_SCOPE_PERMISSIONS.values()))


def test_every_merchant_route_is_in_role_matrix():
    app = create_app(
        settings=__import__("ledgerflow.config", fromlist=["Settings"]).Settings(),
        session_factory=object(),
    )
    merchant_routes = []
    for registered in app.routes:
        if getattr(registered, "path", "").startswith("/v1/merchants/"):
            merchant_routes.append(registered)
        included_router = getattr(registered, "original_router", None)
        merchant_routes.extend(
            route
            for route in getattr(included_router, "routes", ())
            if getattr(route, "path", "").startswith("/v1/merchants/")
        )
    missing = [
        getattr(route, "operation_id", None)
        for route in merchant_routes
        if getattr(route, "operation_id", None) not in ROUTE_PERMISSIONS
    ]
    assert merchant_routes and not missing


def test_cross_tenant_lookups_are_404(db):
    other_org, other_merchant = new_id("org"), new_id("mer")
    with db["factory"].begin() as session:
        session.add(Organisation(id=other_org, name="Other org"))
        session.flush()
        session.add(Merchant(id=other_merchant, organisation_id=other_org, name="Other merchant"))
    with TestClient(create_app(db["settings"], db["factory"])) as client:
        for path in (
            f"/v1/merchants/{other_merchant}/payments",
            f"/v1/merchants/{other_merchant}/refunds",
            f"/v1/merchants/{other_merchant}/payouts",
            f"/v1/merchants/{other_merchant}/balances",
        ):
            response = client.get(path, headers={"Authorization": f"Bearer {db['key']}"})
            assert response.status_code == 404, path


def test_api_key_cannot_approve_reject_redrive_or_manage(db):
    _capture(db, "KEY-FORBIDDEN")
    raw, digest = issue_key()
    with db["factory"].begin() as session:
        session.add(
            ApiKey(
                id=new_id("key"),
                organisation_id=db["org"],
                merchant_id=db["merchant"],
                key_digest=digest,
                scopes=["read", "redrive", "approve_payout", "reject_payout", "manage_members"],
            )
        )
    headers = {"Authorization": f"Bearer {raw}", "Idempotency-Key": "api-forbidden"}
    base = f"/v1/merchants/{db['merchant']}"
    with TestClient(create_app(db["settings"], db["factory"])) as client:
        paths = [
            ("post", f"{base}/payouts/pyo_unknown/approve", None),
            ("post", f"{base}/payouts/pyo_unknown/reject", {"reason": "reviewed"}),
            ("post", f"{base}/dead-letters/dlq_unknown/redrive", None),
            ("post", f"{base}/members", {"user_id": "usr_unknown", "role": "viewer"}),
        ]
        for method, path, body in paths:
            response = (
                getattr(client, method)(path, headers=headers, json=body)
                if body is not None
                else getattr(client, method)(path, headers=headers)
            )
            assert response.status_code == 403, path


def test_browser_operator_can_request_refund_and_payout(db):
    payment_id, _ = _capture(db, "BROWSER-OPERATOR")
    user_id = _user(db, "browser-operator", "operator")
    with TestClient(create_app(db["settings"], db["factory"])) as client:
        headers = _login(client, "browser-operator")
        refund = client.post(
            f"/v1/merchants/{db['merchant']}/payments/{payment_id}/refunds",
            headers={**headers, "Idempotency-Key": "browser-refund"},
            json={"amount_minor": 2500},
        )
        payout = client.post(
            f"/v1/merchants/{db['merchant']}/payouts",
            headers={**headers, "Idempotency-Key": "browser-payout"},
            json={"amount_minor": 5000},
        )
    assert refund.status_code == 202, refund.text
    assert payout.status_code == 202, payout.text
    with db["factory"]() as session:
        assert session.get(Refund, refund.json()["refund_id"]).requested_by_user_id == user_id
        assert session.get(Payout, payout.json()["payout_id"]).requested_by_user_id == user_id


def test_browser_read_needs_no_csrf_but_mutation_does(db):
    _capture(db, "BROWSER-CSRF")
    _user(db, "browser-csrf", "operator")
    with TestClient(create_app(db["settings"], db["factory"])) as client:
        csrf = _login(client, "browser-csrf")["X-CSRF-Token"]
        read = client.get(f"/v1/merchants/{db['merchant']}/payments")
        blocked = client.post(
            f"/v1/merchants/{db['merchant']}/payouts",
            headers={"Idempotency-Key": "csrf-missing"},
            json={"amount_minor": 100},
        )
        allowed = client.post(
            f"/v1/merchants/{db['merchant']}/payouts",
            headers={"X-CSRF-Token": csrf, "Idempotency-Key": "csrf-present"},
            json={"amount_minor": 100},
        )
    assert read.status_code == 200
    assert blocked.status_code == 403 and blocked.json()["error"]["code"] == "csrf_failed"
    assert allowed.status_code == 202


def test_login_origin_is_enforced(db):
    with TestClient(create_app(db["settings"], db["factory"])) as client:
        response = client.post(
            "/v1/auth/login",
            headers={"Origin": "https://not-local.invalid"},
            json={"username": "unknown-origin-user", "password": "wrong-password"},
        )
    assert response.status_code == 403
    assert response.json()["error"]["code"] == "origin_not_allowed"


def test_login_rate_limit_by_account(db):
    with TestClient(create_app(db["settings"], db["factory"])) as client:
        responses = [
            client.post("/v1/auth/login", json={"username": "account-limited", "password": "wrong"})
            for _ in range(11)
        ]
    assert [response.status_code for response in responses[:10]] == [401] * 10
    assert responses[10].status_code == 429
    assert int(responses[10].headers["retry-after"]) > 0


def test_login_rate_limit_by_client(db, monkeypatch):
    from ledgerflow.auth import users

    monkeypatch.setattr(users, "_CLIENT_LIMIT", 2)
    with TestClient(create_app(db["settings"], db["factory"])) as client:
        responses = [
            client.post(
                "/v1/auth/login", json={"username": f"client-user-{i}", "password": "wrong"}
            )
            for i in range(3)
        ]
    assert [response.status_code for response in responses] == [401, 401, 429]
    assert responses[-1].headers.get("retry-after")


def test_login_unknown_user_and_wrong_password_look_the_same(db):
    _user(db, "known-login-user", "viewer")
    with TestClient(create_app(db["settings"], db["factory"])) as client:
        started = time.perf_counter()
        unknown = client.post(
            "/v1/auth/login", json={"username": "unknown-login-user", "password": "wrong-password"}
        )
        unknown_seconds = time.perf_counter() - started
        started = time.perf_counter()
        wrong = client.post(
            "/v1/auth/login", json={"username": "known-login-user", "password": "wrong-password"}
        )
        wrong_seconds = time.perf_counter() - started
    assert unknown.status_code == wrong.status_code == 401
    assert unknown.json()["error"]["code"] == wrong.json()["error"]["code"] == "unauthorized"
    assert unknown.json()["error"]["message"] == wrong.json()["error"]["message"]
    assert max(unknown_seconds, wrong_seconds) <= max(0.05, min(unknown_seconds, wrong_seconds) * 8)


def test_session_idle_expiry_slides_with_use(db):
    user_id = _user(db, "idle-session-user", "viewer")
    raw = "session-idle-token"
    csrf = "session-idle-csrf"
    old = datetime.now(UTC) - timedelta(minutes=2)
    with db["factory"].begin() as session:
        row = UserSession(
            id=new_id("ses"),
            user_id=user_id,
            token_digest=hashlib.sha256(raw.encode()).digest(),
            csrf_digest=hashlib.sha256(csrf.encode()).digest(),
            last_seen_at=old,
            expires_at=datetime.now(UTC) + timedelta(hours=1),
        )
        session.add(row)
        session_id = row.id
    with TestClient(create_app(db["settings"], db["factory"])) as client:
        client.cookies.set("lf_session", raw)
        response = client.get("/v1/auth/me")
    assert response.status_code == 200
    with db["factory"]() as session:
        row = session.get(UserSession, session_id)
        assert row is not None and row.last_seen_at > old


def test_session_absolute_expiry(db):
    user_id = _user(db, "absolute-session-user", "viewer")
    raw = "session-absolute-token"
    with db["factory"].begin() as session:
        session.add(
            UserSession(
                id=new_id("ses"),
                user_id=user_id,
                token_digest=hashlib.sha256(raw.encode()).digest(),
                csrf_digest=bytes(32),
                last_seen_at=datetime.now(UTC),
                expires_at=datetime.now(UTC) - timedelta(seconds=1),
            )
        )
    with TestClient(create_app(db["settings"], db["factory"])) as client:
        client.cookies.set("lf_session", raw)
        response = client.get("/v1/auth/me")
    assert response.status_code == 401


def test_logout_and_revoked_membership_take_effect_immediately(db):
    user_id = _user(db, "revoked-session-user", "operator")
    with TestClient(create_app(db["settings"], db["factory"])) as client:
        headers = _login(client, "revoked-session-user")
        first = client.get(f"/v1/merchants/{db['merchant']}/payments")
        with db["factory"].begin() as session:
            membership = session.scalar(select(Membership).where(Membership.user_id == user_id))
            assert membership is not None
            membership.revoked_at = datetime.now(UTC)
        revoked = client.get(f"/v1/merchants/{db['merchant']}/payments")
        logout = client.post("/v1/auth/logout", headers=headers)
        me = client.get("/v1/auth/me")
    assert first.status_code == 200
    assert revoked.status_code == 404
    assert logout.status_code == 200
    assert me.status_code == 401


def test_session_cookie_flags(db):
    _user(db, "cookie-flags-user", "viewer")
    with TestClient(create_app(db["settings"], db["factory"])) as client:
        response = client.post(
            "/v1/auth/login",
            json={"username": "cookie-flags-user", "password": "demo-password-123"},
        )
    cookie = response.headers["set-cookie"].lower()
    assert response.status_code == 200
    assert "httponly" in cookie and "samesite=strict" in cookie
    assert "secure" not in cookie


def test_owner_manages_memberships_and_change_is_audited(db):
    _capture(db, "OWNER-MANAGES")
    _user(db, "owner-manager", "owner")
    member_id = _user(db, "owner-managed-member", "operator")
    with TestClient(create_app(db["settings"], db["factory"])) as client:
        csrf = _login(client, "owner-manager")
        memberships = client.get(f"/v1/merchants/{db['merchant']}/members")
        changed = client.patch(
            f"/v1/merchants/{db['merchant']}/members/{member_id}",
            headers=csrf,
            json={"role": "reviewer"},
        )
    assert memberships.status_code == 200
    assert changed.status_code == 200
    with db["factory"]() as session:
        membership = session.scalar(select(Membership).where(Membership.user_id == member_id))
        audit = session.scalar(select(AuditEvent).where(AuditEvent.action == "membership.changed"))
        assert membership is not None and membership.role == "reviewer"
        assert audit is not None and audit.actor_id is not None


def _membership_id(db, user_id: str) -> str:
    with db["factory"]() as session:
        return session.scalar(select(Membership.id).where(Membership.user_id == user_id))


def test_last_owner_cannot_be_removed(db):
    owner_id = _user(db, "last-owner-user", "owner")
    membership_id = _membership_id(db, owner_id)
    with TestClient(create_app(db["settings"], db["factory"])) as client:
        csrf = _login(client, "last-owner-user")
        response = client.delete(f"/v1/merchants/{db['merchant']}/members/{owner_id}", headers=csrf)
    assert response.status_code == 409
    with db["factory"]() as session:
        membership = session.get(Membership, membership_id)
        assert membership is not None and membership.revoked_at is None


def test_idempotent_replay_of_refund_payout_and_decision(db):
    payment_id, _ = _capture(db, "IDEMPOTENT-FINANCIAL")
    requester = _user(db, "idem-requester")
    reviewer = _user(db, "idem-reviewer", "reviewer")
    first_refund = _request_refund(db, payment_id, 1000, "idem-refund")
    second_refund = _request_refund(db, payment_id, 1000, "idem-refund")
    assert first_refund["refund_id"] == second_refund["refund_id"]
    first_payout = _request_payout(db, 1000, "idem-payout", requester)
    second_payout = _request_payout(db, 1000, "idem-payout", requester)
    assert first_payout["payout_id"] == second_payout["payout_id"]
    first_decision = _decide(db, first_payout["payout_id"], reviewer, True, "idem-approve")
    replay_decision = _decide(db, first_payout["payout_id"], reviewer, True, "idem-approve")
    assert first_decision["operation_id"] == replay_decision["operation_id"]
    assert replay_decision["_status_code"] == 200
    with db["factory"]() as session:
        records = session.scalars(
            select(
                __import__(
                    "ledgerflow.persistence.models", fromlist=["IdempotencyRecord"]
                ).IdempotencyRecord
            )
        ).all()
        by_key = {row.key: row.response_status for row in records}
        assert by_key["idem-refund"] == 202
        assert by_key["idem-payout"] == 202
        assert by_key["idem-approve"] == 200


def test_expired_payout_releases_hold_and_is_audited(db):
    _capture(db, "PAYOUT-EXPIRES")
    payout_id = _request_payout(db, 1000, "payout-expires")["payout_id"]
    now = datetime.now(UTC) + timedelta(days=2)
    from ledgerflow.workers.scheduler import expire_unapproved_payouts

    assert expire_unapproved_payouts(db["factory"], now, batch_size=1) == 1
    assert expire_unapproved_payouts(db["factory"], now, batch_size=1) == 0
    with db["factory"]() as session:
        payout = session.get(Payout, payout_id)
        reservation = session.scalar(select(Reservation).where(Reservation.payout_id == payout_id))
        audit = session.scalar(select(AuditEvent).where(AuditEvent.action == "payout.expired"))
        assert payout is not None and payout.status == "expired"
        assert reservation is not None and reservation.status == "released"
        assert audit is not None


def test_expiry_never_touches_dispatched_payout(db):
    _capture(db, "PAYOUT-NOT-EXPIRE-DISPATCHED")
    requester = _user(db, "payout-dispatched-requester")
    reviewer = _user(db, "payout-dispatched-reviewer", "reviewer")
    payout_id = _request_payout(db, 1000, "payout-dispatched", requester)["payout_id"]
    _decide(db, payout_id, reviewer, True, "payout-dispatched-approve")
    from ledgerflow.workers.scheduler import expire_unapproved_payouts

    assert expire_unapproved_payouts(db["factory"], datetime.now(UTC) + timedelta(days=2)) == 0
    with db["factory"]() as session:
        assert session.get(Payout, payout_id).status == "accepted"


def test_payout_dispatch_rechecks_hold(db, live_processor, monkeypatch):
    from ledgerflow.domain import payments
    from ledgerflow.workers import provider

    headers = {
        "Authorization": "Bearer " + live_processor.settings.processor_api_token.get_secret_value()
    }
    reference = "cap_dispatch_hold_test"
    captured = live_processor.provider.post(
        "/captures",
        headers=headers,
        json={
            "reference": reference,
            "merchant_id": db["merchant"],
            "amount_minor": 12500,
            "currency": "GBP",
            "payment_method": "sim_success",
            "original_reference": None,
            "correlation_id": "cor_m3_dispatch_capture",
        },
    )
    assert captured.status_code == 200
    original_new_id = payments.new_id

    def matching_reference(prefix: str) -> str:
        if prefix == "x":
            return "x_dispatch_hold_test"
        return original_new_id(prefix)

    monkeypatch.setattr(payments, "new_id", matching_reference)
    payment_id, operation_id = _capture(db, "DISPATCH-HOLD-APP", 12500)
    requester = _user(db, "dispatch-hold-requester")
    reviewer = _user(db, "dispatch-hold-reviewer", "reviewer")
    payout_id = _request_payout(db, 5000, "dispatch-hold-request", requester)["payout_id"]
    _decide(db, payout_id, reviewer, True, "dispatch-hold-approve")
    with db["factory"]() as session:
        payout_operation = session.scalar(select(Operation).where(Operation.payout_id == payout_id))
        assert payout_operation is not None
        payout_operation_id = payout_operation.id
    monkeypatch.setattr(provider, "reconciliation_hold", lambda session, merchant_id: True)
    with httpx.Client(base_url=live_processor.settings.processor_base_url, timeout=4) as client:
        held = provider.resolve_provider_operation(
            db["factory"],
            client,
            payout_operation_id,
            live_processor.settings,
            "cor_m3_held_dispatch",
        )
        assert held.outcome == "held"
        with db["factory"]() as session:
            payout_operation = session.get(Operation, payout_operation_id)
            assert payout_operation is not None and payout_operation.status == "accepted"
            assert payout_operation.next_check_at is not None
            assert (
                session.scalar(
                    select(func.count())
                    .select_from(DeliveryAttempt)
                    .where(DeliveryAttempt.operation_id == payout_operation_id)
                )
                == 0
            )
        monkeypatch.setattr(provider, "reconciliation_hold", lambda session, merchant_id: False)
        resolved = provider.resolve_provider_operation(
            db["factory"],
            client,
            payout_operation_id,
            live_processor.settings,
            "cor_m3_dispatch_recovered",
        )
    assert resolved.outcome == "applied", f"{resolved}"
    with db["factory"]() as session:
        assert session.get(Payout, payout_id).status == "succeeded"
        assert session.get(Payment, payment_id).status == "succeeded"


def test_success_without_reservation_opens_investigation_and_changes_nothing(db):
    _capture(db, "SUCCESS-NO-RESERVATION")
    requester = _user(db, "success-no-reservation-requester")
    reviewer = _user(db, "success-no-reservation-reviewer", "reviewer")
    payout_id = _request_payout(db, 1000, "no-reservation-request", requester)["payout_id"]
    _decide(db, payout_id, reviewer, True, "no-reservation-approve")
    with db["factory"]() as session:
        operation_id = session.scalar(select(Operation.id).where(Operation.payout_id == payout_id))
    with db["factory"].begin() as session:
        reservation = session.scalar(select(Reservation).where(Reservation.payout_id == payout_id))
        assert reservation is not None
        reservation.status = "released"
        reservation.changed_at = datetime.now(UTC)
    with db["factory"].begin() as session:
        result = apply_provider_fact(
            session,
            operation_id=operation_id,
            status="succeeded",
            provider_operation_id="po_without_hold",
            correlation_id="cor_success_without_reservation",
        )
    assert result == "investigation"
    with db["factory"]() as session:
        operation = session.get(Operation, operation_id)
        payout = session.get(Payout, payout_id)
        assert (
            operation is not None and operation.status == "accepted" and operation.needs_attention
        )
        assert operation.provider_operation_id is None
        assert payout is not None and payout.status == "accepted"
        assert (
            session.scalar(
                select(func.count())
                .select_from(Journal)
                .where(Journal.operation_id == operation_id)
            )
            == 0
        )
        assert (
            session.scalar(
                select(func.count())
                .select_from(Investigation)
                .where(Investigation.operation_id == operation_id)
            )
            == 1
        )


def test_worker_and_scheduler_share_one_resolver():
    from ledgerflow.workers import processor, provider, scheduler

    assert processor.resolve_provider_operation is provider.resolve_provider_operation
    assert scheduler.resolve_provider_operation is provider.resolve_provider_operation
    assert (
        processor.resolve_provider_operation.__module__
        == scheduler.resolve_provider_operation.__module__
    )


def test_refund_unknown_then_lookup_posts_once(live_processor):
    from ledgerflow.domain.payments import submit_payment

    live_processor.set_fault("accept_then_drop_response")
    live_processor.start_relay()
    live_processor.start_worker()
    with live_processor.db["factory"].begin() as session:
        _, payment = submit_payment(
            session,
            merchant_id=live_processor.merchant_id,
            idempotency_key="unknown-refund-capture",
            order_reference="UNKNOWN-REFUND-CAPTURE",
            amount_minor=12500,
            currency="GBP",
            payment_method="sim_success",
            correlation_id="cor_unknown_refund_capture",
        )
        payment_id, capture_operation_id = payment["payment_id"], payment["operation_id"]
    _wait_until(
        lambda: _operation_status(live_processor, capture_operation_id) == "succeeded",
        timeout=30,
        description="provider-backed capture before refund recovery",
    )
    live_processor.set_fault("accept_then_drop_response")
    with live_processor.db["factory"].begin() as session:
        refund = request_refund(
            session,
            merchant_id=live_processor.merchant_id,
            payment_id=payment_id,
            amount_minor=2500,
            idempotency_key="unknown-refund-request",
            correlation_id="cor_unknown_refund",
            actor_id=None,
        )
        refund_operation_id = session.scalar(
            select(Operation.id).where(Operation.refund_id == refund["refund_id"])
        )
    try:
        _wait_until(
            lambda: _operation_status(live_processor, refund_operation_id) == "succeeded",
            timeout=40,
            description="refund lookup recovery",
        )
    except AssertionError as exc:
        with live_processor.db["factory"]() as session:
            operation = session.get(Operation, refund_operation_id)
            inbox = session.scalar(
                select(InboxEvent)
                .join(OutboxEvent, InboxEvent.event_id == OutboxEvent.event_id)
                .where(OutboxEvent.operation_id == refund_operation_id)
            )
            attempts = session.scalars(
                select(DeliveryAttempt)
                .where(DeliveryAttempt.operation_id == refund_operation_id)
                .order_by(DeliveryAttempt.attempt_no)
            ).all()
            diagnostics = {
                "status": operation.status if operation else None,
                "needs_attention": operation.needs_attention if operation else None,
                "inbox": (inbox.state, inbox.attempt_count) if inbox else None,
                "attempts": [
                    (item.channel, item.attempt_no, item.outcome, item.http_status)
                    for item in attempts
                ],
            }
        raise AssertionError(
            f"{exc}; worker state: {diagnostics}; provider: "
            f"{live_processor.provider_counts(operation.provider_reference) if operation else None}"
        ) from exc
    with live_processor.db["factory"]() as session:
        attempts = session.scalars(
            select(DeliveryAttempt)
            .where(
                DeliveryAttempt.operation_id == refund_operation_id,
                DeliveryAttempt.channel == "provider_http",
            )
            .order_by(DeliveryAttempt.attempt_no)
        ).all()
        assert any(row.details["method"] == "GET" for row in attempts)
        assert (
            session.scalar(
                select(func.count())
                .select_from(Journal)
                .where(Journal.operation_id == refund_operation_id)
            )
            == 1
        )
        operation = session.get(Operation, refund_operation_id)
        assert operation is not None
    assert live_processor.provider_counts(operation.provider_reference)["operations"] == 1


def _operation_status(live, operation_id: str) -> str | None:
    with live.db["factory"]() as session:
        operation = session.get(Operation, operation_id)
        return operation.status if operation is not None else None


def _wait_until(predicate, *, timeout: float, description: str):
    deadline = time.monotonic() + timeout
    event = Event()
    while time.monotonic() < deadline:
        result = predicate()
        if result:
            return result
        event.wait(0.05)
    raise AssertionError(f"{description} was not observed before deadline")


def test_payout_worker_killed_after_provider_accept_posts_once(live_processor):
    from ledgerflow.domain.payments import submit_payment

    with live_processor.db["factory"].begin() as session:
        _, capture = submit_payment(
            session,
            merchant_id=live_processor.merchant_id,
            idempotency_key="worker-kill-capture-command",
            order_reference="WORKER-KILL-CAPTURE",
            amount_minor=12500,
            currency="GBP",
            payment_method="sim_success",
            correlation_id="cor_worker_kill_capture",
        )
        payment_id, capture_op_id = capture["payment_id"], capture["operation_id"]
    with live_processor.db["factory"]() as session:
        capture_operation = session.get(Operation, capture_op_id)
        assert capture_operation is not None
        capture_reference = capture_operation.provider_reference
    token = live_processor.settings.processor_api_token.get_secret_value()
    capture_response = live_processor.provider.post(
        "/captures",
        headers={"Authorization": f"Bearer {token}"},
        json={
            "reference": capture_reference,
            "merchant_id": live_processor.merchant_id,
            "amount_minor": 12500,
            "currency": "GBP",
            "payment_method": "sim_success",
            "original_reference": None,
            "correlation_id": "cor_worker_kill_capture",
        },
    )
    assert capture_response.status_code == 200
    with live_processor.db["factory"].begin() as session:
        apply_provider_fact(
            session,
            operation_id=capture_op_id,
            status="succeeded",
            correlation_id="cor_worker_kill_capture",
        )
    requester = _user(live_processor.db, "worker-kill-requester")
    reviewer = _user(live_processor.db, "worker-kill-reviewer", "reviewer")
    payout_id = _request_payout(live_processor.db, 5000, "worker-kill-payout", requester)[
        "payout_id"
    ]
    _decide(live_processor.db, payout_id, reviewer, True, "worker-kill-approve")
    with live_processor.db["factory"]() as session:
        operation_id = session.scalar(select(Operation.id).where(Operation.payout_id == payout_id))
    live_processor.start_relay()
    crashing = live_processor.start_worker(
        LEDGERFLOW_TEST_MODE="true",
        LEDGERFLOW_CRASH_POINT="after_provider_acceptance_before_local_commit",
    )
    _wait_until(
        lambda: crashing.poll() is not None,
        timeout=20,
        description="worker crash after provider acceptance",
    )
    assert crashing.returncode == 91
    with live_processor.db["factory"]() as session:
        assert (
            session.scalar(
                select(func.count())
                .select_from(Journal)
                .where(Journal.operation_id == operation_id)
            )
            == 0
        )
    recovered = live_processor.start_worker()
    _wait_until(
        lambda: _operation_status(live_processor, operation_id) == "succeeded",
        timeout=40,
        description="payout recovery after worker restart",
    )
    with live_processor.db["factory"]() as session:
        assert (
            session.scalar(
                select(func.count())
                .select_from(Journal)
                .where(Journal.operation_id == operation_id)
            )
            == 1
        )
        operation = session.get(Operation, operation_id)
        assert operation is not None
    assert live_processor.provider_counts(operation.provider_reference)["operations"] == 1
    assert recovered.poll() is None
    assert payment_id


def test_canonical_flow_ends_balanced(db):
    payment_id, _ = _capture(db, "CANONICAL-12500")
    requester = _user(db, "canonical-requester")
    reviewer = _user(db, "canonical-reviewer", "reviewer")
    refund = _request_refund(db, payment_id, 2500, "canonical-refund")
    with db["factory"]() as session:
        refund_op = session.scalar(
            select(Operation.id).where(Operation.refund_id == refund["refund_id"])
        )
    with db["factory"].begin() as session:
        apply_provider_fact(
            session,
            operation_id=refund_op,
            status="succeeded",
            correlation_id="cor_canonical_refund",
        )
    payout = _request_payout(db, 9750, "canonical-payout", requester)
    _decide(db, payout["payout_id"], reviewer, True, "canonical-payout-approve")
    with db["factory"]() as session:
        payout_op = session.scalar(
            select(Operation.id).where(Operation.payout_id == payout["payout_id"])
        )
    with db["factory"].begin() as session:
        apply_provider_fact(
            session,
            operation_id=payout_op,
            status="succeeded",
            correlation_id="cor_canonical_payout",
        )
    with db["factory"]() as session:
        assert account_balance(session, db["merchant"], "merchant_payable") == 0
        assert account_balance(session, db["merchant"], "provider_clearing") == 250
        assert account_balance(session, db["merchant"], "platform_fee_revenue") == 250
        assert active_reserved(session, db["merchant"]) == 0
        assert session.scalar(select(func.count()).select_from(Journal)) == 3
        assert session.scalar(select(func.count()).select_from(Posting)) == 7
        assert (
            session.scalar(select(func.sum(Posting.amount_minor)).where(Posting.side == "debit"))
            == 24750
        )
        assert (
            session.scalar(select(func.sum(Posting.amount_minor)).where(Posting.side == "credit"))
            == 24750
        )


def test_bootstrap_demo_reports_a_lost_or_foreign_credentials_file(
    db, monkeypatch, tmp_path, capsys
):
    from ledgerflow.cli.main import _bootstrap_demo
    from ledgerflow.config import get_settings

    monkeypatch.setenv("LEDGERFLOW_DB_NAME", db["database"])
    monkeypatch.setenv("LEDGERFLOW_SECRETS_DIR", str(tmp_path))
    path = tmp_path / "willow-demo-credentials.json"
    get_settings.cache_clear()
    try:
        assert _bootstrap_demo(SimpleNamespace(json=False)) == 0
        original = path.read_text(encoding="utf-8")
        path.unlink()
        assert _bootstrap_demo(SimpleNamespace(json=False)) == 1
        assert not path.exists()
        foreign = original.replace(json.loads(original)["users"]["willow-owner"]["password"], "x")
        path.write_text(foreign, encoding="utf-8")
        assert _bootstrap_demo(SimpleNamespace(json=False)) == 1
        assert path.read_text(encoding="utf-8") == foreign
        assert "willow-owner exists with a different password" in capsys.readouterr().err

        path.write_text(original, encoding="utf-8")
        assert _bootstrap_demo(SimpleNamespace(json=False)) == 0
    finally:
        get_settings.cache_clear()


def test_bootstrap_demo_is_repeatable(db, monkeypatch, tmp_path):
    from ledgerflow.cli.main import _bootstrap_demo
    from ledgerflow.config import get_settings

    monkeypatch.setenv("LEDGERFLOW_DB_NAME", db["database"])
    monkeypatch.setenv("LEDGERFLOW_SECRETS_DIR", str(tmp_path / "private-secrets"))
    get_settings.cache_clear()
    try:
        args = SimpleNamespace(json=False)
        assert _bootstrap_demo(args) == 0
        path = tmp_path / "private-secrets" / "willow-demo-credentials.json"
        first = json.loads(path.read_text(encoding="utf-8"))
        operator_id = None
        with db["factory"]() as session:
            operator_id = session.scalar(select(User.id).where(User.username == "willow-operator"))
            assert (
                session.scalar(
                    select(func.count())
                    .select_from(ApiKey)
                    .where(ApiKey.created_by_user_id == operator_id)
                )
                == 1
            )
            viewer = session.scalar(select(User).where(User.username == "willow-viewer"))
            assert viewer is not None
            session_id = viewer.id
        # A pre-existing credentials file must retain credentials for a user recreated on rerun.
        import psycopg

        with psycopg.connect(
            host=db["settings"].db_host,
            port=db["settings"].db_port,
            user="postgres",
            password=db["settings"].postgres_password.get_secret_value(),
            dbname=db["database"],
            autocommit=True,
        ) as connection:
            connection.execute("DELETE FROM memberships WHERE user_id = %s", (session_id,))
            connection.execute("DELETE FROM users WHERE id = %s", (session_id,))
        assert _bootstrap_demo(args) == 0
        second = json.loads(path.read_text(encoding="utf-8"))
        assert (
            first["users"]["willow-viewer"]["password"]
            == second["users"]["willow-viewer"]["password"]
        )
        with db["factory"]() as session:
            assert (
                session.scalar(
                    select(func.count()).select_from(User).where(User.username.like("willow-%"))
                )
                == 4
            )
            assert (
                session.scalar(
                    select(func.count())
                    .select_from(ApiKey)
                    .where(ApiKey.created_by_user_id == operator_id)
                )
                == 1
            )
        assert path.parent != __import__("pathlib").Path.cwd()
    finally:
        get_settings.cache_clear()


def test_settings_each_process_needs_only_its_own_secrets(monkeypatch):
    from ledgerflow.config import get_settings

    names = [
        "LEDGERFLOW_DB_OWNER_PASSWORD",
        "LEDGERFLOW_DB_APP_PASSWORD",
        "RABBITMQ_PASSWORD",
        "PROCESSOR_API_TOKEN",
        "CALLBACK_SIGNING_SECRET",
        "PROCESSOR_DB_OWNER_PASSWORD",
        "PROCESSOR_DB_APP_PASSWORD",
        "POSTGRES_PASSWORD",
    ]
    try:
        for name in names:
            monkeypatch.delenv(name, raising=False)
        matrix = {
            "migrate": {"LEDGERFLOW_DB_OWNER_PASSWORD": "owner"},
            "relay": {"LEDGERFLOW_DB_APP_PASSWORD": "app", "RABBITMQ_PASSWORD": "broker"},
            "worker": {
                "LEDGERFLOW_DB_APP_PASSWORD": "app",
                "RABBITMQ_PASSWORD": "broker",
                "PROCESSOR_API_TOKEN": "processor",
            },
            "scheduler": {
                "LEDGERFLOW_DB_APP_PASSWORD": "app",
                "RABBITMQ_PASSWORD": "broker",
                "PROCESSOR_API_TOKEN": "processor",
            },
            "api": {
                "LEDGERFLOW_DB_APP_PASSWORD": "app",
                "RABBITMQ_PASSWORD": "broker",
                "CALLBACK_SIGNING_SECRET": "callback",
            },
        }
        for component, variables in matrix.items():
            for name in names:
                monkeypatch.delenv(name, raising=False)
            for name, value in variables.items():
                monkeypatch.setenv(name, value)
            get_settings.cache_clear()
            assert get_settings(component)
    finally:
        get_settings.cache_clear()


@hypothesis_settings(
    max_examples=8, deadline=None, suppress_health_check=[HealthCheck.function_scoped_fixture]
)
@given(
    history=st.lists(
        st.tuples(
            st.integers(min_value=1000, max_value=50000),
            st.integers(min_value=0, max_value=1),
            st.integers(min_value=0, max_value=1),
        ),
        min_size=1,
        max_size=4,
    )
)
def test_random_histories_match_integer_model(db, history):
    requester = _user(db, f"model-requester-{new_id('usr')}")
    reviewer = _user(db, f"model-reviewer-{new_id('usr')}", "reviewer")
    with db["factory"]() as session:
        payable = account_balance(session, db["merchant"], "merchant_payable")
        clearing = account_balance(session, db["merchant"], "provider_clearing")
        revenue = account_balance(session, db["merchant"], "platform_fee_revenue")
    refundable: dict[str, int] = {}
    for index, (gross, capture_success, try_refund) in enumerate(history):
        payment_id, capture_id = _capture(
            db, f"MODEL-{new_id('x')}", gross, success=bool(capture_success)
        )
        fee = (gross * 2 + 50) // 100
        if capture_success:
            payable += gross - fee
            clearing += gross
            revenue += fee
            refundable[payment_id] = gross
        with db["factory"].begin() as session:
            duplicate = apply_provider_fact(
                session,
                operation_id=capture_id,
                status="succeeded" if capture_success else "failed",
                correlation_id="cor_model_duplicate",
            )
            assert duplicate == "duplicate"
        if capture_success and try_refund and refundable[payment_id] and payable:
            amount = min(refundable[payment_id], payable, 1200 + index * 137)
            refund = _request_refund(db, payment_id, amount, f"model-refund-{new_id('rfd')}")
            refundable[payment_id] -= amount
            with db["factory"]() as session:
                operation_id = session.scalar(
                    select(Operation.id).where(Operation.refund_id == refund["refund_id"])
                )
            with db["factory"].begin() as session:
                apply_provider_fact(
                    session,
                    operation_id=operation_id,
                    status="unknown",
                    correlation_id="cor_model_unknown",
                )
            outcome = "succeeded" if index % 2 else "failed"
            with db["factory"].begin() as session:
                apply_provider_fact(
                    session,
                    operation_id=operation_id,
                    status=outcome,
                    correlation_id="cor_model_refund",
                )
            with db["factory"].begin() as session:
                assert (
                    apply_provider_fact(
                        session,
                        operation_id=operation_id,
                        status=outcome,
                        correlation_id="cor_model_duplicate",
                    )
                    == "duplicate"
                )
            if outcome == "succeeded":
                payable -= amount
                clearing -= amount
    if payable > 0:
        amount = min(payable, 1000 + (sum(item[0] for item in history) % max(1, payable)))
        payout = _request_payout(db, amount, f"model-payout-{new_id('pyo')}", requester)
        if sum(item[2] for item in history) % 2:
            _decide(db, payout["payout_id"], reviewer, False, f"model-reject-{new_id('idem')}")
        else:
            _decide(db, payout["payout_id"], reviewer, True, f"model-approve-{new_id('idem')}")
            with db["factory"]() as session:
                operation_id = session.scalar(
                    select(Operation.id).where(Operation.payout_id == payout["payout_id"])
                )
            with db["factory"].begin() as session:
                apply_provider_fact(
                    session,
                    operation_id=operation_id,
                    status="unknown",
                    correlation_id="cor_model_payout_unknown",
                )
            outcome = "succeeded" if sum(item[1] for item in history) % 2 else "failed"
            with db["factory"].begin() as session:
                apply_provider_fact(
                    session,
                    operation_id=operation_id,
                    status=outcome,
                    correlation_id="cor_model_payout",
                )
            with db["factory"].begin() as session:
                assert (
                    apply_provider_fact(
                        session,
                        operation_id=operation_id,
                        status=outcome,
                        correlation_id="cor_model_duplicate",
                    )
                    == "duplicate"
                )
            if outcome == "succeeded":
                payable -= amount
                clearing -= amount
    with db["factory"]() as session:
        assert account_balance(session, db["merchant"], "merchant_payable") == payable
        assert account_balance(session, db["merchant"], "provider_clearing") == clearing
        assert account_balance(session, db["merchant"], "platform_fee_revenue") == revenue
        assert active_reserved(session, db["merchant"]) == 0
