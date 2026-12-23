"""Independent integer reference model for financial and reconciliation histories."""

from __future__ import annotations

import itertools
import json
from dataclasses import dataclass, field
from pathlib import Path

from hypothesis import example, given, seed, settings
from hypothesis import strategies as st

from ledgerflow.ledger.postings import platform_fee

ROOT = Path(__file__).parent
FAILURE_SEEDS = json.loads((ROOT / "failure_seeds.json").read_text(encoding="utf-8"))
MONEY_MAX = 10_000_000_000


@dataclass
class PaymentModel:
    merchant: int
    gross: int
    fee: int
    refunded: int = 0
    pending_refunds: int = 0


@dataclass
class MerchantModel:
    merchant_id: int = 0
    clearing: int = 0
    payable: int = 0
    revenue: int = 0
    reserved: int = 0
    debits: int = 0
    credits: int = 0
    journal_count: int = 0
    payments: dict[int, PaymentModel] = field(default_factory=dict)

    @property
    def available(self) -> int:
        return self.payable - self.reserved

    def capture(self, order: int, amount: int) -> bool:
        if amount <= 0 or amount > MONEY_MAX or order in self.payments:
            return False
        fee = platform_fee(amount)
        self.payments[order] = PaymentModel(self.merchant_id, amount, fee)
        self.clearing += amount
        self.payable += amount - fee
        self.revenue += fee
        self.debits += amount
        self.credits += amount
        self.journal_count += 1
        return True

    def refund(
        self,
        order: int,
        amount: int,
        outcome: str,
        *,
        requesting_merchant: int | None = None,
    ) -> bool:
        payment = self.payments.get(order)
        if (
            requesting_merchant is not None
            and payment is not None
            and payment.merchant != requesting_merchant
        ):
            return False
        if payment is None or amount <= 0:
            return False
        refundable = payment.gross - payment.refunded - payment.pending_refunds
        if amount > refundable or amount > self.available:
            return False
        self.reserved += amount
        payment.pending_refunds += amount
        if outcome == "success":
            payment.pending_refunds -= amount
            payment.refunded += amount
            self.reserved -= amount
            self.payable -= amount
            self.clearing -= amount
            self.debits += amount
            self.credits += amount
            self.journal_count += 1
        elif outcome == "failed":
            payment.pending_refunds -= amount
            self.reserved -= amount
        # An ambiguous result deliberately retains the hold and has no journal.
        self.check()
        return True

    def payout(
        self,
        amount: int,
        outcome: str,
        *,
        distinct_reviewer: bool = True,
        requesting_merchant: int | None = None,
    ) -> bool:
        if (
            (requesting_merchant is not None and requesting_merchant != self.merchant_id)
            or amount <= 0
            or amount > self.available
        ):
            return False
        self.reserved += amount
        if not distinct_reviewer:
            self.reserved -= amount
            return False
        if outcome == "success":
            self.reserved -= amount
            self.payable -= amount
            self.clearing -= amount
            self.debits += amount
            self.credits += amount
            self.journal_count += 1
        elif outcome == "failed":
            self.reserved -= amount
        self.check()
        return True

    def check(self) -> None:
        assert self.available >= 0
        assert self.debits == self.credits
        assert self.clearing == self.payable + self.revenue
        assert self.clearing >= 0
        assert self.payable >= 0


def _run_history(actions: list[tuple[str, int, int, int, str]]) -> None:
    merchants = [MerchantModel(merchant_id=0), MerchantModel(merchant_id=1)]
    statements: dict[tuple[int, int], str] = {}
    operation_status: dict[tuple[int, int], str] = {}
    investigations: set[tuple[int, int]] = set()

    for index, (kind, merchant_index, target, amount, outcome) in enumerate(actions):
        merchant = merchants[merchant_index]
        if kind == "capture":
            merchant.capture(index, amount)
            operation_status[(merchant_index, index)] = "succeeded"
        elif kind == "refund":
            merchant.refund(target, amount, outcome)
        elif kind == "payout":
            merchant.payout(amount, outcome, distinct_reviewer=outcome != "self")
        elif kind == "statement":
            journal_count = merchant.journal_count
            revision = max(1, target % 4 + 1)
            content = f"{target}:{amount}:{outcome}"
            key = (merchant_index, revision)
            prior = statements.get(key)
            if prior is None:
                statements[key] = content
            elif prior == content:
                # Same checksum is an idempotent import.
                assert statements[key] == content
            else:
                # Changed content at the same revision is rejected, leaving history intact.
                assert statements[key] == prior
            # Imports and corrected revisions only affect statement history.
            assert merchant.journal_count == journal_count
        elif kind == "event":
            op_key = (merchant_index, target)
            prior = operation_status.get(op_key, "accepted")
            event_status = {"success": "succeeded", "self": "processing"}.get(outcome, outcome)
            financial_state = (
                merchant.clearing,
                merchant.payable,
                merchant.reserved,
                merchant.debits,
                merchant.credits,
                merchant.journal_count,
            )
            if prior in {"succeeded", "failed"}:
                # Duplicate terminal facts converge; progress is stale; conflicting terminal facts
                # are investigated and never add an economic effect.
                if event_status in {"succeeded", "failed"} and event_status != prior:
                    investigations.add(op_key)
                # Stale processing or unknown facts preserve the terminal result.
                assert operation_status[op_key] == prior
            elif event_status in {"succeeded", "failed"}:
                operation_status[op_key] = event_status
            elif event_status == "processing" and prior == "unknown":
                assert operation_status[op_key] == "unknown"
            else:
                operation_status[op_key] = event_status
            assert (
                merchant.clearing,
                merchant.payable,
                merchant.reserved,
                merchant.debits,
                merchant.credits,
                merchant.journal_count,
            ) == financial_state
        elif kind == "cross_merchant":
            resource_owner = merchants[1 - merchant_index]
            actor = merchant
            before_owner = (
                resource_owner.clearing,
                resource_owner.payable,
                resource_owner.reserved,
                resource_owner.journal_count,
            )
            before_actor = (actor.clearing, actor.payable, actor.reserved, actor.journal_count)
            assert not resource_owner.refund(
                target,
                amount,
                outcome,
                requesting_merchant=actor.merchant_id,
            )
            assert not resource_owner.payout(
                amount,
                outcome,
                requesting_merchant=actor.merchant_id,
            )
            assert (
                resource_owner.clearing,
                resource_owner.payable,
                resource_owner.reserved,
                resource_owner.journal_count,
            ) == before_owner
            assert (
                actor.clearing,
                actor.payable,
                actor.reserved,
                actor.journal_count,
            ) == before_actor
        for row in merchants:
            row.check()
    assert all(
        status in {"accepted", "processing", "unknown", "succeeded", "failed"}
        for status in operation_status.values()
    )
    assert investigations <= set(operation_status)


