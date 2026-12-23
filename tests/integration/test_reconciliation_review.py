"""Reconciliation defects found in review: each test failed before its fix."""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta

import pytest
from sqlalchemy import select
from tests.integration.test_milestone_three_required import _user
from tests.integration.test_reconciliation_required import (
    DEADLINE,
    END,
    START,
    _api_client,
    _import_statement,
    _latest_exception,
    _line,
    _payment_command,
    _queue_and_run,
    _settle_capture,
)

from ledgerflow.domain.reconciliation import (
    create_reconciliation_run,
    exception_resolve,
    process_due_reconciliation_runs,
    validate_statement_csv,
)
from ledgerflow.persistence.models import (
    ReconciliationException,
    ReconciliationRun,
    StatementVersion,
)

pytestmark = pytest.mark.integration


def _runs(db, statement_id: str) -> list[ReconciliationRun]:
    with db["factory"]() as session:
        return list(
            session.scalars(
                select(ReconciliationRun)
                .where(ReconciliationRun.statement_version_id == statement_id)
                .order_by(ReconciliationRun.created_at, ReconciliationRun.id)
            )
        )


def _queue(db, statement_id: str, now) -> str:
    with db["factory"].begin() as session:
        run, _ = create_reconciliation_run(
            session,
            session.get(StatementVersion, statement_id),
            actor_type="system",
            actor_id="test-runner",
            now=now,
            correlation_id="cor_review_run",
        )
        return run.id


def _resolve(db, exception_id: str, evidence_run_id: str) -> None:
    reviewer = _user(db, f"reviewer-{exception_id[-12:]}", "reviewer")
    with db["factory"].begin() as session:
        exception_resolve(
            session,
            session.get(ReconciliationException, exception_id),
            reviewer_id=reviewer,
            reason="The later run no longer shows this problem.",
            evidence_run_id=evidence_run_id,
            correlation_id="cor_review_resolve",
        )


def test_finished_rechecks_do_not_starve_new_runs(db):
    """Rechecked runs stayed due for ever and filled the batch."""
    for index in range(3):
        statement_id, _ = _import_statement(
            db, f"starve-{index}", 1, [_line(f"cap_starve_{index}", "capture", 100 + index)]
        )
        assert _queue_and_run(db, statement_id, END + timedelta(seconds=10)).status == "pending"
    assert process_due_reconciliation_runs(db["factory"], DEADLINE, batch_size=3) == 3
    fresh, _ = _import_statement(db, "starve-new", 1, [_line("cap_starve_new", "capture", 900)])
    run_id = _queue(db, fresh, DEADLINE + timedelta(seconds=1))
    assert (
        process_due_reconciliation_runs(
            db["factory"], DEADLINE + timedelta(seconds=2), batch_size=3
        )
        == 1
    )
    assert _runs(db, fresh)[0].id == run_id and _runs(db, fresh)[0].status == "exceptions"


def test_run_with_exception_and_timing_item_is_rechecked(db):
    operation = _settle_capture(db, "REVIEW-MIXED")
    statement_id, _ = _import_statement(
        db,
        "mixed",
        1,
        [
            _line(operation.provider_reference, "capture", 12600),
            _line("cap_mixed_late", "capture", 700, line_id="L2"),
        ],
    )
    first = _queue_and_run(db, statement_id, END + timedelta(seconds=10))
    assert first.status == "exceptions" and first.counts["timing_pending"] == 1
    assert process_due_reconciliation_runs(db["factory"], DEADLINE) == 1
    later = _runs(db, statement_id)[-1]
    assert later.id != first.id
    assert later.counts["timing_pending"] == 0 and later.counts["missing_locally"] == 1


