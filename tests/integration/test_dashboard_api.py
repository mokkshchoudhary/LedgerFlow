"""Milestone 5 operator API checks against disposable PostgreSQL and live services."""

from __future__ import annotations

import inspect
import socket
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from threading import Barrier, Event, Thread

import httpx
import pytest
import uvicorn
from fastapi.routing import APIRoute
from fastapi.testclient import TestClient
from sqlalchemy import select

from ledgerflow.api.app import create_app
from ledgerflow.auth.users import password_hash
from ledgerflow.domain.financial import decide_payout, request_payout, request_refund
from ledgerflow.domain.payments import DomainConflict, submit_payment
from ledgerflow.domain.settings import remove_member
from ledgerflow.domain.transitions import apply_provider_fact
from ledgerflow.ids import new_id
from ledgerflow.ledger.postings import post_capture
from ledgerflow.persistence.models import (
    AuditEvent,
    CallbackReceipt,
    DeadLetter,
    DeliveryAttempt,
    Journal,
    Membership,
    Merchant,
    Operation,
    Payment,
    Payout,
    User,
    UserSession,
)

pytestmark = pytest.mark.integration

PASSWORD = "dashboard-test-password-123"


def _headers(db, key: str | None = None) -> dict[str, str]:
    return {"Authorization": f"Bearer {key or db['key']}"}


def _user(db, username: str, role: str) -> str:
    user_id = new_id("usr")
    with db["factory"].begin() as session:
        session.add(User(id=user_id, username=username, password_hash=password_hash(PASSWORD)))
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


def _login(client: TestClient, username: str) -> dict[str, str]:
    response = client.post("/v1/auth/login", json={"username": username, "password": PASSWORD})
    assert response.status_code == 200, response.text
    return {"X-CSRF-Token": response.json()["csrf_token"]}


def _capture(
    db, order: str = "WB-1042", amount: int = 12500, *, status: str = "succeeded"
) -> tuple[str, str]:
    with db["factory"].begin() as session:
        _, response = submit_payment(
            session,
            merchant_id=db["merchant"],
            idempotency_key=f"capture-{order}-{new_id('idem')}",
            order_reference=order,
            amount_minor=amount,
            currency="GBP",
            payment_method="sim_success",
            correlation_id="cor_dashboard_capture",
        )
    with db["factory"].begin() as session:
        apply_provider_fact(
            session,
            operation_id=response["operation_id"],
            status=status,
            correlation_id="cor_dashboard_outcome",
            provider_operation_id="proc_" + response["operation_id"]
            if status == "succeeded"
            else None,
        )
    return response["payment_id"], response["operation_id"]


def _audit(db, *, event_id: str | None = None, action: str = "test.changed", at=None) -> str:
    audit_id = event_id or new_id("aud")
    with db["factory"].begin() as session:
        session.add(
            AuditEvent(
                id=audit_id,
                organisation_id=db["org"],
                merchant_id=db["merchant"],
                actor_type="system",
                actor_id="test",
                action=action,
                object_type="test",
                object_id="object-1",
                correlation_id="cor_dashboard_sse",
                details={},
                created_at=at or datetime.now(UTC),
            )
        )
    return audit_id


def _owned_client(db, role: str, username: str | None = None):
    username = username or f"dashboard-{role}"
    user_id = _user(db, username, role)
    client = TestClient(create_app(db["settings"], db["factory"]))
    return client, user_id, _login(client, username)


def test_overview_flows_use_half_open_interval(db):
    payment_id, _ = _capture(db, "OVERVIEW-BOUNDARY")
    with db["factory"]() as session:
        journal_at = session.scalar(
            select(Journal.created_at)
            .join(Operation, Operation.id == Journal.operation_id)
            .where(Operation.payment_id == payment_id)
        )
    client = TestClient(create_app(db["settings"], db["factory"]))
    url = f"/v1/merchants/{db['merchant']}/overview"
    excluded = client.get(
        url,
        params={
            "from": (journal_at - timedelta(seconds=1)).isoformat(),
            "to": journal_at.isoformat(),
        },
        headers=_headers(db),
    )
    included = client.get(
        url,
        params={
            "from": journal_at.isoformat(),
            "to": (journal_at + timedelta(seconds=1)).isoformat(),
        },
        headers=_headers(db),
    )
    assert excluded.status_code == included.status_code == 200
    assert excluded.json()["flows"]["capture_count"] == 0
    assert included.json()["flows"]["gross_captured_minor"] == 12500
    assert included.json()["period"]["to"].endswith("Z")


def test_overview_balances_are_point_in_time_and_match_ledger(db):
    payment_id, _ = _capture(db, "OVERVIEW-POINT-IN-TIME")
    with db["factory"].begin() as session:
        refund = request_refund(
            session,
            merchant_id=db["merchant"],
            payment_id=payment_id,
            amount_minor=2500,
            idempotency_key="overview-refund",
            correlation_id="cor_overview_refund",
            actor_id=None,
        )
    with db["factory"].begin() as session:
        operation_id = session.scalar(
            select(Operation.id).where(Operation.refund_id == refund["refund_id"])
        )
        apply_provider_fact(
            session,
            operation_id=operation_id,
            status="succeeded",
            correlation_id="cor_overview_refund_result",
        )
    client = TestClient(create_app(db["settings"], db["factory"]))
    headers = _headers(db)
    balance = client.get(f"/v1/merchants/{db['merchant']}/balances", headers=headers).json()
    overview = client.get(
        f"/v1/merchants/{db['merchant']}/overview",
        params={
            "from": (datetime.now(UTC) + timedelta(days=1)).isoformat(),
            "to": (datetime.now(UTC) + timedelta(days=2)).isoformat(),
        },
        headers=headers,
    ).json()
    assert overview["flows"]["capture_count"] == 0
    assert overview["balances"]["payable_minor"] == balance["payable_minor"] == 9750
    assert overview["balances"]["clearing_minor"] == balance["clearing_minor"] == 10000
    assert overview["balances"]["revenue_minor"] == balance["revenue_minor"] == 250