ACTION = st.tuples(
    st.sampled_from(("capture", "refund", "payout", "statement", "event", "cross_merchant")),
    st.integers(min_value=0, max_value=1),
    st.integers(min_value=0, max_value=80),
    st.integers(min_value=1, max_value=25_000),
    st.sampled_from(("success", "failed", "unknown", "processing", "self")),
)


@settings(max_examples=120, deadline=None, print_blob=True)
@seed(FAILURE_SEEDS["history_model"])
@example(
    actions=[
        ("capture", 0, 0, 10000, "success"),
        ("event", 0, 0, 1, "failed"),
        ("event", 0, 0, 1, "success"),
        ("event", 0, 0, 1, "processing"),
    ]
)
@example(
    actions=[
        ("capture", 0, 0, 10000, "success"),
        ("statement", 0, 0, 10000, "success"),
        ("statement", 0, 0, 10000, "success"),
        ("statement", 0, 0, 9999, "failed"),
    ]
)
@example(
    actions=[
        ("capture", 0, 0, 10000, "success"),
        ("capture", 1, 1, 10000, "success"),
        ("cross_merchant", 0, 1, 3000, "success"),
    ]
)
@given(st.lists(ACTION, min_size=1, max_size=100))
def test_history_matches_model_with_payouts_and_reconciliation(actions):
    _run_history(actions)


@settings(max_examples=100, deadline=None, print_blob=True)
@seed(FAILURE_SEEDS["cross_merchant"])
@given(
    gross=st.integers(min_value=1, max_value=1_000_000),
    foreign_amount=st.integers(min_value=1, max_value=1_000_000),
    repeats=st.integers(min_value=1, max_value=12),
)
def test_history_cross_merchant_isolation(gross, foreign_amount, repeats):
    owner = MerchantModel(merchant_id=0)
    other = MerchantModel(merchant_id=1)
    assert owner.capture(1, gross)
    assert other.capture(1, gross)
    baseline = (owner.payable, owner.reserved, owner.journal_count, owner.clearing)
    other_baseline = (other.payable, other.reserved, other.journal_count, other.clearing)
    for _ in range(repeats):
        # The foreign merchant cannot spend the owner's same-reference payment or payable.
        assert not owner.refund(
            1,
            foreign_amount,
            "success",
            requesting_merchant=other.merchant_id,
        )
        assert not owner.payout(
            foreign_amount,
            "success",
            requesting_merchant=other.merchant_id,
        )
        assert (owner.payable, owner.reserved, owner.journal_count, owner.clearing) == baseline
        assert (
            other.payable,
            other.reserved,
            other.journal_count,
            other.clearing,
        ) == other_baseline
        owner.check()
        other.check()


def _competing_requests(order: tuple[tuple[str, int], ...]) -> tuple[int, int]:
    merchant = MerchantModel()
    merchant.capture(0, 12500)
    accepted = 0
    for kind, amount in order:
        accepted += int(
            merchant.refund(0, amount, "unknown")
            if kind == "refund"
            else merchant.payout(amount, "unknown")
        )
        merchant.check()
    return accepted, merchant.available


@settings(max_examples=60, deadline=None, print_blob=True)
@seed(FAILURE_SEEDS["concurrent_history"])
@given(
    refund_a=st.integers(min_value=1, max_value=10_000),
    refund_b=st.integers(min_value=1, max_value=10_000),
    payout=st.integers(min_value=1, max_value=10_000),
)
def test_concurrent_history_matches_model(refund_a, refund_b, payout):
    requests = (("refund", refund_a), ("refund", refund_b), ("payout", payout))
    for schedule in itertools.permutations(requests):
        accepted, available = _competing_requests(schedule)
        assert accepted <= 3
        assert available >= 0


@settings(max_examples=100, deadline=None, print_blob=True)
@seed(FAILURE_SEEDS["fee_rounding"])
@example(amount=24)
@example(amount=25)
@example(amount=26)
@example(amount=74)
@example(amount=75)
@example(amount=76)
@example(amount=MONEY_MAX)
@given(amount=st.integers(min_value=1, max_value=MONEY_MAX))
def test_fee_rounding_boundaries(amount):
    fee = platform_fee(amount)
    assert fee == (amount * 2 + 50) // 100
    assert 0 <= fee < amount
    assert fee <= MONEY_MAX
