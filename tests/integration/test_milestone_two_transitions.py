from datetime import UTC, datetime

import httpx
from sqlalchemy import func, select

from ledgerflow.domain.payments import submit_payment
from ledgerflow.domain.transitions import apply_provider_fact
from ledgerflow.ids import new_id
from ledgerflow.persistence.models import Investigation, Journal, Operation, Payment, Refund


def _new_payment(db, reference: str = "TRANSITION-1") -> str:
    with db["factory"].begin() as session:
        _, result = submit_payment(
            session,
            merchant_id=db["merchant"],
            idempotency_key=f"transition-{reference.lower()}",
            order_reference=reference,
            amount_minor=12500,
            currency="GBP",
            payment_method="sim_success",
            correlation_id="cor_transition_test",
        )
        return result["operation_id"]


def test_locked_transition_refreshes_stale_identity_and_terminal_state(db):
    operation_id = _new_payment(db)
    with db["factory"].begin() as session:
        apply_provider_fact(
            session,
            operation_id=operation_id,
            status="processing",
            correlation_id="cor_transition_test",
        )

    stale_session = db["factory"]()
    try:
        stale_operation = stale_session.get(Operation, operation_id)
        assert stale_operation is not None and stale_operation.status == "processing"
        old_time = datetime(2026, 1, 15, 9, 0, tzinfo=UTC)

        with db["factory"].begin() as session:
            apply_provider_fact(
                session,
                operation_id=operation_id,
                status="succeeded",
                correlation_id="cor_transition_test",
                provider_operation_id="po_success",
                effective_at=old_time.isoformat(),
                occurred_at=old_time.isoformat(),
            )

        settled_time = old_time
        result = apply_provider_fact(
            stale_session,
            operation_id=operation_id,
            status="failed",
            correlation_id="cor_transition_test",
            provider_operation_id="po_conflict",
            effective_at="2026-01-15T10:00:00Z",
            occurred_at="2026-01-15T10:00:00Z",
            failure_code="declined",
        )
        assert result == "investigation"
        stale_session.commit()
    finally:
        stale_session.close()

    with db["factory"]() as session:
        operation = session.get(Operation, operation_id)
        assert operation is not None
        assert operation.status == "succeeded"
        assert operation.provider_operation_id == "po_success"
        assert operation.provider_effective_at == settled_time
        assert session.get(Payment, operation.payment_id).status == "succeeded"
        assert (
            session.scalar(
                select(func.count())
                .select_from(Journal)
                .where(Journal.operation_id == operation_id)
            )
            == 1
        )
        investigations = session.scalars(
            select(Investigation).where(Investigation.operation_id == operation_id)
        ).all()
        assert len(investigations) == 1


def test_conflicting_terminal_fact_is_idempotent_and_preserves_settled_fields(db):
    operation_id = _new_payment(db, "TRANSITION-3")
    with db["factory"].begin() as session:
        apply_provider_fact(
            session,
            operation_id=operation_id,
            status="succeeded",
            correlation_id="cor_transition_test",
            provider_operation_id="po_success",
            effective_at="2026-01-15T09:00:00Z",
            occurred_at="2026-01-15T09:00:00Z",
        )
    with db["factory"].begin() as session:
        for _ in range(2):
            assert (
                apply_provider_fact(
                    session,
                    operation_id=operation_id,
                    status="failed",
                    correlation_id="cor_transition_test",
                    provider_operation_id="po_conflict",
                    effective_at="2026-01-15T10:00:00Z",
                    occurred_at="2026-01-15T10:00:00Z",
                )
                == "investigation"
            )
    with db["factory"]() as session:
        operation = session.get(Operation, operation_id)
        assert operation is not None and operation.status == "succeeded"
        assert operation.provider_operation_id == "po_success"
        assert operation.provider_effective_at == datetime(2026, 1, 15, 9, 0, tzinfo=UTC)
        assert (
            session.scalar(
                select(func.count())
                .select_from(Investigation)
                .where(Investigation.operation_id == operation_id)
            )
            == 1
        )