def test_overview_next_actions_link_to_records(db):
    _capture(db, "OVERVIEW-UNKNOWN", status="unknown")
    client = TestClient(create_app(db["settings"], db["factory"]))
    data = client.get(f"/v1/merchants/{db['merchant']}/overview", headers=_headers(db)).json()
    action = next(item for item in data["next_actions"] if item["code"] == "unknown_operations")
    assert action["count"] == 1 and action["href"] == "/payments?status=unknown"
    assert "inspect" in action["detail"].lower()


def test_payment_search_matches_order_operation_and_provider_reference(db):
    _, operation_id = _capture(db, "SEARCH-WB-1042")
    with db["factory"]() as session:
        provider_reference = session.get(Operation, operation_id).provider_reference
    client = TestClient(create_app(db["settings"], db["factory"]))
    url = f"/v1/merchants/{db['merchant']}/payments"
    for prefix in ("SEARCH-WB", operation_id[:8], provider_reference[:8]):
        result = client.get(url, params={"q": prefix}, headers=_headers(db))
        assert result.status_code == 200 and len(result.json()["items"]) == 1


def test_payment_search_escapes_wildcards(db):
    _capture(db, "WB_1042")
    _capture(db, "WBX1042")
    client = TestClient(create_app(db["settings"], db["factory"]))
    result = client.get(
        f"/v1/merchants/{db['merchant']}/payments", params={"q": "WB_"}, headers=_headers(db)
    )
    assert result.status_code == 200
    assert [row["order_reference"] for row in result.json()["items"]] == ["WB_1042"]


def test_cursor_with_different_filter_is_rejected(db):
    _capture(db, "CURSOR-A")
    _capture(db, "CURSOR-B")
    client = TestClient(create_app(db["settings"], db["factory"]))
    url = f"/v1/merchants/{db['merchant']}/payments"
    first = client.get(url, params={"limit": 1, "status": "succeeded"}, headers=_headers(db))
    assert first.status_code == 200 and first.json()["next_cursor"]
    changed = client.get(
        url,
        params={"limit": 1, "status": "failed", "cursor": first.json()["next_cursor"]},
        headers=_headers(db),
    )
    assert changed.status_code == 422


def test_paging_is_stable_while_rows_are_added(db):
    _capture(db, "PAGE-A")
    _capture(db, "PAGE-B")
    _capture(db, "PAGE-C")
    client = TestClient(create_app(db["settings"], db["factory"]))
    url = f"/v1/merchants/{db['merchant']}/payments"
    first = client.get(url, params={"limit": 1}, headers=_headers(db)).json()
    with db["factory"]() as session:
        original_ids = set(session.scalars(select(Payment.id)).all())
    _capture(db, "PAGE-INSERTED")
    next_page = client.get(
        url, params={"limit": 1, "cursor": first["next_cursor"]}, headers=_headers(db)
    ).json()
    assert next_page["items"][0]["id"] in original_ids - {first["items"][0]["id"]}
    assert next_page["items"][0]["id"] != first["items"][0]["id"]


def test_payment_detail_effect_counts_for_lost_response_and_duplicates(db):
    payment_id, operation_id = _capture(db, "PAYMENT-EFFECT")
    with db["factory"].begin() as session:
        operation = session.get(Operation, operation_id)
        for index, outcome in enumerate(("network_error", "http_response"), 1):
            session.add(
                DeliveryAttempt(
                    id=new_id("dat"),
                    operation_id=operation_id,
                    merchant_id=db["merchant"],
                    organisation_id=db["org"],
                    channel="provider_http",
                    attempt_no=index,
                    outcome=outcome,
                    http_status=200 if index == 2 else None,
                    details={},
                )
            )
        session.add(
            DeliveryAttempt(
                id=new_id("dat"),
                operation_id=operation_id,
                merchant_id=db["merchant"],
                organisation_id=db["org"],
                channel="callback",
                attempt_no=3,
                outcome="applied",
                http_status=202,
                details={},
            )
        )
        operation.provider_operation_id = "processor-capture-1"
        for index, result in enumerate(("applied", "duplicate"), 1):
            session.add(
                CallbackReceipt(
                    id=new_id("cbr"),
                    event_id="provider-event-capture",
                    delivery_id=f"provider-delivery-{index}",
                    operation_id=operation_id,
                    merchant_id=db["merchant"],
                    organisation_id=db["org"],
                    result=result,
                    receipt_metadata={},
                )
            )
    client = TestClient(create_app(db["settings"], db["factory"]))
    response = client.get(
        f"/v1/merchants/{db['merchant']}/payments/{payment_id}", headers=_headers(db)
    )
    assert response.status_code == 200
    effect = response.json()["effect"]
    assert effect["http_attempts"] == 2
    assert effect["provider_operations"] == 1
    assert effect["callbacks_received"] == 2
    assert effect["duplicates_ignored"] == 1
    assert effect["journals"] == 1
    assert "used the same reference" in effect["explanation"]
    requests = [event for event in response.json()["timeline"] if event["type"] == "http_attempt"]
    assert [event["title"] for event in requests] == [
        "Processor request attempt 1.",
        "Processor request attempt 2.",
    ]


