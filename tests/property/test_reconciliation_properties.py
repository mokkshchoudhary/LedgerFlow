from __future__ import annotations

from datetime import UTC, datetime

from hypothesis import given, settings
from hypothesis import strategies as st

from ledgerflow.domain.reconciliation import _build_matches


@settings(max_examples=100, deadline=None)
@given(
    provider=st.lists(
        st.tuples(
            st.sampled_from(("ref_a", "ref_b", "ref_c")),
            st.sampled_from(("capture", "refund", "payout")),
            st.integers(min_value=-10_000, max_value=10_000).filter(bool),
        ),
        max_size=24,
    ),
    ledger=st.lists(
        st.tuples(
            st.sampled_from(("ref_a", "ref_b", "ref_c")),
            st.sampled_from(("capture", "refund", "payout")),
            st.integers(min_value=-10_000, max_value=10_000).filter(bool),
        ),
        max_size=24,
    ),
    provider_opening=st.integers(min_value=-100_000, max_value=100_000),
    application_opening=st.integers(min_value=-100_000, max_value=100_000),
)
def test_match_differences_always_sum_to_run_difference(
    provider, ledger, provider_opening, application_opening
):
    at = datetime(2026, 1, 15, tzinfo=UTC)
    external = [
        {
            "statement_line_id": f"sln_{index}",
            "line_id": f"L{index}",
            "row_number": index + 2,
            "operation_reference": reference,
            "kind": kind,
            "currency": "GBP",
            "amount_minor": amount,
            "effective_at": at,
        }
        for index, (reference, kind, amount) in enumerate(provider)
    ]
    application = [
        {
            "journal_id": f"jrn_{index}",
            "operation_reference": reference,
            "kind": kind,
            "currency": "GBP",
            "amount_minor": amount,
            "effective_at": at,
        }
        for index, (reference, kind, amount) in enumerate(ledger)
    ]
    matches = _build_matches(external, application, merchant_id="mer_property", grace_allowed=False)
    provider_closing = provider_opening + sum(amount for _, _, amount in provider)
    application_closing = application_opening + sum(amount for _, _, amount in ledger)
    difference = provider_closing - application_closing
    assert (
        sum(item["difference_minor"] for item in matches) + (provider_opening - application_opening)
        == difference
    )
