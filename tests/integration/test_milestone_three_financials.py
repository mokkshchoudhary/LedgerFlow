import pytest
from sqlalchemy import select

from ledgerflow.domain.financial import decide_payout, request_payout, request_refund
from ledgerflow.domain.payments import DomainConflict, submit_payment
from ledgerflow.domain.transitions import apply_provider_fact
from ledgerflow.persistence.models import Membership, Operation, Payout, Reservation, User

pytestmark = pytest.mark.integration


def _captured_payment(db):
    with db["factory"].begin() as session:
        _, result = submit_payment(
            session,
            merchant_id=db["merchant"],
            idempotency_key="milestone-three-capture",
            order_reference="WB-TEST-3",
            amount_minor=12500,
            currency="GBP",
            payment_method="sim_success",
            correlation_id="cor_m3_capture",
        )
        operation_id = result["operation_id"]
    with db["factory"].begin() as session:
        apply_provider_fact(
            session,
            operation_id=operation_id,
            status="succeeded",
            correlation_id="cor_m3_capture",
        )
    with db["factory"]() as session:
        return session.scalar(select(Operation.payment_id).where(Operation.id == operation_id))


def test_refund_reservation_reduces_payout_availability_and_decline_releases(db):
    payment_id = _captured_payment(db)
    with db["factory"].begin() as session:
        refund = request_refund(
            session,
            merchant_id=db["merchant"],
            payment_id=payment_id,
            amount_minor=7000,
            idempotency_key="refund-7000",
            correlation_id="cor_m3_refund",
            actor_id=None,
        )
    with db["factory"].begin() as session:
        with pytest.raises(DomainConflict) as error:
            request_payout(
                session,
                merchant_id=db["merchant"],
                amount_minor=6000,
                idempotency_key="payout-6000",
                correlation_id="cor_m3_payout",
                actor_id=None,
                key_id=None,
            )
        assert error.value.code == "insufficient_funds"
        assert error.value.details["available_minor"] == 5250
        operation_id = session.scalar(
            select(Operation.id).where(Operation.refund_id == refund["refund_id"])
        )
    with db["factory"].begin() as session:
        apply_provider_fact(
            session,
            operation_id=operation_id,
            status="failed",
            correlation_id="cor_m3_refund",
        )
    with db["factory"]() as session:
        reservation = session.scalar(
            select(Reservation).where(Reservation.refund_id == refund["refund_id"])
        )
        assert reservation is not None and reservation.status == "released"
        assert reservation.changed_at is not None


def test_payout_request_holds_funds_until_rejection(db):
    _captured_payment(db)
    with db["factory"].begin() as session:
        session.add_all(
            [
                User(id="usr_requester", username="requester", password_hash="test"),
                User(id="usr_reviewer", username="reviewer", password_hash="test"),
            ]
        )
        session.flush()
        session.add_all(
            [
                Membership(
                    id="mem_requester",
                    user_id="usr_requester",
                    merchant_id=db["merchant"],
                    organisation_id=db["org"],
                    role="operator",
                ),
                Membership(
                    id="mem_reviewer",
                    user_id="usr_reviewer",
                    merchant_id=db["merchant"],
                    organisation_id=db["org"],
                    role="reviewer",
                ),
            ]
        )
    with db["factory"].begin() as session:
        result = request_payout(
            session,
            merchant_id=db["merchant"],
            amount_minor=12250,
            idempotency_key="payout-full",
            correlation_id="cor_m3_payout",
            actor_id="usr_requester",
            key_id=None,
        )
        payout = session.get(Payout, result["payout_id"])
        assert payout is not None and payout.status == "awaiting_approval"
    with db["factory"]() as session:
        reservation = session.scalar(
            select(Reservation).where(Reservation.payout_id == result["payout_id"])
        )
        assert reservation is not None and reservation.status == "active"
    with db["factory"].begin() as session:
        decided = decide_payout(
            session,
            merchant_id=db["merchant"],
            payout_id=result["payout_id"],
            reviewer_id="usr_reviewer",
            approve=False,
            reason="review declined",
            correlation_id="cor_m3_reject",
            idempotency_key="payout-reject",
        )
        assert decided["status"] == "rejected"
    with db["factory"]() as session:
        reservation = session.scalar(
            select(Reservation).where(Reservation.payout_id == result["payout_id"])
        )
        assert reservation is not None and reservation.status == "released"