def test_payment_timeline_orders_and_links_everything(db):
    payment_id, operation_id = _capture(db, "PAYMENT-TIMELINE")
    with db["factory"].begin() as session:
        for index, result in enumerate(("applied", "duplicate")):
            session.add(
                CallbackReceipt(
                    id=new_id("cbr"),
                    event_id="provider-event-timeline",
                    delivery_id=f"delivery-timeline-{index}",
                    operation_id=operation_id,
                    merchant_id=db["merchant"],
                    organisation_id=db["org"],
                    result=result,
                    receipt_metadata={},
                )
            )
    client = TestClient(create_app(db["settings"], db["factory"]))
    payload = client.get(
        f"/v1/merchants/{db['merchant']}/payments/{payment_id}", headers=_headers(db)
    ).json()
    timeline = payload["timeline"]
    assert timeline == sorted(timeline, key=lambda event: (event["at"], event["id"]))
    assert {"command", "publish", "callback", "journal"} <= {event["type"] for event in timeline}
    assert all(event["at"] and event["title"].endswith(".") for event in timeline)
    assert any(event.get("link", {}).get("kind") == "journal" for event in timeline)


def test_payment_refundable_breakdown_and_blocked_reason(db):
    payment_id, _ = _capture(db, "REFUND-BREAKDOWN")
    with db["factory"].begin() as session:
        refund = request_refund(
            session,
            merchant_id=db["merchant"],
            payment_id=payment_id,
            amount_minor=12000,
            idempotency_key="refund-breakdown",
            correlation_id="cor_refund_breakdown",
            actor_id=None,
        )
        op_id = session.scalar(
            select(Operation.id).where(Operation.refund_id == refund["refund_id"])
        )
    with db["factory"].begin() as session:
        apply_provider_fact(
            session, operation_id=op_id, status="succeeded", correlation_id="cor_refund_success"
        )
    client = TestClient(create_app(db["settings"], db["factory"]))
    result = client.get(
        f"/v1/merchants/{db['merchant']}/payments/{payment_id}", headers=_headers(db)
    ).json()["refundable"]
    assert result["captured_minor"] == 12500
    assert result["refunded_minor"] == 12000
    assert result["refundable_minor"] == 500
    assert result["merchant_available_minor"] == 250
    assert result["max_request_minor"] == 250
    assert result["blocked_reason"] is None  # 2.50 can still be refunded
    with db["factory"].begin() as session:
        failed_refund = request_refund(
            session,
            merchant_id=db["merchant"],
            payment_id=payment_id,
            amount_minor=100,
            idempotency_key="refund-breakdown-failure",
            correlation_id="cor_refund_failed",
            actor_id=None,
        )
        failed_operation_id = session.scalar(
            select(Operation.id).where(Operation.refund_id == failed_refund["refund_id"])
        )
    with db["factory"].begin() as session:
        apply_provider_fact(
            session,
            operation_id=failed_operation_id,
            status="failed",
            failure_code="provider_declined",
            correlation_id="cor_refund_failed_result",
        )
    details = client.get(
        f"/v1/merchants/{db['merchant']}/payments/{payment_id}", headers=_headers(db)
    ).json()
    failed_view = next(
        row for row in details["refunds"] if row["refund_id"] == failed_refund["refund_id"]
    )
    assert failed_view["failure_code"] == "provider_declined"


def test_payout_can_decide_depends_on_caller(db):
    _capture(db, "PAYOUT-CAN-DECIDE")
    requester = _user(db, "payout-requester", "operator")
    reviewer = _user(db, "payout-reviewer", "reviewer")
    with db["factory"].begin() as session:
        payout = request_payout(
            session,
            merchant_id=db["merchant"],
            amount_minor=5000,
            idempotency_key="payout-can-decide",
            correlation_id="cor_payout_can_decide",
            actor_id=requester,
            key_id=None,
        )
    client = TestClient(create_app(db["settings"], db["factory"]))
    client.cookies.clear()
    _login(client, "payout-requester")
    requested = client.get(f"/v1/merchants/{db['merchant']}/payouts/{payout['payout_id']}").json()
    client.cookies.clear()
    _login(client, "payout-reviewer")
    review = client.get(f"/v1/merchants/{db['merchant']}/payouts/{payout['payout_id']}").json()
    assert requested["can_decide"] is False
    assert requested["decide_blocked_reason"].endswith(".")
    assert review["can_decide"] is True and review["decide_blocked_reason"] is None
    assert reviewer != requester
    csrf = {
        "X-CSRF-Token": client.post(
            "/v1/auth/login", json={"username": "payout-reviewer", "password": PASSWORD}
        ).json()["csrf_token"]
    }
    approved = client.post(
        f"/v1/merchants/{db['merchant']}/payouts/{payout['payout_id']}/approve",
        headers={**csrf, "Idempotency-Key": "payout-can-decide-approve"},
    )
    assert approved.status_code == 200
    assert approved.json()["decided_by"]["id"] == reviewer
    assert approved.json()["decided_at"]


def test_balances_report_payout_hold(db):
    _capture(db, "BALANCE-HOLD")
    with db["factory"].begin() as session:
        request_payout(
            session,
            merchant_id=db["merchant"],
            amount_minor=5000,
            idempotency_key="balance-hold-payout",
            correlation_id="cor_balance_hold",
            actor_id=None,
            key_id=None,
        )
    client = TestClient(create_app(db["settings"], db["factory"]))
    response = client.get(f"/v1/merchants/{db['merchant']}/balances", headers=_headers(db))
    assert response.status_code == 200
    body = response.json()
    assert body["payable_minor"] == 12250
    assert body["reserved_minor"] == 5000
    assert body["available_minor"] == 7250
    assert body["payout_hold"] == {"held": False, "reason": None, "open_exceptions": 0}