def test_capture_progress_updates_payment_but_refund_progress_does_not(db):
    operation_id = _new_payment(db, "TRANSITION-2")
    with db["factory"].begin() as session:
        apply_provider_fact(
            session,
            operation_id=operation_id,
            status="processing",
            correlation_id="cor_transition_test",
        )

    with db["factory"]() as session:
        operation = session.get(Operation, operation_id)
        assert operation is not None
        payment_id = operation.payment_id
        assert session.get(Payment, payment_id).status == "processing"
    with db["factory"].begin() as session:
        apply_provider_fact(
            session,
            operation_id=operation_id,
            status="unknown",
            correlation_id="cor_transition_test",
        )
    with db["factory"]() as session:
        assert session.get(Payment, payment_id).status == "unknown"
    with db["factory"].begin() as session:
        apply_provider_fact(
            session,
            operation_id=operation_id,
            status="succeeded",
            correlation_id="cor_transition_test",
            provider_operation_id="po_capture_transition",
        )
        capture = session.get(Operation, operation_id)
        assert capture is not None
        refund = Refund(
            id=new_id("rfd"),
            organisation_id=capture.organisation_id,
            merchant_id=capture.merchant_id,
            payment_id=capture.payment_id,
            amount_minor=1000,
            currency="GBP",
            status="accepted",
        )
        session.add(refund)
        session.flush()
        refund_id = new_id("op")
        session.add(
            Operation(
                id=refund_id,
                organisation_id=capture.organisation_id,
                merchant_id=capture.merchant_id,
                payment_id=None,
                refund_id=refund.id,
                provider_reference="ref_transition_1",
                kind="refund",
                amount_minor=1000,
                currency="GBP",
                status="accepted",
            )
        )
    with db["factory"].begin() as session:
        apply_provider_fact(
            session,
            operation_id=refund_id,
            status="processing",
            correlation_id="cor_transition_test",
        )
    with db["factory"]() as session:
        assert session.get(Payment, payment_id).status == "succeeded"


def _envelope(operation: Operation, event_id: str = "evt_worker_test") -> dict:
    return {
        "event_id": event_id,
        "type": "payment.capture.requested",
        "schema_version": 1,
        "merchant_id": operation.merchant_id,
        "operation_id": operation.id,
        "correlation_id": "cor_worker_test",
        "causation_id": None,
        "occurred_at": datetime.now(UTC).isoformat(),
        "payload": {},
    }


def test_worker_completes_terminal_operation_without_provider_call(db, monkeypatch):
    from ledgerflow.workers import processor

    operation_id = _new_payment(db, "TRANSITION-WORKER-1")
    with db["factory"].begin() as session:
        apply_provider_fact(
            session,
            operation_id=operation_id,
            status="succeeded",
            correlation_id="cor_worker_test",
            provider_operation_id="po_done",
        )
    with db["factory"]() as session:
        operation = session.get(Operation, operation_id)
        assert operation is not None
        envelope = processor.Envelope.model_validate(_envelope(operation))
    monkeypatch.setattr(processor, "get_settings", lambda: db["settings"])
    requests: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return httpx.Response(500, request=request)

    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        assert (
            processor.process_envelope(db["factory"], client, envelope, settings=db["settings"])
            is True
        )
    assert requests == []
    with db["factory"]() as session:
        inbox = session.scalar(
            select(processor.InboxEvent).where(
                processor.InboxEvent.consumer == processor.CONSUMER,
                processor.InboxEvent.event_id == envelope.event_id,
            )
        )
        assert inbox is not None and inbox.state == "complete" and inbox.lease_until is None


def test_worker_treats_invalid_success_body_as_ambiguous_and_releases_inbox(db, monkeypatch):
    from ledgerflow.workers import processor

    operation_id = _new_payment(db, "TRANSITION-WORKER-2")
    with db["factory"]() as session:
        operation = session.get(Operation, operation_id)
        assert operation is not None
        envelope = processor.Envelope.model_validate(_envelope(operation, "evt_invalid_body"))
    monkeypatch.setattr(processor, "get_settings", lambda: db["settings"])

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"reference": "partial"}, request=request)

    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        assert (
            processor.process_envelope(db["factory"], client, envelope, settings=db["settings"])
            is False
        )
    with db["factory"]() as session:
        operation = session.get(Operation, operation_id)
        inbox = session.scalar(
            select(processor.InboxEvent).where(
                processor.InboxEvent.consumer == processor.CONSUMER,
                processor.InboxEvent.event_id == envelope.event_id,
            )
        )
        assert operation is not None and operation.status == "unknown"
        assert inbox is not None and inbox.state == "started" and inbox.lease_until is None