def test_superseded_revision_is_not_rechecked_or_rerun(db):
    """An outdated revision could open an exception that no later run was able to clear."""
    operation = _settle_capture(db, "REVIEW-SUPERSEDED")
    old, _ = _import_statement(db, "superseded", 1, [])
    assert _queue_and_run(db, old, END + timedelta(seconds=10)).status == "pending"
    new, _ = _import_statement(
        db, "superseded", 2, [_line(operation.provider_reference, "capture", 12500)]
    )
    assert _queue_and_run(db, new, END + timedelta(seconds=20)).status == "clean"
    assert process_due_reconciliation_runs(db["factory"], DEADLINE) == 0
    assert len(_runs(db, old)) == 1

    client, headers, _ = _api_client(db, "review-superseded-operator", "operator")
    response = client.post(
        f"/v1/merchants/{db['merchant']}/reconciliation-runs",
        headers=headers,
        json={"statement_id": old},
    )
    client.close()
    assert response.status_code == 409, response.text
    assert response.json()["error"]["code"] == "statement_superseded"
    assert len(_runs(db, old)) == 1


def test_line_removed_by_corrected_revision_can_be_resolved(db):
    operation = _settle_capture(db, "REVIEW-BOGUS")
    good = _line(operation.provider_reference, "capture", 12500)
    wrong, _ = _import_statement(
        db, "bogus-line", 1, [good, _line("cap_never_existed", "capture", 300, line_id="L2")]
    )
    first = _queue_and_run(db, wrong, END + timedelta(minutes=10))
    exception = _latest_exception(db, first.id)
    assert exception.reason == "missing_locally"

    unrelated, _ = _import_statement(
        db, "another-period", 1, [], opening=12500, start=END, end=END + timedelta(days=1)
    )
    other = _queue_and_run(db, unrelated, END + timedelta(days=2))
    with pytest.raises(ValueError, match="evidence_does_not_prove_match"):
        _resolve(db, exception.id, other.id)

    corrected, _ = _import_statement(db, "bogus-line", 2, [good])
    evidence = _queue_and_run(db, corrected, END + timedelta(days=2, minutes=1))
    assert evidence.status == "clean"
    client, headers, _ = _api_client(db, "review-bogus-reviewer", "reviewer")
    url = f"/v1/merchants/{db['merchant']}/exceptions/{exception.id}"
    view = client.get(url).json()
    assert view["can_resolve"] is True and view["evidence_run_id"] == evidence.id
    assert first.id in {entry.get("run_id") for entry in view["history"]} | {view["run_id"]}
    resolved = client.post(
        f"{url}/resolve",
        headers=headers,
        json={
            "reason": "The provider removed the line it had listed by mistake.",
            "evidence_run_id": view["evidence_run_id"],
        },
    )
    client.close()
    assert resolved.status_code == 200, resolved.text


def test_wrong_kind_line_can_be_resolved_after_correction(db):
    operation = _settle_capture(db, "REVIEW-KIND")
    wrong, _ = _import_statement(
        db, "wrong-kind", 1, [_line(operation.provider_reference, "refund", -12500)]
    )
    first = _queue_and_run(db, wrong, END + timedelta(minutes=10))
    assert first.counts["conflicting_identity"] == 2
    corrected, _ = _import_statement(
        db, "wrong-kind", 2, [_line(operation.provider_reference, "capture", 12500)]
    )
    evidence = _queue_and_run(db, corrected, END + timedelta(minutes=11))
    with db["factory"]() as session:
        ids = session.scalars(select(ReconciliationException.id)).all()
    assert len(ids) == 2
    for exception_id in ids:
        _resolve(db, exception_id, evidence.id)
    assert _runs(db, wrong)[0].open_material_exceptions == 0


def test_corrected_opening_balance_is_a_new_version_and_resolves(db):
    """Same lines, only the opening balance corrected: this was taken for the old content."""
    wrong, _ = _import_statement(db, "opening", 1, [], opening=100)
    first = _queue_and_run(db, wrong, END + timedelta(minutes=10))
    exception = _latest_exception(db, first.id)
    with pytest.raises(ValueError, match="statement_revision_conflict"):
        _import_statement(db, "opening", 1, [], opening=0)
    corrected, existing = _import_statement(db, "opening", 2, [], opening=0)
    assert not existing and corrected != wrong
    evidence = _queue_and_run(db, corrected, END + timedelta(minutes=11))
    assert evidence.status == "clean"
    _resolve(db, exception.id, evidence.id)