def test_running_balance_is_right_on_every_page(db):
    _capture(db, "RUNNING-BALANCE-A", 1000)
    _capture(db, "RUNNING-BALANCE-B", 2000)
    client = TestClient(create_app(db["settings"], db["factory"]))
    account = client.get(f"/v1/merchants/{db['merchant']}/accounts", headers=_headers(db)).json()
    clearing = next(row for row in account["items"] if row["code"] == "provider_clearing")
    url = f"/v1/merchants/{db['merchant']}/accounts/{clearing['id']}/postings"
    page = client.get(url, params={"limit": 1}, headers=_headers(db)).json()
    values = list(page["items"])
    while page["next_cursor"]:
        page = client.get(
            url, params={"limit": 1, "cursor": page["next_cursor"]}, headers=_headers(db)
        ).json()
        values.extend(page["items"])
    assert [item["running_balance_minor"] for item in values] == [1000, 3000]
    assert values[-1]["running_balance_minor"] == clearing["balance_minor"]


def test_trial_balance_canonical_and_as_of(db):
    payment_id, _ = _capture(db, "TRIAL-CANONICAL")
    with db["factory"].begin() as session:
        refund = request_refund(
            session,
            merchant_id=db["merchant"],
            payment_id=payment_id,
            amount_minor=2500,
            idempotency_key="trial-canonical-refund",
            correlation_id="cor_trial_refund",
            actor_id=None,
        )
        refund_op = session.scalar(
            select(Operation.id).where(Operation.refund_id == refund["refund_id"])
        )
    with db["factory"].begin() as session:
        apply_provider_fact(
            session,
            operation_id=refund_op,
            status="succeeded",
            correlation_id="cor_trial_refund_ok",
        )
    requester = _user(db, "trial-requester", "operator")
    reviewer = _user(db, "trial-reviewer", "reviewer")
    with db["factory"].begin() as session:
        payout = request_payout(
            session,
            merchant_id=db["merchant"],
            amount_minor=9750,
            idempotency_key="trial-canonical-payout",
            correlation_id="cor_trial_payout",
            actor_id=requester,
            key_id=None,
        )
        decide_payout(
            session,
            merchant_id=db["merchant"],
            payout_id=payout["payout_id"],
            reviewer_id=reviewer,
            approve=True,
            reason=None,
            correlation_id="cor_trial_approve",
            idempotency_key="trial-approve",
        )
        payout_op = session.scalar(
            select(Operation.id).where(Operation.payout_id == payout["payout_id"])
        )
    with db["factory"].begin() as session:
        apply_provider_fact(
            session,
            operation_id=payout_op,
            status="succeeded",
            correlation_id="cor_trial_payout_ok",
        )
    client = TestClient(create_app(db["settings"], db["factory"]))
    result = client.get(
        f"/v1/merchants/{db['merchant']}/trial-balance", headers=_headers(db)
    ).json()
    assert result["balanced"] is True
    assert (result["total_debit_minor"], result["total_credit_minor"]) == (24750, 24750)
    assert (result["journal_count"], result["posting_count"]) == (3, 7)
    earlier = client.get(
        f"/v1/merchants/{db['merchant']}/trial-balance",
        params={"as_of": (datetime.now(UTC) - timedelta(days=1)).isoformat()},
        headers=_headers(db),
    ).json()
    assert earlier["journal_count"] == 0 and earlier["total_debit_minor"] == 0


def test_journal_export_csv_and_json_escape_and_bounds(db):
    with db["factory"].begin() as session:
        payment = Payment(
            id=new_id("pay"),
            organisation_id=db["org"],
            merchant_id=db["merchant"],
            order_reference="EXPORT-FORMULA",
            amount_minor=100,
            currency="GBP",
            payment_method="sim_success",
            fee_minor=2,
            fee_rule="2_percent_half_up_v1",
        )
        session.add(payment)
        session.flush()
        operation = Operation(
            id=new_id("op"),
            organisation_id=db["org"],
            merchant_id=db["merchant"],
            payment_id=payment.id,
            provider_reference="cap_export_formula",
            kind="capture",
            amount_minor=100,
            currency="GBP",
        )
        session.add(operation)
        session.flush()
        journal_id = post_capture(
            session,
            organisation_id=db["org"],
            merchant_id=db["merchant"],
            operation_id=operation.id,
            event_reference='=HYPERLINK("https://invalid")',
            currency="GBP",
            amount_minor=100,
        )
        journal = session.get(Journal, journal_id)
        journal_at = journal.created_at
    client = TestClient(create_app(db["settings"], db["factory"]))
    base = f"/v1/merchants/{db['merchant']}/journals/export"
    query = {
        "from": (journal_at - timedelta(seconds=1)).isoformat(),
        "to": (journal_at + timedelta(seconds=1)).isoformat(),
    }
    csv_result = client.get(base, params={**query, "format": "csv"}, headers=_headers(db))
    json_result = client.get(base, params={**query, "format": "json"}, headers=_headers(db))
    assert csv_result.status_code == json_result.status_code == 200
    assert "Content-Disposition" in csv_result.headers
    assert "'=HYPERLINK" in csv_result.text
    assert json_result.json()["items"][0]["event_reference"].startswith("'=")
    too_wide = client.get(
        base,
        params={"format": "json", "from": "2000-01-01T00:00:00Z", "to": "2030-01-01T00:00:00Z"},
        headers=_headers(db),
    )
    assert too_wide.status_code == 422


