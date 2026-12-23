import pytest

from ledgerflow.ledger.postings import platform_fee


@pytest.mark.parametrize("amount,fee", [(1, 0), (24, 0), (25, 1), (74, 1), (75, 2), (12500, 250)])
def test_fee_rounds_half_up(amount, fee):
    assert platform_fee(amount) == fee


@pytest.mark.parametrize("amount", [0, -1, 10_000_000_001, True, 1.5])
def test_fee_rejects_invalid_amount(amount):
    with pytest.raises(ValueError):
        platform_fee(amount)
