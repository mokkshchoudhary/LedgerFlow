# ruff: noqa: E501
"""Read-only, set-based integrity checks for the application ledger."""

from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

import httpx
from sqlalchemy import func, select, text
from sqlalchemy.orm import Session


@dataclass(frozen=True)
class Violation:
    code: str
    detail: str
    merchant_id: str | None


CHECKS = (
    "journal_unbalanced",
    "journal_shape",
    "success_without_journal",
    "journal_without_success",
    "duplicate_reference",
    "clearing_mismatch",
    "negative_availability",
    "reservation_state",
    "status_projection",
    "payout_two_people",
    "reconciliation_totals",
)

# Each statement returns (total, merchant_id, detail) for a bounded set of examples.
_QUERIES = {
    "journal_unbalanced": """
        WITH bad AS (
          SELECT j.id, j.merchant_id, j.currency,
                 count(p.id) AS n, count(DISTINCT p.currency) AS currencies,
                 count(DISTINCT p.merchant_id) AS merchants,
                 coalesce(sum(p.amount_minor) FILTER (WHERE p.side='debit'),0) AS debits,
                 coalesce(sum(p.amount_minor) FILTER (WHERE p.side='credit'),0) AS credits
          FROM journals j LEFT JOIN postings p ON p.journal_id=j.id
          WHERE (:merchant_id = '' OR j.merchant_id=:merchant_id)
          GROUP BY j.id, j.merchant_id, j.currency
          HAVING count(p.id)<2 OR count(DISTINCT p.currency)<>1
             OR count(DISTINCT p.merchant_id)<>1
             OR coalesce(sum(p.amount_minor) FILTER (WHERE p.side='debit'),0)<>
                coalesce(sum(p.amount_minor) FILTER (WHERE p.side='credit'),0)
             OR bool_or(p.currency IS DISTINCT FROM j.currency)
             OR bool_or(p.merchant_id IS DISTINCT FROM j.merchant_id)
        ), ranked AS (SELECT *, count(*) OVER() total FROM bad)
        SELECT total, merchant_id, 'journal='||id||' debits='||debits||' credits='||credits FROM ranked LIMIT 50
    """,
    "journal_shape": """
        WITH expected AS (
          SELECT j.id journal_id, j.merchant_id, e.code, e.side, e.amount_minor
          FROM journals j JOIN operations o ON o.id=j.operation_id
          LEFT JOIN payments pay ON pay.id=o.payment_id
          CROSS JOIN LATERAL (VALUES
            ('capture','provider_clearing','debit',o.amount_minor),
            ('capture','merchant_payable','credit',o.amount_minor-pay.fee_minor),
            ('capture','platform_fee_revenue','credit',pay.fee_minor),
            ('refund','merchant_payable','debit',o.amount_minor),
            ('refund','provider_clearing','credit',o.amount_minor),
            ('payout','merchant_payable','debit',o.amount_minor),
            ('payout','provider_clearing','credit',o.amount_minor)
          ) e(kind,code,side,amount_minor)
          WHERE (:merchant_id = '' OR j.merchant_id=:merchant_id) AND e.kind=o.kind AND e.amount_minor<>0
        ), actual AS (
          SELECT j.id journal_id, j.merchant_id, a.code, p.side, sum(p.amount_minor) amount_minor, count(*) n
          FROM journals j JOIN postings p ON p.journal_id=j.id JOIN accounts a ON a.id=p.account_id
          WHERE (:merchant_id = '' OR j.merchant_id=:merchant_id)
          GROUP BY j.id,j.merchant_id,a.code,p.side
        ), bad AS (
          SELECT journal_id, merchant_id,
            string_agg(code||' '||side||' expected='||coalesce(e.amount_minor,0)||' posted='||coalesce(a.amount_minor,0), ', ' ORDER BY code,side) lines
          FROM expected e FULL JOIN actual a USING(journal_id,merchant_id,code,side)
          WHERE e.amount_minor IS DISTINCT FROM a.amount_minor OR a.n<>1
          GROUP BY journal_id, merchant_id
        ), ranked AS (SELECT *,count(*) OVER() total FROM bad)
        SELECT total,merchant_id,'journal='||journal_id||' '||lines FROM ranked LIMIT 50
    """,
    "success_without_journal": """
        WITH bad AS (SELECT o.id,o.merchant_id,o.amount_minor FROM operations o
          WHERE o.status='succeeded' AND (:merchant_id = '' OR o.merchant_id=:merchant_id)
            AND (SELECT count(*) FROM journals j WHERE j.operation_id=o.id)<>1),
        ranked AS (SELECT *,count(*) OVER() total FROM bad)
        SELECT total,merchant_id,'operation='||id||' amount='||amount_minor FROM ranked LIMIT 50
    """,
    "journal_without_success": """
        WITH bad AS (SELECT j.id,j.merchant_id,o.amount_minor FROM journals j
          LEFT JOIN operations o ON o.id=j.operation_id
          WHERE (:merchant_id = '' OR j.merchant_id=:merchant_id)
            AND (o.status IS DISTINCT FROM 'succeeded' OR o.id IS NULL)),
        ranked AS (SELECT *,count(*) OVER() total FROM bad)
        SELECT total,merchant_id,'journal='||id||' amount='||coalesce(amount_minor,0) FROM ranked LIMIT 50
    """,
    "duplicate_reference": """
        WITH refs AS (
          SELECT 'provider' kind,min(merchant_id) merchant_id,provider_reference ref,count(*) n,
                 array_agg(id ORDER BY id)::text ids FROM operations
            GROUP BY provider_reference
            HAVING count(*)>1 AND (:merchant_id = '' OR bool_or(merchant_id=:merchant_id))
          UNION ALL SELECT 'order',merchant_id,order_reference,count(*),array_agg(id ORDER BY id)::text FROM payments
            WHERE (:merchant_id = '' OR merchant_id=:merchant_id)
            GROUP BY merchant_id,order_reference HAVING count(*)>1
          UNION ALL SELECT 'journal_event',merchant_id,event_reference,count(*),array_agg(id ORDER BY id)::text FROM journals
            WHERE (:merchant_id = '' OR merchant_id=:merchant_id)
            GROUP BY merchant_id,event_reference HAVING count(*)>1
        ), ranked AS (SELECT *,count(*) OVER() total FROM refs)
        SELECT total,merchant_id,'kind='||kind||' ids='||ids||' count='||n FROM ranked LIMIT 50
    """,
    "clearing_mismatch": """
        WITH op AS (SELECT merchant_id,
          coalesce(sum(amount_minor) FILTER(WHERE kind='capture' AND status='succeeded'),0) captures,
          coalesce(sum(amount_minor) FILTER(WHERE kind='refund' AND status='succeeded'),0) refunds,
          coalesce(sum(amount_minor) FILTER(WHERE kind='payout' AND status='succeeded'),0) payouts
          FROM operations WHERE (:merchant_id = '' OR merchant_id=:merchant_id) GROUP BY merchant_id),
        fees AS (SELECT p.merchant_id,coalesce(sum(p.fee_minor),0) fee FROM payments p
          JOIN operations o ON o.payment_id=p.id AND o.kind='capture' AND o.status='succeeded'
          WHERE (:merchant_id = '' OR p.merchant_id=:merchant_id) GROUP BY p.merchant_id),
        balances AS (SELECT a.merchant_id,
          coalesce(sum(p.amount_minor) FILTER(WHERE a.code='provider_clearing' AND p.side='debit'),0)-coalesce(sum(p.amount_minor) FILTER(WHERE a.code='provider_clearing' AND p.side='credit'),0) clearing,
          coalesce(sum(p.amount_minor) FILTER(WHERE a.code='merchant_payable' AND p.side='credit'),0)-coalesce(sum(p.amount_minor) FILTER(WHERE a.code='merchant_payable' AND p.side='debit'),0) payable,
          coalesce(sum(p.amount_minor) FILTER(WHERE a.code='platform_fee_revenue' AND p.side='credit'),0)-coalesce(sum(p.amount_minor) FILTER(WHERE a.code='platform_fee_revenue' AND p.side='debit'),0) revenue
          FROM accounts a LEFT JOIN postings p ON p.account_id=a.id
          WHERE (:merchant_id = '' OR a.merchant_id=:merchant_id) GROUP BY a.merchant_id),
        allm AS (SELECT m.id,coalesce(b.clearing,0) c,coalesce(b.payable,0) p,coalesce(b.revenue,0) r,
          coalesce(op.captures,0)-coalesce(op.refunds,0)-coalesce(op.payouts,0) ec,
          coalesce(f.fee,0) er,
          coalesce(op.captures,0)-coalesce(f.fee,0)-coalesce(op.refunds,0)-coalesce(op.payouts,0) ep
          FROM merchants m LEFT JOIN balances b ON b.merchant_id=m.id LEFT JOIN op ON op.merchant_id=m.id LEFT JOIN fees f ON f.merchant_id=m.id
          WHERE (:merchant_id = '' OR m.id=:merchant_id)),
        bad AS (SELECT * FROM allm WHERE c<>ec OR r<>er OR p<>ep OR c<>p+r),
        ranked AS (SELECT *,count(*) OVER() total FROM bad)
        SELECT total,id,'clearing='||c||' expected='||ec||' payable='||p||' revenue='||r FROM ranked LIMIT 50
    """,
    "negative_availability": """
        WITH payable AS (SELECT a.merchant_id,coalesce(sum(CASE WHEN p.side='credit' THEN p.amount_minor ELSE -p.amount_minor END),0) amount
          FROM accounts a LEFT JOIN postings p ON p.account_id=a.id WHERE a.code='merchant_payable'
          AND (:merchant_id = '' OR a.merchant_id=:merchant_id) GROUP BY a.merchant_id),
        holds AS (SELECT merchant_id,coalesce(sum(amount_minor),0) amount FROM reservations WHERE status='active'
          AND (:merchant_id = '' OR merchant_id=:merchant_id) GROUP BY merchant_id),
        bad AS (SELECT 'merchant' kind,p.merchant_id id,p.merchant_id,(p.amount-coalesce(h.amount,0)) available
          FROM payable p LEFT JOIN holds h USING(merchant_id) WHERE p.amount-coalesce(h.amount,0)<0
          UNION ALL SELECT 'payment',pay.id,pay.merchant_id,pay.amount_minor-
             coalesce((SELECT sum(r.amount_minor) FROM refunds r WHERE r.payment_id=pay.id AND r.status='succeeded'),0)-
             coalesce((SELECT sum(rv.amount_minor) FROM reservations rv JOIN refunds r ON r.id=rv.refund_id WHERE r.payment_id=pay.id AND rv.status='active'),0)
          FROM payments pay WHERE (:merchant_id = '' OR pay.merchant_id=:merchant_id) AND pay.status='succeeded'
            AND pay.amount_minor < coalesce((SELECT sum(r.amount_minor) FROM refunds r WHERE r.payment_id=pay.id AND r.status='succeeded'),0)+
             coalesce((SELECT sum(rv.amount_minor) FROM reservations rv JOIN refunds r ON r.id=rv.refund_id WHERE r.payment_id=pay.id AND rv.status='active'),0)),
        ranked AS (SELECT *,count(*) OVER() total FROM bad)
        SELECT total,merchant_id,kind||'='||id||' available='||available FROM ranked LIMIT 50
    """,
    "reservation_state": """
        WITH targets AS (
          SELECT r.id,r.merchant_id,r.amount_minor,r.status,'refund' kind FROM refunds r WHERE (:merchant_id = '' OR r.merchant_id=:merchant_id)
          UNION ALL SELECT p.id,p.merchant_id,p.amount_minor,p.status,'payout' FROM payouts p WHERE (:merchant_id = '' OR p.merchant_id=:merchant_id)
        ), bad AS (SELECT t.id,t.merchant_id,t.amount_minor FROM targets t
          WHERE (SELECT count(*) FROM reservations r
                 WHERE (t.kind='refund' AND r.refund_id=t.id) OR (t.kind='payout' AND r.payout_id=t.id))<>1
             OR EXISTS (SELECT 1 FROM reservations r
                 WHERE ((t.kind='refund' AND r.refund_id=t.id) OR (t.kind='payout' AND r.payout_id=t.id))
                   AND (r.amount_minor<>t.amount_minor OR r.merchant_id<>t.merchant_id))
             OR (t.status IN ('accepted','processing','unknown','awaiting_approval') AND NOT EXISTS (
                 SELECT 1 FROM reservations r WHERE ((t.kind='refund' AND r.refund_id=t.id) OR (t.kind='payout' AND r.payout_id=t.id)) AND r.status='active'))
             OR (t.status='succeeded' AND NOT EXISTS (
                 SELECT 1 FROM reservations r WHERE ((t.kind='refund' AND r.refund_id=t.id) OR (t.kind='payout' AND r.payout_id=t.id)) AND r.status='consumed'))
             OR (t.status IN ('failed','rejected','expired') AND NOT EXISTS (
                 SELECT 1 FROM reservations r WHERE ((t.kind='refund' AND r.refund_id=t.id) OR (t.kind='payout' AND r.payout_id=t.id)) AND r.status='released'))),
        stray AS (SELECT r.id,r.merchant_id,r.amount_minor FROM reservations r
          LEFT JOIN refunds f ON f.id=r.refund_id LEFT JOIN payouts p ON p.id=r.payout_id
          WHERE (:merchant_id = '' OR r.merchant_id=:merchant_id) AND
            (f.id IS NULL AND p.id IS NULL OR
             (f.id IS NOT NULL AND f.merchant_id IS DISTINCT FROM r.merchant_id) OR
             (p.id IS NOT NULL AND p.merchant_id IS DISTINCT FROM r.merchant_id))),
        allbad AS (SELECT * FROM bad UNION ALL SELECT * FROM stray), ranked AS (SELECT *,count(*) OVER() total FROM allbad)
        SELECT total,merchant_id,'reservation_owner='||id||' amount='||amount_minor FROM ranked LIMIT 50
    """,
    "status_projection": """
        WITH bad AS (
          SELECT 'payment' kind,p.id,p.merchant_id,o.amount_minor FROM payments p LEFT JOIN operations o ON o.payment_id=p.id
          WHERE (:merchant_id = '' OR p.merchant_id=:merchant_id) AND
            (o.id IS NULL OR p.status IS DISTINCT FROM o.status OR o.kind<>'capture')
          UNION ALL SELECT 'refund',r.id,r.merchant_id,r.amount_minor FROM refunds r LEFT JOIN operations o ON o.refund_id=r.id
          WHERE (:merchant_id = '' OR r.merchant_id=:merchant_id) AND
            (o.id IS NULL OR r.status IS DISTINCT FROM o.status OR o.kind<>'refund')
          UNION ALL SELECT 'payout',p.id,p.merchant_id,p.amount_minor FROM payouts p LEFT JOIN operations o ON o.payout_id=p.id
          WHERE (:merchant_id = '' OR p.merchant_id=:merchant_id) AND
            ((p.status='awaiting_approval' AND o.id IS NOT NULL) OR
             (p.status NOT IN ('awaiting_approval','rejected','expired') AND (o.id IS NULL OR p.status IS DISTINCT FROM o.status)) OR
             (p.status IN ('rejected','expired') AND o.id IS NOT NULL))
        ), ranked AS (SELECT *,count(*) OVER() total FROM bad)
        SELECT total,merchant_id,kind||'='||id||' amount='||amount_minor FROM ranked LIMIT 50
    """,
    "payout_two_people": """
        WITH bad AS (SELECT id,merchant_id,amount_minor FROM payouts WHERE (:merchant_id = '' OR merchant_id=:merchant_id)
          AND status NOT IN ('awaiting_approval','rejected','expired')
          AND (requested_by_user_id IS NULL OR approved_by_user_id IS NULL OR requested_by_user_id=approved_by_user_id)),
        ranked AS (SELECT *,count(*) OVER() total FROM bad)
        SELECT total,merchant_id,'payout='||id||' amount='||amount_minor FROM ranked LIMIT 50
    """,
    "reconciliation_totals": """
        WITH bad AS (SELECT r.id,r.merchant_id,r.difference_minor,r.provider_closing_minor,r.application_closing_minor,r.open_material_exceptions,
          (SELECT count(DISTINCT e.id) FROM reconciliation_exceptions e LEFT JOIN reconciliation_matches m ON m.exception_id=e.id AND m.merchant_id=e.merchant_id
            WHERE e.merchant_id=r.merchant_id AND e.material AND e.status IN ('open','investigating')
              AND (e.run_id=r.id OR e.last_seen_run_id=r.id OR m.run_id=r.id)) actual_open
          FROM reconciliation_runs r WHERE (:merchant_id = '' OR r.merchant_id=:merchant_id)
            AND r.status IN ('clean','pending','exceptions') AND
            (r.difference_minor<>r.provider_closing_minor-r.application_closing_minor OR
             r.open_material_exceptions<>(SELECT count(DISTINCT e.id) FROM reconciliation_exceptions e LEFT JOIN reconciliation_matches m ON m.exception_id=e.id AND m.merchant_id=e.merchant_id
               WHERE e.merchant_id=r.merchant_id AND e.material AND e.status IN ('open','investigating')
                 AND (e.run_id=r.id OR e.last_seen_run_id=r.id OR m.run_id=r.id)))),
        ranked AS (SELECT *,count(*) OVER() total FROM bad)
        SELECT total,merchant_id,'run='||id||' difference='||difference_minor||' expected='||(provider_closing_minor-application_closing_minor)||' open='||open_material_exceptions||' actual='||actual_open FROM ranked LIMIT 50
    """,
}