def test_activity_reports_outbox_queues_and_unknowns(db):
    _, operation_id = _capture(db, "ACTIVITY-UNKNOWN", status="unknown")
    client = TestClient(create_app(db["settings"], db["factory"]))
    response = client.get(f"/v1/merchants/{db['merchant']}/activity", headers=_headers(db))
    assert response.status_code == 200
    body = response.json()
    assert body["outbox"]["pending"] >= 1
    assert body["outbox"]["oldest_seconds"] is not None
    assert all("available" in queue for queue in body["queues"])
    assert body["operations"]["unknown"] == 1
    assert any(item["operation_id"] == operation_id for item in body["items"])
    assert "ok" in body["invariants"]


def test_activity_when_broker_is_down(db):
    settings = db["settings"].model_copy(
        update={"rabbitmq_host": "127.0.0.1", "rabbitmq_port": 9, "rabbitmq_timeout_seconds": 0.2}
    )
    client = TestClient(create_app(settings, db["factory"]))
    response = client.get(f"/v1/merchants/{db['merchant']}/activity", headers=_headers(db))
    assert response.status_code == 200
    assert response.json()["queues"]
    assert all(
        queue["available"] is False and queue["messages"] is None
        for queue in response.json()["queues"]
    )


def test_dead_letter_redrive_records_reason_and_user(db):
    _, operation_id = _capture(db, "REDRIVE-ACCEPTED", status="processing")
    with db["factory"].begin() as session:
        session.add(
            DeadLetter(
                id=new_id("dlt"),
                event_id=new_id("evt"),
                operation_id=operation_id,
                merchant_id=db["merchant"],
                organisation_id=db["org"],
                reason="poison_message",
                envelope={"safe": True},
            )
        )
        dead_letter_id = session.scalar(
            select(DeadLetter.id).where(DeadLetter.operation_id == operation_id)
        )
    client, user_id, csrf = _owned_client(db, "operator", "redrive-operator")
    response = client.post(
        f"/v1/merchants/{db['merchant']}/dead-letters/{dead_letter_id}/redrive",
        json={"reason": "Verified the original event and retried it."},
        headers=csrf,
    )
    assert response.status_code == 200 and response.json()["status"] == "queued"
    with db["factory"]() as session:
        audit = session.scalar(
            select(AuditEvent).where(AuditEvent.action == "dead_letter.redriven")
        )
        assert audit.actor_id == user_id
        assert audit.reason == "Verified the original event and retried it."


def test_me_returns_csrf_after_reload_and_permissions(db):
    _, user_id, _ = _owned_client(db, "owner", "me-owner")
    client = TestClient(create_app(db["settings"], db["factory"]))
    login = client.post("/v1/auth/login", json={"username": "me-owner", "password": PASSWORD})
    token = login.json()["csrf_token"]
    reloaded = client.get("/v1/auth/me")
    assert reloaded.status_code == 200
    body = reloaded.json()
    assert body["csrf_token"] == token
    assert body["memberships"][0]["merchant_name"] == "Test merchant"
    assert set(body["memberships"][0]["permissions"]) == {
        "read",
        "members.manage",
        "keys.manage",
        "demo.run",
        "deadletters.redrive",
    }
    with db["factory"]() as session:
        row = session.scalar(select(UserSession).where(UserSession.user_id == user_id))
        assert row.csrf_digest != token.encode()


@pytest.mark.parametrize(
    ("role", "expected"),
    [
        (
            "operator",
            {
                "read",
                "payments.create",
                "refunds.request",
                "payouts.request",
                "statements.import",
                "exceptions.investigate",
                "deadletters.redrive",
                "demo.run",
            },
        ),
        ("reviewer", {"read", "payouts.decide", "exceptions.resolve", "demo.run"}),
        ("viewer", {"read"}),
    ],
)
def test_me_lists_the_permissions_of_each_role(db, role, expected):
    client, _, _ = _owned_client(db, role, f"me-{role}")
    membership = client.get("/v1/auth/me").json()["memberships"][0]
    assert set(membership["permissions"]) == expected


def test_members_create_change_remove_and_last_owner(db):
    client, owner_id, csrf = _owned_client(db, "owner", "member-owner")
    base = f"/v1/merchants/{db['merchant']}/members"
    created = client.post(base, json={"username": "member-new", "role": "operator"}, headers=csrf)
    assert created.status_code == 201 and created.json()["initial_password"]
    user_id = created.json()["user_id"]
    member_client = TestClient(create_app(db["settings"], db["factory"]))
    member_login = member_client.post(
        "/v1/auth/login",
        json={"username": "member-new", "password": created.json()["initial_password"]},
    )
    assert member_login.status_code == 200
    changed = client.patch(f"{base}/{user_id}", json={"role": "viewer"}, headers=csrf)
    assert changed.status_code == 200 and changed.json()["role"] == "viewer"
    denied = member_client.post(
        f"/v1/merchants/{db['merchant']}/payments",
        json={
            "order_reference": "ROLE-CHANGED",
            "amount_minor": 100,
            "currency": "GBP",
            "payment_method": "sim_success",
        },
        headers={"Idempotency-Key": "role-changed"},
    )
    assert denied.status_code == 403
    listed = client.get(base).json()["items"]
    assert any(row["user_id"] == user_id for row in listed)
    removed = client.delete(f"{base}/{user_id}", headers=csrf)
    assert removed.status_code == 200 and removed.json() == {
        "user_id": user_id,
        "status": "revoked",
    }
    assert member_client.get("/v1/auth/me").json()["memberships"] == []
    last_owner = client.delete(f"{base}/{owner_id}", headers=csrf)
    assert last_owner.status_code == 409
    assert last_owner.json()["error"]["code"] == "last_owner_required"
    assert "at least one" in last_owner.json()["error"]["message"].lower()


