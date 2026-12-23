"""Outbox relay retries one failure without holding up unrelated events."""

from __future__ import annotations

from datetime import UTC, datetime

import pytest
from sqlalchemy import select, update

from ledgerflow.domain.payments import submit_payment
from ledgerflow.messaging import relay
from ledgerflow.persistence.models import OutboxEvent


def test_relay_records_failure_and_continues_batch(db, monkeypatch):
    operation_ids = []
    with db["factory"].begin() as session:
        for order_reference in ("RELAY-FAIL", "RELAY-OK"):
            _, response = submit_payment(
                session,
                merchant_id=db["merchant"],
                idempotency_key=f"relay-{order_reference.lower()}",
                order_reference=order_reference,
                amount_minor=12500,
                currency="GBP",
                payment_method="sim_success",
                correlation_id="cor_relay_batch",
            )
            operation_ids.append(response["operation_id"])
    with db["factory"]() as session:
        rows = session.scalars(
            select(OutboxEvent)
            .where(
                OutboxEvent.operation_id.in_(operation_ids),
                OutboxEvent.event_type == "payment.capture.requested",
            )
            .order_by(OutboxEvent.created_at)
        ).all()
        event_ids = [row.event_id for row in rows]
    assert len(event_ids) == 2

    published: list[str] = []

    def publish(_channel, envelope, *, settings=None):
        del settings
        if envelope["event_id"] == event_ids[0]:
            raise RuntimeError("unroutable_secret_detail")
        published.append(envelope["event_id"])

    monkeypatch.setattr(relay, "publish", publish)
    assert relay.relay_once(db["factory"], object(), batch_size=2) == 1

    with db["factory"]() as session:
        first, second = session.scalars(
            select(OutboxEvent)
            .where(OutboxEvent.event_id.in_(event_ids))
            .order_by(OutboxEvent.created_at)
        ).all()
        assert first.attempt_count == 1
        assert first.last_error == "publish_RuntimeError"
        assert first.next_attempt_at is not None
        assert first.next_attempt_at > datetime.now(UTC)
        assert first.published_at is None
        assert second.attempt_count == 1
        assert second.last_error is None
        assert second.next_attempt_at is None
        assert second.published_at is not None
    assert published == [event_ids[1]]
    assert "unroutable_secret_detail" not in str(first.last_error)


def test_a_crash_before_the_batch_is_marked_repeats_it_after_the_lease(db, monkeypatch):
    """One commit marks the whole batch, so a crash before it must leave every event claimable."""
    with db["factory"].begin() as session:
        for number in range(3):
            submit_payment(
                session,
                merchant_id=db["merchant"],
                idempotency_key=f"relay-crash-{number}",
                order_reference=f"RELAY-CRASH-{number}",
                amount_minor=12500,
                currency="GBP",
                payment_method="sim_success",
                correlation_id="cor_relay_crash",
            )
    published: list[str] = []
    crashed = {"now": True}

    def publish(_channel, envelope, *, settings=None):
        del settings
        published.append(envelope["event_id"])
        if crashed["now"] and len(published) == 2:
            raise KeyboardInterrupt

    monkeypatch.setattr(relay, "publish", publish)
    with pytest.raises(KeyboardInterrupt):
        relay.relay_once(db["factory"], object())
    assert relay.relay_once(db["factory"], object()) == 0

    crashed["now"] = False
    with db["factory"].begin() as session:
        session.execute(update(OutboxEvent).values(lease_until=datetime.now(UTC)))
    assert relay.relay_once(db["factory"], object()) == 3
    assert relay.relay_once(db["factory"], object()) == 0
    assert sorted(published[2:]) == sorted(set(published))
