import json

from sqlalchemy import select, text
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.orm import Session

from ledgerflow.ids import new_id
from ledgerflow.persistence.models import Account

FEE_RULE = "2_percent_half_up_v1"


def platform_fee(amount_minor: int) -> int:
    if type(amount_minor) is not int or not 1 <= amount_minor <= 10_000_000_000:
        raise ValueError("amount_minor_out_of_range")
    return (amount_minor * 2 + 50) // 100


def ensure_accounts(
    session: Session, organisation_id: str, merchant_id: str, currency: str
) -> dict[str, str]:
    found = session.scalars(
        select(Account).where(Account.merchant_id == merchant_id, Account.currency == currency)
    ).all()
    mapping = {a.code: a.id for a in found}
    for code, kind in (
        ("provider_clearing", "asset"),
        ("merchant_payable", "liability"),
        ("platform_fee_revenue", "revenue"),
    ):
        if code not in mapping:
            session.execute(
                insert(Account)
                .values(
                    id=new_id("acct"),
                    organisation_id=organisation_id,
                    merchant_id=merchant_id,
                    currency=currency,
                    code=code,
                    account_type=kind,
                )
                .on_conflict_do_nothing(index_elements=["merchant_id", "currency", "code"])
            )
    found = session.scalars(
        select(Account).where(Account.merchant_id == merchant_id, Account.currency == currency)
    ).all()
    return {a.code: a.id for a in found}


def post_journal(
    session: Session,
    *,
    organisation_id: str,
    merchant_id: str,
    operation_id: str,
    event_reference: str,
    currency: str,
    postings: list[tuple[str, str, int]],
) -> str:
    accounts = ensure_accounts(session, organisation_id, merchant_id, currency)
    rows = [
        {"id": new_id("pst"), "account_id": accounts[account], "side": side, "amount_minor": amount}
        for account, side, amount in postings
        if amount > 0
    ]
    if len(rows) < 2:
        raise ValueError("journal_requires_two_postings")
    journal_id = new_id("jrn")
    session.execute(
        text(
            "SELECT public.ledgerflow_post_journal(:id,:org,:merchant,:operation,:event,:currency,"
            "CAST(:postings AS jsonb))"
        ),
        {
            "id": journal_id,
            "org": organisation_id,
            "merchant": merchant_id,
            "operation": operation_id,
            "event": event_reference,
            "currency": currency,
            "postings": json.dumps(rows),
        },
    )
    return journal_id


def post_capture(
    session: Session,
    *,
    organisation_id: str,
    merchant_id: str,
    operation_id: str,
    event_reference: str,
    currency: str,
    amount_minor: int,
    fee_minor: int | None = None,
) -> str:
    fee = platform_fee(amount_minor) if fee_minor is None else fee_minor
    return post_journal(
        session,
        organisation_id=organisation_id,
        merchant_id=merchant_id,
        operation_id=operation_id,
        event_reference=event_reference,
        currency=currency,
        postings=[
            ("provider_clearing", "debit", amount_minor),
            ("merchant_payable", "credit", amount_minor - fee),
            ("platform_fee_revenue", "credit", fee),
        ],
    )


def post_refund(
    session: Session,
    *,
    organisation_id: str,
    merchant_id: str,
    operation_id: str,
    event_reference: str,
    currency: str,
    amount_minor: int,
) -> str:
    return post_journal(
        session,
        organisation_id=organisation_id,
        merchant_id=merchant_id,
        operation_id=operation_id,
        event_reference=event_reference,
        currency=currency,
        postings=[
            ("merchant_payable", "debit", amount_minor),
            ("provider_clearing", "credit", amount_minor),
        ],
    )


def post_payout(
    session: Session,
    *,
    organisation_id: str,
    merchant_id: str,
    operation_id: str,
    event_reference: str,
    currency: str,
    amount_minor: int,
) -> str:
    return post_journal(
        session,
        organisation_id=organisation_id,
        merchant_id=merchant_id,
        operation_id=operation_id,
        event_reference=event_reference,
        currency=currency,
        postings=[
            ("merchant_payable", "debit", amount_minor),
            ("provider_clearing", "credit", amount_minor),
        ],
    )
