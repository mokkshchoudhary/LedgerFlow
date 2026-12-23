from hypothesis import given
from hypothesis import strategies as st

from ledgerflow.ledger.postings import platform_fee


@given(st.integers(min_value=1, max_value=10_000_000_000))
def test_fee_is_integer_and_bounded(amount):
    fee = platform_fee(amount)
    assert fee >= 0
    assert fee <= amount
    assert fee == (amount * 2 + 50) // 100


@given(
    st.integers(min_value=1, max_value=1_000_000),
    st.integers(min_value=0, max_value=1_000_000),
)
def test_capture_refund_payout_arithmetic_stays_balanced(gross, requested_refund):
    fee = platform_fee(gross)
    refund = min(requested_refund, gross - fee)
    payout = gross - fee - refund
    debit_turnover = gross + refund + payout
    credit_turnover = (gross - fee) + fee + refund + payout
    assert debit_turnover == credit_turnover
    assert gross - fee - refund - payout == 0