_TOTALS = """
    SELECT (SELECT count(*) FROM payments WHERE (:merchant_id = '' OR merchant_id=:merchant_id)) payments,
           (SELECT count(*) FROM operations WHERE (:merchant_id = '' OR merchant_id=:merchant_id)) operations,
           (SELECT count(*) FROM journals WHERE (:merchant_id = '' OR merchant_id=:merchant_id)) journals,
           count(*) postings,
           coalesce(sum(amount_minor) FILTER (WHERE side='debit'),0) debit_minor,
           coalesce(sum(amount_minor) FILTER (WHERE side='credit'),0) credit_minor
    FROM postings WHERE (:merchant_id = '' OR merchant_id=:merchant_id)
"""


def _run(session: Session, name: str, merchant_id: str | None):
    return session.execute(text(_QUERIES[name]), {"merchant_id": merchant_id or ""}).all()


def check_invariants(session: Session, merchant_id: str | None = None) -> list[Violation]:
    """Run every check; each is one set-based statement with at most 50 examples."""
    return [
        Violation(name, detail, owner)
        for name in CHECKS
        for _, owner, detail in _run(session, name, merchant_id)
    ]


def build_report(session: Session, merchant_id: str | None = None) -> dict[str, Any]:
    """The machine-readable report. The caller supplies the read-only snapshot."""
    checks = []
    for name in CHECKS:
        rows = _run(session, name, merchant_id)
        checks.append(
            {
                "name": name,
                "ok": not rows,
                "violations": int(rows[0][0]) if rows else 0,
                "examples": [detail for _, _, detail in rows],
            }
        )
    totals = session.execute(text(_TOTALS), {"merchant_id": merchant_id or ""}).one()
    return {
        "ok": all(check["ok"] for check in checks),
        "checked_at": datetime.now(UTC).isoformat().replace("+00:00", "Z"),
        "scope": merchant_id,
        "checks": checks,
        "totals": {key: int(value) for key, value in totals._mapping.items()},
    }