def test_opening_differences_of_two_periods_are_two_exceptions(db):
    first, _ = _import_statement(db, "period-one", 1, [], opening=100)
    second, _ = _import_statement(
        db, "period-two", 1, [], opening=250, start=END, end=END + timedelta(days=1)
    )
    _queue_and_run(db, first, END + timedelta(minutes=10))
    _queue_and_run(db, second, END + timedelta(days=2))
    with db["factory"]() as session:
        rows = session.scalars(select(ReconciliationException)).all()
        assert sorted(row.difference_minor for row in rows) == [100, 250]


def test_superseded_run_is_not_evidence(db):
    operation = _payment_command(db, "REVIEW-OLD-PROOF")
    lines = [_line(operation.provider_reference, "capture", 12500)]
    first, _ = _import_statement(db, "old-proof", 1, lines)
    seen = _queue_and_run(db, first, END + timedelta(minutes=10))
    exception = _latest_exception(db, seen.id)
    _settle_capture_operation(db, operation.id)
    proof = _queue_and_run(db, first, END + timedelta(minutes=11))
    assert proof.status == "clean"
    _import_statement(db, "old-proof", 2, [_line(operation.provider_reference, "capture", 12600)])
    with pytest.raises(ValueError, match="evidence_does_not_prove_match"):
        _resolve(db, exception.id, proof.id)


def _settle_capture_operation(db, operation_id: str) -> None:
    from ledgerflow.domain.transitions import apply_provider_fact

    with db["factory"].begin() as session:
        apply_provider_fact(
            session,
            operation_id=operation_id,
            status="succeeded",
            correlation_id="cor_review_settle",
            effective_at=(START + timedelta(hours=9)).isoformat(),
        )


def test_runs_finishing_together_share_one_exception(db):
    operation = _settle_capture(db, "REVIEW-TOGETHER")
    line = _line(operation.provider_reference, "capture", 12600)
    run_ids = []
    for index in range(4):
        lines = [{**line, "line_id": f"L{index}"}]
        statement_id, _ = _import_statement(db, f"together-{index}", 1, lines)
        run_ids.append(_queue(db, statement_id, END + timedelta(minutes=10, seconds=index)))

    from ledgerflow.domain.reconciliation import process_reconciliation_run

    now = END + timedelta(minutes=11)
    with ThreadPoolExecutor(max_workers=4) as pool:
        done = list(
            pool.map(
                lambda run_id: process_reconciliation_run(db["factory"], run_id, now=now), run_ids
            )
        )
    assert done == [True] * 4
    with db["factory"]() as session:
        assert len(session.scalars(select(ReconciliationException.id)).all()) == 1


def test_one_failing_run_does_not_stop_the_others(db, monkeypatch):
    from ledgerflow.domain import reconciliation

    bad, _ = _import_statement(db, "failing", 1, [_line("cap_failing", "capture", 1)])
    good, _ = _import_statement(db, "working", 1, [_line("cap_working", "capture", 2)])
    _queue(db, bad, END + timedelta(minutes=10))
    _queue(db, good, END + timedelta(minutes=10, seconds=1))
    build = reconciliation._build_matches

    def explode(external, application, **kwargs):
        if external and external[0]["operation_reference"] == "cap_failing":
            raise OverflowError("synthetic")
        return build(external, application, **kwargs)

    monkeypatch.setattr(reconciliation, "_build_matches", explode)
    process_due_reconciliation_runs(db["factory"], END + timedelta(minutes=11))
    assert _runs(db, bad)[0].status == "failed" and _runs(db, bad)[0].completed_at is not None
    assert _runs(db, good)[0].status == "exceptions"

    monkeypatch.undo()
    retry = _queue_and_run(db, bad, END + timedelta(minutes=12))
    assert retry.status == "exceptions"


def test_balance_outside_supported_range_is_rejected():
    checked = validate_statement_csv(
        "line_id,operation_reference,kind,amount_minor,currency,effective_at\n",
        currency="GBP",
        opening_balance_minor=2**63 - 1,
        closing_balance_minor=2**63 - 1,
        period_start=START,
        period_end=END,
    )
    assert not checked.valid and checked.errors[0]["code"] == "balance_out_of_range"
