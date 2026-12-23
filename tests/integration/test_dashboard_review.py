"""Dashboard API defects found in review: each test failed before its fix."""

from __future__ import annotations

import threading
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta

import httpx
import pytest
import uvicorn
from fastapi.testclient import TestClient
from sqlalchemy import select, text
from tests.integration.test_dashboard_api import _audit, _capture, _headers, _user

from ledgerflow.api.app import create_app
from ledgerflow.auth.keys import issue_key
from ledgerflow.domain.financial import request_refund
from ledgerflow.ids import new_id
from ledgerflow.persistence.db import make_engine, make_session_factory
from ledgerflow.persistence.models import ApiKey, AuditEvent, Payment

pytestmark = pytest.mark.integration


class _Server:
    """A real server: streams and thread starvation do not show in the in-process client."""

    def __init__(self, app):
        self.server = uvicorn.Server(
            uvicorn.Config(app, host="127.0.0.1", port=0, log_level="error")
        )
        self.thread = threading.Thread(target=self.server.run, daemon=True)

    def __enter__(self) -> str:
        self.thread.start()
        deadline = time.monotonic() + 20
        while not self.server.started:
            assert time.monotonic() < deadline and self.thread.is_alive()
            time.sleep(0.02)
        return f"http://127.0.0.1:{self.server.servers[0].sockets[0].getsockname()[1]}"

    def __exit__(self, *_exc) -> None:
        self.server.should_exit = True
        self.server.force_exit = True
        self.thread.join(timeout=20)


@contextmanager
def _browser(app, username: str):
    # Shorter than the 15 s heartbeat, so an event that never comes fails the test.
    with _Server(app) as base, httpx.Client(base_url=base, timeout=10) as client:
        response = client.post(
            "/v1/auth/login",
            json={"username": username, "password": "dashboard-test-password-123"},
        )
        assert response.status_code == 200, response.text
        yield client


def _read_until(lines, needle: str) -> list[str]:
    seen: list[str] = []
    for line in lines:
        seen.append(line)
        if needle in line:
            return seen
    raise AssertionError(f"stream ended without {needle}: {seen}")


def test_new_stream_starts_at_now_not_at_the_beginning_of_history(db):
    old = _audit(db, action="old.changed", at=datetime.now(UTC) - timedelta(hours=1))
    _user(db, "review-stream-start", "viewer")
    with (
        _browser(create_app(db["settings"], db["factory"]), "review-stream-start") as client,
        client.stream("GET", f"/v1/merchants/{db['merchant']}/events") as response,
    ):
        lines = response.iter_lines()
        next(lines)
        fresh = _audit(db, action="fresh.changed")
        seen = _read_until(lines, fresh)
    assert not any(old in line for line in seen)


def test_event_whose_transaction_commits_late_is_still_delivered(db):
    """created_at is the start of the transaction, so a slow one commits behind the cursor."""
    _user(db, "review-stream-late", "viewer")
    with (
        _browser(create_app(db["settings"], db["factory"]), "review-stream-late") as client,
        client.stream("GET", f"/v1/merchants/{db['merchant']}/events") as response,
    ):
        lines = response.iter_lines()
        next(lines)
        with db["factory"]() as slow:
            slow.execute(text("SELECT now()"))
            slow.add(
                AuditEvent(
                    id="aud_committed_late",
                    organisation_id=db["org"],
                    merchant_id=db["merchant"],
                    actor_type="system",
                    actor_id="test",
                    action="late.changed",
                    object_type="test",
                    object_id="object-1",
                    correlation_id="cor_late",
                    details={},
                )
            )
            slow.flush()
            quick = _audit(db, action="quick.changed")
            _read_until(lines, quick)
            slow.commit()
        _read_until(lines, "aud_committed_late")


def test_streams_of_clients_that_left_free_their_place(db):
    settings = db["settings"].model_copy(update={"event_stream_capacity": 2})
    _user(db, "review-stream-leave", "viewer")
    url = f"/v1/merchants/{db['merchant']}/events"
    with _browser(create_app(settings, db["factory"]), "review-stream-leave") as client:
        for _ in range(6):
            with client.stream("GET", url) as response:
                assert response.status_code == 200
        deadline = time.monotonic() + 10
        while True:
            with client.stream("GET", url) as response:
                if "capacity" not in "".join(
                    line for _, line in zip(range(2), response.iter_lines(), strict=False)
                ):
                    break
            assert time.monotonic() < deadline, "places of closed streams were never freed"