def add_demo_checks(session: Session, report: dict[str, Any], settings) -> dict[str, Any]:
    """Add read-only canonical checks for the latest persisted demo run.

    Processor operation count is read from the independent HTTP inspector. All accounting,
    reservation, and reconciliation figures are read from the application database.
    """
    from ledgerflow.domain.financial import account_balance, active_reserved
    from ledgerflow.persistence.models import (
        DemoRun,
        Journal,
        Operation,
        Posting,
        ReconciliationException,
        ReconciliationRun,
    )

    expected = {
        "capture_count": 1,
        "refund_count": 1,
        "payout_count": 1,
        "journal_count": 3,
        "posting_count": 7,
        "debit_turnover_minor": 24_750,
        "credit_turnover_minor": 24_750,
        "provider_clearing_minor": 250,
        "platform_fee_revenue_minor": 250,
        "merchant_payable_minor": 0,
        "active_reservations": 0,
        "final_statement_difference_minor": 0,
        "unresolved_exceptions": 0,
        "unbalanced_journals": 0,
        "independent_provider_capture_count": 1,
        "independent_provider_operation_count": 3,
    }
    run = session.scalar(
        select(DemoRun)
        .where(DemoRun.status.in_(("passed", "failed")))
        .order_by(DemoRun.created_at.desc(), DemoRun.id.desc())
        .limit(1)
    )
    checks: list[dict[str, Any]] = []

    def check(name: str, want: str | int, got: str | int) -> None:
        checks.append(
            {
                "name": f"demo.{name}",
                "expected": want,
                "actual": got,
                "ok": want == got,
                "violations": 0 if want == got else 1,
                "examples": [] if want == got else [f"expected {want}; got {got}"],
            }
        )

    check("latest_run_status", "passed", run.status if run else "none")
    if run is None:
        report["demo"] = {
            "run_id": run.id if run else None,
            "status": "none",
            "checks": checks,
        }
        report["checks"].extend(checks)
        report["ok"] = False
        return report

    for kind in ("capture", "refund", "payout"):
        actual = int(
            session.scalar(
                select(func.count())
                .select_from(Operation)
                .where(
                    Operation.merchant_id == run.merchant_id,
                    Operation.kind == kind,
                    Operation.status == "succeeded",
                )
            )
            or 0
        )
        check(f"{kind}_count", expected[f"{kind}_count"], actual)
    journal_count = int(
        session.scalar(
            select(func.count()).select_from(Journal).where(Journal.merchant_id == run.merchant_id)
        )
        or 0
    )
    posting_count = int(
        session.scalar(
            select(func.count()).select_from(Posting).where(Posting.merchant_id == run.merchant_id)
        )
        or 0
    )
    debit_total = int(
        session.scalar(
            select(func.coalesce(func.sum(Posting.amount_minor), 0)).where(
                Posting.merchant_id == run.merchant_id, Posting.side == "debit"
            )
        )
        or 0
    )
    credit_total = int(
        session.scalar(
            select(func.coalesce(func.sum(Posting.amount_minor), 0)).where(
                Posting.merchant_id == run.merchant_id, Posting.side == "credit"
            )
        )
        or 0
    )
    check("journal_count", expected["journal_count"], journal_count)
    check("posting_count", expected["posting_count"], posting_count)
    check("debit_turnover_minor", expected["debit_turnover_minor"], debit_total)
    check("credit_turnover_minor", expected["credit_turnover_minor"], credit_total)
    check(
        "provider_clearing_minor",
        expected["provider_clearing_minor"],
        account_balance(session, run.merchant_id, "provider_clearing"),
    )
    check(
        "platform_fee_revenue_minor",
        expected["platform_fee_revenue_minor"],
        account_balance(session, run.merchant_id, "platform_fee_revenue"),
    )
    check(
        "merchant_payable_minor",
        expected["merchant_payable_minor"],
        account_balance(session, run.merchant_id, "merchant_payable"),
    )
    check(
        "active_reservations",
        expected["active_reservations"],
        active_reserved(session, run.merchant_id),
    )
    unresolved = int(
        session.scalar(
            select(func.count())
            .select_from(ReconciliationException)
            .where(
                ReconciliationException.merchant_id == run.merchant_id,
                ReconciliationException.material.is_(True),
                ReconciliationException.status.in_(("open", "investigating")),
            )
        )
        or 0
    )
    check("unresolved_exceptions", expected["unresolved_exceptions"], unresolved)
    final_run_id = run.references.get("final_reconciliation_run_id")
    final_run = (
        session.get(ReconciliationRun, final_run_id) if isinstance(final_run_id, str) else None
    )
    check("final_reconciliation_status", "clean", final_run.status if final_run else "missing")
    check(
        "final_statement_difference_minor",
        expected["final_statement_difference_minor"],
        final_run.difference_minor if final_run else -1,
    )
    check(
        "final_statement_open_exceptions",
        0,
        final_run.open_material_exceptions if final_run else -1,
    )
    integrity = build_report(session, run.merchant_id)
    unbalanced = next(
        item["violations"] for item in integrity["checks"] if item["name"] == "journal_unbalanced"
    )
    check("unbalanced_journals", expected["unbalanced_journals"], unbalanced)

    provider_items: list[dict[str, Any]] | None = None
    try:
        token = settings.secret("processor_api_token")
        response = httpx.get(
            f"{settings.processor_base_url.rstrip('/')}/inspector/operations",
            headers={"Authorization": f"Bearer {token}"},
            params={"merchant_id": run.merchant_id},
            timeout=5,
        )
        if response.status_code == 200 and isinstance(response.json().get("items"), list):
            provider_items = response.json()["items"]
    except (httpx.HTTPError, ValueError, TypeError, AttributeError):
        provider_items = None
    check(
        "independent_provider_capture_count",
        expected["independent_provider_capture_count"],
        sum(item.get("kind") == "capture" for item in provider_items)
        if provider_items is not None
        else "unavailable",
    )
    check(
        "independent_provider_operation_count",
        expected["independent_provider_operation_count"],
        len(provider_items) if provider_items is not None else "unavailable",
    )

    report["demo"] = {
        "run_id": run.id,
        "merchant_id": run.merchant_id,
        "status": run.status,
        "checks": checks,
    }
    report["checks"].extend(checks)
    report["ok"] = bool(report["ok"] and all(item["ok"] for item in checks))
    return report
