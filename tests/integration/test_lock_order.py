"""Every writer that applies a provider fact locks accounts before the operation."""

import time
from concurrent.futures import ThreadPoolExecutor
from threading import Event

import httpx
import pytest
from sqlalchemy import select, text
from tests.integration.test_milestone_three_required import (
    _capture,
    _decide,
    _request_payout,
    _request_refund,
    _user,
)
from tests.integration.test_milestone_two_callbacks import _callback

from ledgerflow.domain.financial import lock_merchant_accounts
from ledgerflow.domain.payments import submit_payment
from ledgerflow.domain.transitions import apply_provider_fact
from ledgerflow.persistence.models import Operation, Payout, Refund
from ledgerflow.workers.processor import _mark_unknown
from ledgerflow.workers.provider import resolve_provider_operation
from ledgerflow.workers.scheduler import recheck_operation

pytestmark = pytest.mark.integration


def _operation(db) -> Operation:
    _capture(db, "LOCK-ORDER-FIRST")  # the first capture creates the account rows
    with db["factory"].begin() as session:
        _, body = submit_payment(
            session,
            merchant_id=db["merchant"],
            idempotency_key="lock-order",
            order_reference="LOCK-ORDER",
            amount_minor=12500,
            currency="GBP",
            payment_method="sim_success",
            correlation_id="cor_lock_order",
        )
        return session.get(Operation, body["operation_id"])


def _wait_for_blocked_backend(db) -> None:
    deadline = time.monotonic() + 10
    with db["factory"]() as session:
        while time.monotonic() < deadline:
            blocked = session.scalar(
                text(
                    "SELECT count(*) FROM pg_stat_activity WHERE datname = current_database() "
                    "AND wait_event_type = 'Lock'"
                )
            )
            session.rollback()
            if blocked:
                return
            time.sleep(0.02)
    raise AssertionError("no backend waited for the account lock")


@pytest.mark.parametrize("path", ["fact", "callback", "mark_unknown", "resolver", "scheduler"])
def test_operation_is_not_locked_while_waiting_for_accounts(db, path):
    operation = _operation(db)
    factory, settings = db["factory"], db["settings"]
    accounts_held, provider_called = Event(), Event()

    def respond(_: httpx.Request) -> httpx.Response:
        # The attempt is already recorded here, so the next lock is the one that applies the result.
        provider_called.set()
        assert accounts_held.wait(10)
        body = {
            "reference": operation.provider_reference,
            "provider_operation_id": "po_test_1",
            "kind": "capture",
            "status": "succeeded",
            "failure_code": None,
            "merchant_id": db["merchant"],
            "amount_minor": 12500,
            "currency": "GBP",
            "original_reference": None,
            "effective_at": "2026-01-15T09:00:00Z",
            "recorded_at": "2026-01-15T09:00:00Z",
        }
        return httpx.Response(200 if path == "resolver" else 503, json=body)

    provider = httpx.Client(transport=httpx.MockTransport(respond))

    def fact():
        with factory.begin() as session:
            return apply_provider_fact(
                session, operation_id=operation.id, status="succeeded", correlation_id="cor_fact"
            )

    actions = {
        "fact": fact,
        "callback": lambda: _callback(
            db,
            db["merchant"],
            operation,
            event_id="evt_lock_order",
            delivery_id="dlv_lock_order",
            kind="capture",
            status="succeeded",
        ).raise_for_status(),
        "mark_unknown": lambda: _mark_unknown(factory, operation.id, "cor_unknown"),
        "resolver": lambda: resolve_provider_operation(
            factory, provider, operation.id, settings, "cor_resolver"
        ),
        "scheduler": lambda: recheck_operation(factory, provider, operation.id, settings),
    }
    with ThreadPoolExecutor(max_workers=1) as pool:
        running = None
        if path in {"resolver", "scheduler"}:
            running = pool.submit(actions[path])
            assert provider_called.wait(10)
        with factory.begin() as holder:
            lock_merchant_accounts(holder, db["merchant"])
            accounts_held.set()
            running = running or pool.submit(actions[path])
            _wait_for_blocked_backend(db)
            with factory.begin() as probe:
                assert probe.scalar(
                    select(Operation.id)
                    .where(Operation.id == operation.id)
                    .with_for_update(nowait=True)
                )
        running.result(timeout=10)


def test_unknown_reaches_refund_and_payout_status(db):
    payment_id, _ = _capture(db, "UNKNOWN-PARENT")
    refund_id = _request_refund(db, payment_id, 1000, "unknown-refund")["refund_id"]
    payout_id = _request_payout(db, 1000, "unknown-payout", _user(db, "asker"))["payout_id"]
    _decide(db, payout_id, _user(db, "checker", "reviewer"), True, "unknown-approve")
    with db["factory"].begin() as session:
        for column, parent in ((Operation.refund_id, refund_id), (Operation.payout_id, payout_id)):
            apply_provider_fact(
                session,
                operation_id=session.scalar(select(Operation.id).where(column == parent)),
                status="unknown",
                correlation_id="cor_unknown_parent",
            )
    with db["factory"]() as session:
        assert session.get(Refund, refund_id).status == "unknown"
        assert session.get(Payout, payout_id).status == "unknown"