def test_api_key_secret_shown_once_and_rotation_revokes_old(db):
    client, _, csrf = _owned_client(db, "owner", "key-owner")
    base = f"/v1/merchants/{db['merchant']}/api-keys"
    created = client.post(base, json={"label": "dashboard key", "scopes": ["read"]}, headers=csrf)
    assert created.status_code == 201 and created.json()["secret"]
    old_secret, key_id = created.json()["secret"], created.json()["id"]
    listed = client.get(base).json()["items"]
    assert all("secret" not in row for row in listed)
    rotated = client.post(f"{base}/{key_id}/rotate", headers=csrf)
    assert rotated.status_code == 201 and rotated.json()["secret"] != old_secret
    balance_url = f"/v1/merchants/{db['merchant']}/balances"
    client.cookies.clear()
    assert client.get(balance_url, headers=_headers(db, old_secret)).status_code == 401
    new_secret = rotated.json()["secret"]
    assert client.get(balance_url, headers=_headers(db, new_secret)).status_code == 200
    client.cookies.clear()
    csrf = _login(client, "key-owner")
    revoked = client.post(f"{base}/{rotated.json()['id']}/revoke", headers=csrf)
    assert revoked.status_code == 200
    client.cookies.clear()
    assert client.get(balance_url, headers=_headers(db, new_secret)).status_code == 401


def test_key_scopes_cannot_exceed_allowed_list(db):
    client, _, csrf = _owned_client(db, "owner", "scope-owner")
    response = client.post(
        f"/v1/merchants/{db['merchant']}/api-keys",
        json={"label": "too broad", "scopes": ["read", "exceptions.resolve"]},
        headers=csrf,
    )
    assert response.status_code == 409
    assert response.json()["error"]["code"] == "key_scope_not_allowed"
    assert response.json()["error"]["message"]


def test_audit_filters_and_redaction(db):
    client, owner_id, csrf = _owned_client(db, "owner", "audit-owner")
    key = client.post(
        f"/v1/merchants/{db['merchant']}/api-keys",
        json={"label": "audit test", "scopes": ["read"]},
        headers=csrf,
    )
    assert key.status_code == 201
    with db["factory"].begin() as session:
        event = AuditEvent(
            id=new_id("aud"),
            organisation_id=db["org"],
            merchant_id=db["merchant"],
            actor_type="user",
            actor_id=owner_id,
            action="audit.sanitization",
            object_type="api_key",
            object_id=key.json()["id"],
            correlation_id="cor_audit_redaction",
            details={"access_token": "never-return-this", "label": "audit test"},
        )
        session.add(event)
        event_id = event.id
    response = client.get(
        f"/v1/merchants/{db['merchant']}/audit",
        params={
            "actor": "audit-owner",
            "action": "audit.sanitization",
            "object_id": key.json()["id"],
        },
    )
    assert response.status_code == 200
    assert response.json()["items"][0]["id"] == event_id
    assert response.json()["items"][0]["actor"]["id"] == owner_id
    assert response.json()["items"][0]["details"]["access_token"] == "[redacted]"
    assert "never-return-this" not in response.text


def test_sse_delivers_change_and_resumes_after_last_event_id(db):
    settings = db["settings"].model_copy(
        update={"event_stream_max_seconds": 0.03, "event_stream_heartbeat_seconds": 0.005}
    )
    client, _, _ = _owned_client(db, "viewer", "events-viewer")
    first_time = datetime.now(UTC)
    first_id = _audit(db, at=first_time)
    stream_client = TestClient(create_app(settings, db["factory"]))
    _login(stream_client, "events-viewer")
    with stream_client.stream("GET", f"/v1/merchants/{db['merchant']}/events") as response:
        first_body = "\n".join(response.iter_lines())
    assert response.status_code == 200, response.text
    assert "event: change" in first_body and f"id: {first_id}" in first_body
    second_id = _audit(db, at=first_time + timedelta(seconds=1))
    with stream_client.stream(
        "GET",
        f"/v1/merchants/{db['merchant']}/events",
        headers={"Last-Event-ID": first_id},
    ) as response:
        resumed_body = "\n".join(response.iter_lines())
    assert f"id: {second_id}" in resumed_body
    assert f"id: {first_id}" not in resumed_body


def test_sse_ends_when_session_is_revoked(db):
    settings = db["settings"].model_copy(
        update={"event_stream_max_seconds": 5, "event_stream_heartbeat_seconds": 0.01}
    )
    user_id = _user(db, "events-session-revoke", "viewer")
    client = TestClient(create_app(settings, db["factory"]))
    _login(client, "events-session-revoke")
    with client.stream("GET", f"/v1/merchants/{db['merchant']}/events") as response:
        lines = iter(response.iter_lines())
        next(lines)
        with db["factory"].begin() as session:
            row = session.scalar(select(UserSession).where(UserSession.user_id == user_id))
            row.revoked_at = datetime.now(UTC)
        body = "\n".join([line for line in lines if line])
    assert '"reason":"session"' in body


def test_sse_ends_when_membership_is_removed(db):
    settings = db["settings"].model_copy(
        update={"event_stream_max_seconds": 5, "event_stream_heartbeat_seconds": 0.01}
    )
    user_id = _user(db, "events-membership-revoke", "viewer")
    client = TestClient(create_app(settings, db["factory"]))
    _login(client, "events-membership-revoke")
    with client.stream("GET", f"/v1/merchants/{db['merchant']}/events") as response:
        lines = iter(response.iter_lines())
        next(lines)
        with db["factory"].begin() as session:
            membership = session.scalar(
                select(Membership).where(
                    Membership.user_id == user_id, Membership.merchant_id == db["merchant"]
                )
            )
            membership.revoked_at = datetime.now(UTC)
        body = "\n".join([line for line in lines if line])
    assert '"reason":"membership"' in body