def test_partial_refund_is_offered_while_the_fee_lowers_available_funds(db):
    """The first refund of the demonstration: 125.00 captured, 122.50 available."""
    payment_id, _ = _capture(db)
    client = TestClient(create_app(db["settings"], db["factory"]))
    view = client.get(f"/v1/merchants/{db['merchant']}/payments/{payment_id}", headers=_headers(db))
    refundable = view.json()["refundable"]
    assert refundable["refundable_minor"] == 12500
    assert refundable["max_request_minor"] == 12250
    assert refundable.get("blocked_reason") is None

    with db["factory"].begin() as session:
        request_refund(
            session,
            merchant_id=db["merchant"],
            payment_id=payment_id,
            amount_minor=12250,
            idempotency_key="review-refund-all",
            correlation_id="cor_review_refund",
            actor_id=None,
        )
    view = client.get(f"/v1/merchants/{db['merchant']}/payments/{payment_id}", headers=_headers(db))
    refundable = view.json()["refundable"]
    assert refundable["max_request_minor"] == 0 and refundable["blocked_reason"]


def test_explanation_matches_what_happened(db):
    payment_id, _ = _capture(db)
    client = TestClient(create_app(db["settings"], db["factory"]))
    url = f"/v1/merchants/{db['merchant']}/payments/{payment_id}"
    effect = client.get(url, headers=_headers(db)).json()["effect"]
    assert effect["duplicates_ignored"] == 0
    assert "uplicate" not in effect["explanation"] and "etr" not in effect["explanation"]
    waiting, _ = _capture(db, "REVIEW-UNKNOWN", status="unknown")
    url = f"/v1/merchants/{db['merchant']}/payments/{waiting}"
    effect = client.get(url, headers=_headers(db)).json()["effect"]
    assert effect["journals"] == 0 and "not known" in effect["explanation"]


def test_unresolved_operations_come_before_recent_successes(db):
    for index in range(3):
        _capture(db, f"REVIEW-RECENT-{index}")
    _, unknown = _capture(db, "REVIEW-UNRESOLVED", status="unknown")
    client = TestClient(create_app(db["settings"], db["factory"]))
    items = client.get(f"/v1/merchants/{db['merchant']}/activity", headers=_headers(db)).json()[
        "items"
    ]
    assert items[0]["operation_id"] == unknown


def test_health_answers_and_lock_waits_end_as_503(db):
    """Requests that wait for one locked row must neither hang for ever nor starve health."""
    settings = db["settings"].model_copy(
        update={
            "ledgerflow_db_name": db["database"],
            "sync_threadpool_tokens": 10,
            "database_lock_timeout_ms": 1500,
        }
    )
    payment_id, _ = _capture(db)
    raw, digest = issue_key()
    with db["factory"].begin() as session:
        session.add(
            ApiKey(
                id=new_id("key"),
                organisation_id=db["org"],
                merchant_id=db["merchant"],
                key_digest=digest,
                scopes=["refunds:write"],
            )
        )
    engine = make_engine(settings)
    url = f"/v1/merchants/{db['merchant']}/payments/{payment_id}/refunds"

    def refund(base: str, index: int) -> httpx.Response:
        headers = {**_headers(db, raw), "Idempotency-Key": f"review-lock-{index}"}
        return httpx.post(base + url, headers=headers, json={"amount_minor": 100}, timeout=30)

    try:
        with _Server(create_app(settings, make_session_factory(engine))) as base:
            with (
                db["factory"]() as holder,
                ThreadPoolExecutor(max_workers=10) as pool,
                httpx.Client(base_url=base, timeout=10) as health,
            ):
                assert health.get("/health/live").status_code == 200
                holder.execute(
                    text("SELECT id FROM accounts WHERE merchant_id=:m FOR UPDATE"),
                    {"m": db["merchant"]},
                )
                waiting = [pool.submit(refund, base, index) for index in range(10)]
                time.sleep(0.7)
                started = time.monotonic()
                assert health.get("/health/live").status_code == 200
                assert time.monotonic() - started < 0.5
                results = [item.result() for item in waiting]
                holder.rollback()
            assert {response.status_code for response in results} == {503}
            assert results[0].json()["error"]["code"] == "unavailable"
            assert "retry-after" in results[0].headers
            assert refund(base, 0).status_code == 202
    finally:
        engine.dispose()
    with db["factory"]() as session:
        assert session.scalar(select(Payment.status).where(Payment.id == payment_id)) == "succeeded"