def test_sse_idle_clients_hold_no_database_connection(db):
    settings = db["settings"].model_copy(
        update={"event_stream_max_seconds": 5, "event_stream_heartbeat_seconds": 0.1}
    )
    _user(db, "events-idle", "viewer")
    app = create_app(settings, db["factory"])
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]
    server = uvicorn.Server(
        uvicorn.Config(app, host="127.0.0.1", port=port, log_level="critical", access_log=False)
    )
    server_thread = Thread(target=server.run, name="ledgerflow-sse-test-server", daemon=True)
    server_thread.start()
    deadline = time.monotonic() + 5
    while not server.started and server_thread.is_alive() and time.monotonic() < deadline:
        Event().wait(0.01)
    assert server.started, "the loopback test server did not start"
    engine = db["engine"]
    try:
        with httpx.Client(base_url=f"http://127.0.0.1:{port}", timeout=3) as client:
            login = client.post(
                "/v1/auth/login",
                json={"username": "events-idle", "password": PASSWORD},
            )
            assert login.status_code == 200
            with client.stream("GET", f"/v1/merchants/{db['merchant']}/events") as response:
                lines = iter(response.iter_lines())
                heartbeat = next(lines)
                assert heartbeat == ": connected"
                Event().wait(0.5)
                assert engine.pool.checkedout() == 0
                assert app.state.sync_worker_limiter.borrowed_tokens == 0
    finally:
        server.should_exit = True
        server_thread.join(timeout=5)
    assert not server_thread.is_alive()


def test_sse_capacity_limit(db):
    settings = db["settings"].model_copy(
        update={
            "event_stream_capacity": 1,
            "event_stream_max_seconds": 2,
            "event_stream_heartbeat_seconds": 0.05,
        }
    )
    client, _, _ = _owned_client(db, "viewer", "events-capacity")
    app = create_app(settings, db["factory"])
    client = TestClient(app)
    _login(client, "events-capacity")
    gate = app.state.event_stream_gate
    assert gate.acquire(blocking=False)
    try:
        with client.stream("GET", f"/v1/merchants/{db['merchant']}/events") as response:
            body = "\n".join(response.iter_lines())
        assert response.status_code == 200
        assert '"reason":"capacity"' in body
    finally:
        gate.release()


def test_lists_do_not_run_queries_per_row(db):
    for index in range(10):
        _capture(db, f"BATCH-PAYMENT-{index}")
    client = TestClient(create_app(db["settings"], db["factory"]))
    statements: list[str] = []
    from sqlalchemy import event

    def record(_conn, _cursor, statement, _parameters, _context, _executemany):
        statements.append(statement)

    event.listen(db["engine"], "before_cursor_execute", record)
    try:
        response = client.get(
            f"/v1/merchants/{db['merchant']}/payments", params={"limit": 10}, headers=_headers(db)
        )
    finally:
        event.remove(db["engine"], "before_cursor_execute", record)
    assert response.status_code == 200 and len(response.json()["items"]) == 10
    assert len(statements) <= 8


def test_every_merchant_route_is_in_role_matrix():
    from ledgerflow.auth.authorization import ROUTE_PERMISSIONS

    app = create_app()
    merchant_operations = {
        operation["operationId"]
        for path, item in app.openapi()["paths"].items()
        if path.startswith("/v1/merchants/")
        for operation in item.values()
        if isinstance(operation, dict)
        if "operationId" in operation
    }
    assert merchant_operations
    assert merchant_operations <= set(ROUTE_PERMISSIONS)


def test_new_routes_are_cross_tenant_404(db):
    with db["factory"].begin() as session:
        foreign = Merchant(id=new_id("mer"), organisation_id=db["org"], name="Foreign merchant")
        session.add(foreign)
        session.flush()
        foreign_id = foreign.id
    client = TestClient(create_app(db["settings"], db["factory"]))
    paths = [
        "overview",
        "payments",
        "balances",
        "accounts",
        "journals",
        "activity",
        "dead-letters",
        "members",
        "api-keys",
        "audit",
        "events",
    ]
    for path in paths:
        response = client.get(f"/v1/merchants/{foreign_id}/{path}", headers=_headers(db))
        assert response.status_code == 404, (path, response.text)


def test_openapi_covers_dashboard_contract():
    schema = create_app().openapi()
    expected = {
        ("get", "/v1/merchants/{merchant_id}/overview"),
        ("get", "/v1/merchants/{merchant_id}/payments"),
        ("get", "/v1/merchants/{merchant_id}/payments/{payment_id}"),
        ("get", "/v1/merchants/{merchant_id}/accounts"),
        ("get", "/v1/merchants/{merchant_id}/activity"),
        ("get", "/v1/merchants/{merchant_id}/members"),
        ("get", "/v1/merchants/{merchant_id}/api-keys"),
        ("get", "/v1/merchants/{merchant_id}/audit"),
        ("get", "/v1/merchants/{merchant_id}/events"),
    }
    found = {(method, path) for path, item in schema["paths"].items() for method in item}
    assert expected <= found
    assert schema["paths"]["/v1/merchants/{merchant_id}/events"]["get"]["responses"]["200"][
        "content"
    ]["text/event-stream"]


def test_slow_row_lock_does_not_block_other_requests(db):
    _capture(db, "SLOW-LOCK")
    requester = _user(db, "lock-requester", "operator")
    reviewer = _user(db, "lock-reviewer", "reviewer")
    with db["factory"].begin() as session:
        payout = request_payout(
            session,
            merchant_id=db["merchant"],
            amount_minor=5000,
            idempotency_key="slow-lock-payout",
            correlation_id="cor_slow_lock",
            actor_id=requester,
            key_id=None,
        )
    payout_id = payout["payout_id"]
    app = create_app(db["settings"], db["factory"])
    client = TestClient(app)
    csrf = _login(client, "lock-reviewer")
    locked = db["factory"]()
    locked.execute(select(Payout).where(Payout.id == payout_id).with_for_update()).scalar_one()
    pool = ThreadPoolExecutor(max_workers=1)
    try:
        task = pool.submit(
            client.post,
            f"/v1/merchants/{db['merchant']}/payouts/{payout_id}/approve",
            headers={**csrf, "Idempotency-Key": "slow-lock-approve"},
        )
        time.sleep(0.1)
        started = time.perf_counter()
        live = client.get("/health/live")
        elapsed = time.perf_counter() - started
        assert live.status_code == 200 and elapsed < 0.5
    finally:
        locked.rollback()
        locked.close()
    result = task.result(timeout=5)
    pool.shutdown(wait=True)
    assert result.status_code == 200
    assert reviewer != requester


def test_no_database_handler_is_async():
    from ledgerflow.api.financial import router as financial_router
    from ledgerflow.api.payments import router as payment_router
    from ledgerflow.api.settings import router as settings_router

    route_groups = (payment_router, financial_router, settings_router)
    targets = {
        "createPayment",
        "requestRefund",
        "requestPayout",
        "rejectPayout",
        "createMember",
        "updateMember",
        "removeMember",
    }
    handlers = [
        route.endpoint
        for group in route_groups
        for route in group.routes
        if isinstance(route, APIRoute) and route.operation_id in targets
    ]
    assert len(handlers) == 7
    assert all(not inspect.iscoroutinefunction(handler) for handler in handlers)


def test_two_owners_cannot_remove_each_other(db):
    first = _user(db, "owner-race-a", "owner")
    second = _user(db, "owner-race-b", "owner")
    barrier = Barrier(2)

    def remove(target: str, actor_id: str):
        barrier.wait(timeout=5)
        try:
            with db["factory"].begin() as session:
                remove_member(
                    session,
                    merchant_id=db["merchant"],
                    user_id=target,
                    actor_id=actor_id,
                    correlation_id="cor_owner_race",
                )
            return "removed"
        except LookupError:
            return "not_found"
        except DomainConflict as conflict:
            return conflict.code

    with ThreadPoolExecutor(max_workers=2) as pool:
        outcomes = list(pool.map(lambda pair: remove(*pair), ((first, second), (second, first))))
    with db["factory"]() as session:
        owners = list(
            session.scalars(
                select(Membership).where(
                    Membership.merchant_id == db["merchant"],
                    Membership.role == "owner",
                    Membership.revoked_at.is_(None),
                )
            ).all()
        )
    assert len(owners) == 1
    assert outcomes.count("removed") == 1


def test_api_key_cannot_investigate_or_resolve(db):
    from ledgerflow.auth.authorization import KEY_FORBIDDEN_PERMISSIONS

    assert {
        "investigate",
        "resolve",
        "exceptions.investigate",
        "exceptions.resolve",
    } <= KEY_FORBIDDEN_PERMISSIONS
    client = TestClient(create_app(db["settings"], db["factory"]))
    investigate = client.post(
        f"/v1/merchants/{db['merchant']}/reconciliation-runs", headers=_headers(db)
    )
    resolve = client.post(
        f"/v1/merchants/{db['merchant']}/exceptions/exception-demo/resolve",
        headers=_headers(db),
    )
    assert investigate.status_code == resolve.status_code == 403


def test_reviewer_cannot_reject_own_request(db):
    _capture(db, "SELF-REJECT-PAYOUT")
    requester = _user(db, "self-reject-reviewer", "reviewer")
    with db["factory"].begin() as session:
        payout = request_payout(
            session,
            merchant_id=db["merchant"],
            amount_minor=2000,
            idempotency_key="self-reject-payout",
            correlation_id="cor_self_reject",
            actor_id=requester,
            key_id=None,
        )
    client = TestClient(create_app(db["settings"], db["factory"]))
    csrf = _login(client, "self-reject-reviewer")
    response = client.post(
        f"/v1/merchants/{db['merchant']}/payouts/{payout['payout_id']}/reject",
        json={"reason": "I cannot review my own request."},
        headers={**csrf, "Idempotency-Key": "self-reject-decision"},
    )
    assert response.status_code == 409
    assert response.json()["error"]["code"] == "self_rejection_forbidden"
    assert "cannot reject" in response.json()["error"]["message"].lower()


def test_no_two_routes_share_method_and_path():
    from ledgerflow.api.activity import router as activity_router
    from ledgerflow.api.auth import router as auth_router
    from ledgerflow.api.callbacks import router as callbacks_router
    from ledgerflow.api.dashboard import router as dashboard_router
    from ledgerflow.api.events import router as events_router
    from ledgerflow.api.financial import router as financial_router
    from ledgerflow.api.health import router as health_router
    from ledgerflow.api.ledger import router as ledger_router
    from ledgerflow.api.operations import router as operations_router
    from ledgerflow.api.payments import router as payment_router
    from ledgerflow.api.reconciliation import router as reconciliation_router
    from ledgerflow.api.settings import router as settings_router

    routers = (
        activity_router,
        auth_router,
        callbacks_router,
        dashboard_router,
        events_router,
        financial_router,
        health_router,
        ledger_router,
        operations_router,
        payment_router,
        reconciliation_router,
        settings_router,
    )
    pairs = [
        (method, path)
        for route_group in routers
        for route in route_group.routes
        if isinstance(route, APIRoute)
        for path in [route.path]
        for method in (route.methods or set())
        if method not in {"HEAD", "OPTIONS"}
    ]
    assert len(pairs) == len(set(pairs))
