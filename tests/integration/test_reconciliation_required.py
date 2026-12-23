"""Required real-PostgreSQL reconciliation, exception and payout-hold checks."""

from __future__ import annotations

import csv
import hashlib
import io
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, event, func, select, text
from sqlalchemy.exc import DBAPIError
from tests.integration.test_milestone_three_required import _user

from ledgerflow.api.app import create_app
from ledgerflow.domain.financial import (
    decide_payout,
    reconciliation_hold,
    request_payout,
)
from ledgerflow.domain.payments import DomainConflict, submit_payment
from ledgerflow.domain.reconciliation import (
    CSV_HEADER,
    create_reconciliation_run,
    exception_assign,
    exception_note,
    exception_resolve,
    find_or_create_statement,
    process_due_reconciliation_runs,
    process_due_statement_imports,
    process_reconciliation_run,
    validate_statement_csv,
)
from ledgerflow.domain.transitions import apply_provider_fact
from ledgerflow.ids import new_id
from ledgerflow.persistence.models import (
    AuditEvent,
    Journal,
    Operation,
    Posting,
    ReconciliationException,
    ReconciliationExceptionHistory,
    ReconciliationMatch,
    ReconciliationRun,
    StatementImportJob,
    StatementLine,
    StatementVersion,
)
from ledgerflow.workers.provider import resolve_provider_operation

pytestmark = pytest.mark.integration

START = datetime(2026, 1, 15, tzinfo=UTC)
END = START + timedelta(days=1)
DEADLINE = END + timedelta(seconds=300)


def _line(
    reference: str, kind: str, amount: int, *, at: datetime | None = None, line_id: str = "L1"
):
    when = at or START + timedelta(hours=9)
    return {
        "line_id": line_id,
        "operation_reference": reference,
        "kind": kind,
        "amount_minor": amount,
        "currency": "GBP",
        "effective_at": when.isoformat().replace("+00:00", "Z"),
    }


def _csv_text(lines: list[dict]) -> str:
    output = io.StringIO(newline="")
    writer = csv.writer(output, lineterminator="\n")
    writer.writerow(CSV_HEADER)
    for line in lines:
        writer.writerow([line[key] for key in CSV_HEADER])
    return output.getvalue()


def _import_statement(
    db,
    statement_identifier: str,
    revision: int,
    lines: list[dict],
    *,
    opening: int = 0,
    closing: int | None = None,
    start: datetime = START,
    end: datetime = END,
    csv_text: str | None = None,
):
    source = csv_text if csv_text is not None else _csv_text(lines)
    if closing is None:
        closing = opening + sum(line["amount_minor"] for line in lines)
    checked = validate_statement_csv(
        source,
        currency="GBP",
        opening_balance_minor=opening,
        closing_balance_minor=closing,
        period_start=start,
        period_end=end,
    )
    assert checked.valid, checked.errors
    with db["factory"].begin() as session:
        row, existing = find_or_create_statement(
            session,
            merchant_id=db["merchant"],
            organisation_id=db["org"],
            statement_identifier=statement_identifier,
            revision=revision,
            source="csv",
            currency="GBP",
            opening_balance_minor=opening,
            closing_balance_minor=closing,
            period_start=start,
            period_end=end,
            checksum=hashlib.sha256(source.encode("utf-8")).hexdigest(),
            lines=checked.lines,
            actor_type="system",
            actor_id="test-importer",
            user_id=None,
            correlation_id="cor_m4_test_import",
        )
        return row.id, existing


def _payment_command(db, order: str, gross: int = 12500) -> Operation:
    with db["factory"].begin() as session:
        _, result = submit_payment(
            session,
            merchant_id=db["merchant"],
            idempotency_key=f"capture-{order}",
            order_reference=order,
            amount_minor=gross,
            currency="GBP",
            payment_method="sim_success",
            correlation_id="cor_m4_payment",
        )
        operation_id = result["operation_id"]
    with db["factory"]() as session:
        return session.get(Operation, operation_id)


def _settle_capture(db, order: str, gross: int = 12500, *, at: datetime | None = None):
    operation = _payment_command(db, order, gross)
    with db["factory"].begin() as session:
        apply_provider_fact(
            session,
            operation_id=operation.id,
            status="succeeded",
            correlation_id="cor_m4_capture_settled",
            effective_at=(at or START + timedelta(hours=9)).isoformat(),
            occurred_at=(at or START + timedelta(hours=9)).isoformat(),
        )
    with db["factory"]() as session:
        return session.get(Operation, operation.id)


def _queue_and_run(db, statement_id: str, now: datetime):
    with db["factory"].begin() as session:
        statement = session.get(StatementVersion, statement_id)
        assert statement is not None
        run, _ = create_reconciliation_run(
            session,
            statement,
            actor_type="system",
            actor_id="test-runner",
            now=now,
            correlation_id="cor_m4_run",
        )
        run_id = run.id
    assert process_reconciliation_run(db["factory"], run_id, now=now)
    with db["factory"]() as session:
        return session.get(ReconciliationRun, run_id)


def _api_client(db, username: str, role: str = "operator"):
    user_id = _user(db, username, role)
    client = TestClient(create_app(db["settings"], db["factory"]))
    response = client.post(
        "/v1/auth/login", json={"username": username, "password": "demo-password-123"}
    )
    assert response.status_code == 200, response.text
    return client, {"X-CSRF-Token": response.json()["csrf_token"]}, user_id


def _latest_exception(db, run_id: str) -> ReconciliationException:
    with db["factory"]() as session:
        row = session.scalar(
            select(ReconciliationException).where(ReconciliationException.run_id == run_id)
        )
        assert row is not None
        return row


def test_exact_statement_is_clean(db):
    operation = _settle_capture(db, "M4-EXACT")
    statement_id, _ = _import_statement(
        db, "willow-exact", 1, [_line(operation.provider_reference, "capture", 12500)]
    )
    run = _queue_and_run(db, statement_id, END + timedelta(minutes=10))
    assert run.status == "clean"
    assert run.counts["exact"] == 1
    assert run.difference_minor == 0
    assert run.open_material_exceptions == 0


def test_missing_at_provider_after_grace(db):
    operation = _settle_capture(db, "M4-MISSING-PROVIDER")
    statement_id, _ = _import_statement(db, "willow-missing-provider", 1, [])
    run = _queue_and_run(db, statement_id, END + timedelta(minutes=10))
    assert run.status == "exceptions"
    assert run.counts["missing_at_provider"] == 1
    with db["factory"]() as session:
        match = session.scalar(
            select(ReconciliationMatch).where(ReconciliationMatch.run_id == run.id)
        )
        assert match.operation_reference == operation.provider_reference


def test_missing_locally(db):
    statement_id, _ = _import_statement(
        db, "willow-missing-local", 1, [_line("cap_missing_local", "capture", 12500)]
    )
    run = _queue_and_run(db, statement_id, END + timedelta(minutes=10))
    assert run.counts["missing_locally"] == 1
    assert run.status == "exceptions"


def test_wrong_amount_reports_signed_difference(db):
    operation = _settle_capture(db, "M4-WRONG-AMOUNT")
    statement_id, _ = _import_statement(
        db, "willow-wrong-amount", 1, [_line(operation.provider_reference, "capture", 12600)]
    )
    run = _queue_and_run(db, statement_id, END + timedelta(minutes=10))
    assert run.counts["amount_mismatch"] == 1
    assert run.difference_minor == 100
    assert run.unmatched_provider_minor == 12600
    assert run.unmatched_application_minor == 12500


def test_duplicate_source_reference_is_surfaced(db):
    operation = _settle_capture(db, "M4-DUPLICATE")
    lines = [
        _line(operation.provider_reference, "capture", 12500, line_id="L1"),
        _line(operation.provider_reference, "capture", 12500, line_id="L2"),
    ]
    statement_id, _ = _import_statement(db, "willow-duplicate", 1, lines)
    run = _queue_and_run(db, statement_id, END + timedelta(minutes=10))
    assert run.counts["duplicate"] == 2
    assert run.status == "exceptions"
    assert run.difference_minor == 12500
    with db["factory"]() as session:
        matches = session.scalars(
            select(ReconciliationMatch).where(ReconciliationMatch.run_id == run.id)
        ).all()
        assert sum(match.difference_minor for match in matches) == run.difference_minor
        assert sorted(match.difference_minor for match in matches) == [0, 12500]


def test_conflicting_identity(db):
    operation = _settle_capture(db, "M4-CONFLICTING-IDENTITY")
    statement_id, _ = _import_statement(
        db,
        "willow-conflicting-identity",
        1,
        [_line(operation.provider_reference, "refund", -1000)],
    )
    run = _queue_and_run(db, statement_id, END + timedelta(minutes=10))
    assert run.counts["conflicting_identity"] == 2
    assert run.status == "exceptions"


def test_late_arrival_inside_grace_is_pending_then_exact(db):
    operation = _payment_command(db, "M4-LATE-INSIDE")
    statement_id, _ = _import_statement(
        db,
        "willow-late-inside",
        1,
        [_line(operation.provider_reference, "capture", 12500, at=END - timedelta(seconds=30))],
    )
    run = _queue_and_run(db, statement_id, END + timedelta(minutes=2))
    assert run.status == "pending"
    assert run.counts["timing_pending"] == 1
    assert run.next_recheck_at == DEADLINE
    with db["factory"].begin() as session:
        apply_provider_fact(
            session,
            operation_id=operation.id,
            status="succeeded",
            correlation_id="cor_m4_late_arrival",
            effective_at=(END - timedelta(seconds=30)).isoformat(),
        )
    assert process_due_reconciliation_runs(db["factory"], DEADLINE - timedelta(seconds=1)) == 0
    assert process_due_reconciliation_runs(db["factory"], DEADLINE) == 1
    with db["factory"]() as session:
        old = session.get(ReconciliationRun, run.id)
        later = session.scalar(
            select(ReconciliationRun)
            .where(
                ReconciliationRun.statement_version_id == statement_id,
                ReconciliationRun.id != run.id,
            )
            .order_by(ReconciliationRun.created_at.desc(), ReconciliationRun.id.desc())
        )
        old_match = session.scalar(
            select(ReconciliationMatch).where(ReconciliationMatch.run_id == run.id)
        )
        later_match = session.scalar(
            select(ReconciliationMatch).where(ReconciliationMatch.run_id == later.id)
        )
        assert old.status == "pending" and old_match.reason == "timing_pending"
        assert later.status == "clean"
        assert later.counts["exact"] == 1 and later_match.reason == "exact"


def test_late_arrival_after_grace_is_missing(db):
    operation = _payment_command(db, "M4-LATE-AFTER")
    statement_id, _ = _import_statement(
        db,
        "willow-late-after",
        1,
        [_line(operation.provider_reference, "capture", 12500, at=END - timedelta(seconds=30))],
    )
    run = _queue_and_run(db, statement_id, DEADLINE + timedelta(seconds=1))
    assert run.counts["missing_locally"] == 1
    assert run.next_recheck_at is None


def test_recheck_is_scheduled_with_injected_clock(db):
    statement_id, _ = _import_statement(
        db, "willow-schedule-recheck", 1, [_line("cap_recheck", "capture", 1000)]
    )
    run = _queue_and_run(db, statement_id, END + timedelta(seconds=45))
    assert run.next_recheck_at == DEADLINE


def test_offsetting_discrepancies_are_not_clean(db):
    first = _settle_capture(db, "M4-OFFSET-A", 1000)
    second = _settle_capture(db, "M4-OFFSET-B", 1000)
    lines = [
        _line(first.provider_reference, "capture", 1100, line_id="L1"),
        _line(second.provider_reference, "capture", 900, line_id="L2"),
    ]
    statement_id, _ = _import_statement(db, "willow-offsetting", 1, lines, closing=2000)
    run = _queue_and_run(db, statement_id, END + timedelta(minutes=10))
    assert run.difference_minor == 0
    assert run.counts["amount_mismatch"] == 2
    assert run.open_material_exceptions == 2
    assert run.status == "exceptions"


@pytest.mark.parametrize(
    ("source", "code"),
    [
        ("line_id,wrong,kind,amount_minor,currency,effective_at\n", "invalid_header"),
        (
            "line_id,operation_reference,kind,amount_minor,currency,effective_at\nL1,cap_a,capture,10,GBP\n",
            "invalid_column_count",
        ),
        (
            "line_id,operation_reference,kind,amount_minor,currency,effective_at\nL1,cap_a,capture,10,GBP,not-a-time\n",
            "invalid_timestamp",
        ),
        (
            "line_id,operation_reference,kind,amount_minor,currency,effective_at\nL1,cap_a,capture,1.5,GBP,2026-01-15T09:00:00Z\n",
            "invalid_amount",
        ),
        (
            "line_id,operation_reference,kind,amount_minor,currency,effective_at\nL1,ref_a,refund,10,GBP,2026-01-15T09:00:00Z\n",
            "invalid_amount_sign",
        ),
        (
            "line_id,operation_reference,kind,amount_minor,currency,effective_at\nL1,cap_a,capture,10,USD,2026-01-15T09:00:00Z\n",
            "currency_mismatch",
        ),
        (
            "line_id,operation_reference,kind,amount_minor,currency,effective_at\nL1,cap_a,capture,10,GBP,2026-01-14T23:59:59Z\n",
            "timestamp_outside_period",
        ),
        (
            'line_id,operation_reference,kind,amount_minor,currency,effective_at\n"unterminated',
            "malformed_csv",
        ),
    ],
)
def test_malformed_files_are_rejected_whole_with_row_numbers(db, source, code):
    result = validate_statement_csv(
        source,
        currency="GBP",
        opening_balance_minor=0,
        closing_balance_minor=0,
        period_start=START,
        period_end=END,
    )
    assert not result.valid
    assert result.lines == []
    diagnostic = next(error for error in result.errors if error["code"] == code)
    assert diagnostic.get("row") in {1, 2}


def test_diagnostics_never_echo_cell_contents(db):
    client, headers, _ = _api_client(db, "m4-diagnostic-operator")
    secret_cell = "PRIVATE_CELL_VALUE_91F2"
    source = _csv_text([_line("cap_safe", "capture", 1000)])
    source = source.replace("2026-01-15T09:00:00Z", secret_cell)
    response = client.post(
        f"/v1/merchants/{db['merchant']}/statements/import",
        headers=headers,
        json={
            "source": "csv",
            "statement_identifier": "diagnostic-safe",
            "revision": 1,
            "currency": "GBP",
            "opening_balance_minor": 0,
            "closing_balance_minor": 1000,
            "period_start": START.isoformat(),
            "period_end": END.isoformat(),
            "csv": source,
        },
    )
    assert response.status_code == 202, response.text
    assert secret_cell not in response.text
    import_id = response.json()["import_id"]
    assert response.json()["status"] == "queued"
    assert process_due_statement_imports(db["factory"], now=END) == 1
    result = client.get(
        f"/v1/merchants/{db['merchant']}/statement-imports/{import_id}", headers=headers
    )
    assert result.status_code == 200
    assert result.json()["status"] == "rejected"
    assert result.json()["errors"][0]["row"] == 2
    assert secret_cell not in result.text
    client.close()


def test_size_and_row_limits(db):
    too_large = validate_statement_csv(
        "x" * (1_048_577),
        currency="GBP",
        opening_balance_minor=0,
        closing_balance_minor=0,
        period_start=START,
        period_end=END,
    )
    assert too_large.errors[0]["code"] == "file_too_large"
    many = [_line(f"cap_{ix}", "capture", 1, line_id=f"L{ix}") for ix in range(10001)]
    limited = validate_statement_csv(
        _csv_text(many),
        currency="GBP",
        opening_balance_minor=0,
        closing_balance_minor=10000,
        period_start=START,
        period_end=END,
    )
    assert any(error["code"] == "too_many_rows" for error in limited.errors)


def test_opening_plus_lines_must_equal_closing(db):
    result = validate_statement_csv(
        _csv_text([_line("cap_close", "capture", 1000)]),
        currency="GBP",
        opening_balance_minor=50,
        closing_balance_minor=1051,
        period_start=START,
        period_end=END,
    )
    assert not result.valid
    assert any(error["code"] == "closing_balance_mismatch" for error in result.errors)


def test_repeated_import_returns_existing_statement(db):
    lines = [_line("cap_repeat", "capture", 1000)]
    first, first_existing = _import_statement(db, "willow-repeat", 1, lines)
    second, second_existing = _import_statement(db, "willow-repeat", 1, lines)
    assert first == second
    assert first_existing is False
    assert second_existing is True
    with db["factory"]() as session:
        assert session.scalar(select(func.count()).select_from(StatementVersion)) == 1


def test_concurrent_identical_imports_create_one_statement(db):
    lines = [_line("cap_concurrent", "capture", 1000)]
    source = _csv_text(lines)
    parsed = validate_statement_csv(
        source,
        currency="GBP",
        opening_balance_minor=0,
        closing_balance_minor=1000,
        period_start=START,
        period_end=END,
    )
    checksum = hashlib.sha256(source.encode()).hexdigest()

    def import_once():
        with db["factory"].begin() as session:
            row, existing = find_or_create_statement(
                session,
                merchant_id=db["merchant"],
                organisation_id=db["org"],
                statement_identifier="willow-concurrent",
                revision=1,
                source="csv",
                currency="GBP",
                opening_balance_minor=0,
                closing_balance_minor=1000,
                period_start=START,
                period_end=END,
                checksum=checksum,
                lines=parsed.lines,
                actor_type="system",
                actor_id="concurrent-test",
                user_id=None,
                correlation_id="cor_m4_concurrent",
            )
            return row.id, existing

    with ThreadPoolExecutor(max_workers=8) as pool:
        results = list(pool.map(lambda _: import_once(), range(8)))
    assert len({row_id for row_id, _ in results}) == 1
    assert sum(1 for _, existing in results if not existing) == 1
    with db["factory"]() as session:
        assert session.scalar(select(func.count()).select_from(StatementVersion)) == 1


def test_changed_content_at_same_revision_conflicts(db):
    _import_statement(db, "willow-same-revision", 1, [_line("cap_revision", "capture", 1000)])
    source = _csv_text([_line("cap_revision", "capture", 1100)])
    parsed = validate_statement_csv(
        source,
        currency="GBP",
        opening_balance_minor=0,
        closing_balance_minor=1100,
        period_start=START,
        period_end=END,
    )
    with (
        db["factory"].begin() as session,
        pytest.raises(ValueError, match="statement_revision_conflict"),
    ):
        find_or_create_statement(
            session,
            merchant_id=db["merchant"],
            organisation_id=db["org"],
            statement_identifier="willow-same-revision",
            revision=1,
            source="csv",
            currency="GBP",
            opening_balance_minor=0,
            closing_balance_minor=1100,
            period_start=START,
            period_end=END,
            checksum=hashlib.sha256(source.encode()).hexdigest(),
            lines=parsed.lines,
            actor_type="system",
            actor_id="test-importer",
            user_id=None,
            correlation_id="cor_m4_revision_conflict",
        )


def test_higher_revision_supersedes_and_history_stays(db):
    first, _ = _import_statement(
        db, "willow-versioned", 1, [_line("cap_versioned", "capture", 1000)]
    )
    second, _ = _import_statement(
        db, "willow-versioned", 2, [_line("cap_versioned", "capture", 1100)]
    )
    with db["factory"]() as session:
        old, new = session.get(StatementVersion, first), session.get(StatementVersion, second)
        assert old.superseded_by == second
        assert new.revision == 2
        assert session.scalar(select(func.count()).select_from(StatementLine)) == 2


def test_statement_rows_are_immutable_in_database(db):
    statement_id, _ = _import_statement(
        db, "willow-immutable", 1, [_line("cap_immutable", "capture", 1000)]
    )
    with db["factory"]() as session:
        line_id = session.scalar(
            select(StatementLine.id).where(StatementLine.statement_version_id == statement_id)
        )
    owner_engine = create_engine(
        db["settings"].database_url("owner", db["database"]), pool_pre_ping=True
    )
    try:
        with pytest.raises(DBAPIError), owner_engine.begin() as connection:
            connection.execute(
                text("UPDATE statement_lines SET amount_minor=900 WHERE id=:id"), {"id": line_id}
            )
        with pytest.raises(DBAPIError), owner_engine.begin() as connection:
            connection.execute(text("DELETE FROM statement_lines WHERE id=:id"), {"id": line_id})
        with pytest.raises(DBAPIError), owner_engine.begin() as connection:
            connection.execute(
                text(
                    "INSERT INTO statement_lines "
                    "(id, statement_version_id, row_number, line_id, operation_reference, "
                    "kind, amount_minor, currency, effective_at) "
                    "VALUES (:id, :statement, 3, 'late-row', 'cap_late_row', 'capture', "
                    "1000, 'GBP', :at)"
                ),
                {
                    "id": new_id("sln"),
                    "statement": statement_id,
                    "at": START + timedelta(hours=9),
                },
            )
    finally:
        owner_engine.dispose()


def test_second_run_creates_no_duplicate_match(db):
    operation = _settle_capture(db, "M4-IDEMPOTENT-RUN")
    statement_id, _ = _import_statement(
        db, "willow-idempotent-run", 1, [_line(operation.provider_reference, "capture", 12500)]
    )
    now = END + timedelta(minutes=10)
    first = _queue_and_run(db, statement_id, now)
    with db["factory"].begin() as session:
        second, existing = create_reconciliation_run(
            session,
            session.get(StatementVersion, statement_id),
            actor_type="system",
            actor_id="second-run-request",
            now=now + timedelta(seconds=1),
            correlation_id="cor_m4_repeat_run",
        )
        assert existing and second.id == first.id
    assert not process_reconciliation_run(db["factory"], first.id, now=now + timedelta(seconds=2))
    with db["factory"]() as session:
        assert session.scalar(select(func.count()).select_from(ReconciliationMatch)) == 1


def test_run_never_writes_journals(db):
    operation = _settle_capture(db, "M4-NO-JOURNAL")
    statement_id, _ = _import_statement(
        db, "willow-no-journal", 1, [_line(operation.provider_reference, "capture", 12500)]
    )
    with db["factory"]() as session:
        before = session.scalar(select(func.count()).select_from(Journal))
    _queue_and_run(db, statement_id, END + timedelta(minutes=10))
    with db["factory"]() as session:
        after = session.scalar(select(func.count()).select_from(Journal))
    assert before == after == 1


def test_internal_and_external_sides_use_separate_sources(db):
    operation = _settle_capture(db, "M4-INDEPENDENT-SIDES")
    statement_id, _ = _import_statement(
        db, "willow-independent", 1, [_line(operation.provider_reference, "capture", 12500)]
    )
    queries: list[str] = []

    def observe(connection, cursor, statement, parameters, context, executemany):
        del connection, cursor, parameters, context, executemany
        if statement.lstrip().upper().startswith("SELECT"):
            queries.append(statement.lower())

    event.listen(db["engine"], "before_cursor_execute", observe)
    try:
        run = _queue_and_run(db, statement_id, END + timedelta(minutes=10))
    finally:
        event.remove(db["engine"], "before_cursor_execute", observe)
    ext_queries = [query for query in queries if "statement_lines" in query]
    internal_queries = [query for query in queries if "postings" in query]
    assert ext_queries and internal_queries
    assert all("postings" not in query for query in ext_queries)
    assert all("statement_lines" not in query for query in internal_queries)
    assert run.counts["exact"] == 1


def test_open_exception_blocks_payout_request_approval_and_dispatch(db, live_processor):
    operation = _settle_capture(db, "M4-PAYOUT-HOLD")
    requester = _user(db, "m4-hold-requester")
    reviewer = _user(db, "m4-hold-reviewer", "reviewer")
    with db["factory"].begin() as session:
        approved_before_hold = request_payout(
            session,
            merchant_id=db["merchant"],
            amount_minor=1000,
            idempotency_key="hold-approved-before",
            correlation_id="cor_hold_first",
            actor_id=requester,
            key_id=None,
        )["payout_id"]
        pending_at_hold = request_payout(
            session,
            merchant_id=db["merchant"],
            amount_minor=1000,
            idempotency_key="hold-pending-at-hold",
            correlation_id="cor_hold_second",
            actor_id=requester,
            key_id=None,
        )["payout_id"]
        decide_payout(
            session,
            merchant_id=db["merchant"],
            payout_id=approved_before_hold,
            reviewer_id=reviewer,
            approve=True,
            reason=None,
            correlation_id="cor_hold_approve_first",
            idempotency_key="hold-approve-first",
        )
        dispatch_operation_id = session.scalar(
            select(Operation.id).where(Operation.payout_id == approved_before_hold)
        )
    statement_id, _ = _import_statement(
        db,
        "willow-payout-hold",
        1,
        [_line(operation.provider_reference, "capture", 12600)],
    )
    run = _queue_and_run(db, statement_id, END + timedelta(minutes=10))
    assert run.open_material_exceptions == 1
    with db["factory"].begin() as session:
        with pytest.raises(DomainConflict, match="reconciliation_hold"):
            request_payout(
                session,
                merchant_id=db["merchant"],
                amount_minor=1000,
                idempotency_key="hold-new-request",
                correlation_id="cor_hold_request_blocked",
                actor_id=requester,
                key_id=None,
            )
        with pytest.raises(DomainConflict, match="reconciliation_hold"):
            decide_payout(
                session,
                merchant_id=db["merchant"],
                payout_id=pending_at_hold,
                reviewer_id=reviewer,
                approve=True,
                reason=None,
                correlation_id="cor_hold_approval_blocked",
                idempotency_key="hold-approve-blocked",
            )
    with db["factory"]() as session:
        assert reconciliation_hold(session, db["merchant"])
    resolved = resolve_provider_operation(
        db["factory"],
        live_processor.provider,
        dispatch_operation_id,
        live_processor.settings,
        "cor_hold_dispatch_blocked",
    )
    assert resolved.outcome == "held"


def test_note_does_not_clear_exception(db):
    operation = _settle_capture(db, "M4-NOTE-HOLD")
    statement_id, _ = _import_statement(
        db, "willow-note-hold", 1, [_line(operation.provider_reference, "capture", 12600)]
    )
    run = _queue_and_run(db, statement_id, END + timedelta(minutes=10))
    exception = _latest_exception(db, run.id)
    actor = _user(db, "m4-note-operator")
    with db["factory"].begin() as session:
        row = session.get(ReconciliationException, exception.id)
        exception_note(
            session,
            row,
            actor_id=actor,
            text_value="Provider confirms the source amount.",
            correlation_id="cor_m4_note",
        )
    with db["factory"]() as session:
        saved = session.get(ReconciliationException, exception.id)
        assert saved.status == "investigating"
        assert reconciliation_hold(session, db["merchant"])


def test_resolve_needs_reviewer_and_later_proving_run(db):
    operation = _settle_capture(db, "M4-RESOLVE")
    first_statement, _ = _import_statement(
        db, "willow-resolution", 1, [_line(operation.provider_reference, "capture", 12600)]
    )
    first_run = _queue_and_run(db, first_statement, END + timedelta(minutes=10))
    exception = _latest_exception(db, first_run.id)
    reviewer_client, reviewer_headers, reviewer_id = _api_client(
        db, "m4-resolution-reviewer", "reviewer"
    )
    operator_client, operator_headers, _ = _api_client(db, "m4-resolution-operator", "operator")
    corrected_statement, _ = _import_statement(
        db, "willow-resolution", 2, [_line(operation.provider_reference, "capture", 12500)]
    )
    later_run = _queue_and_run(db, corrected_statement, END + timedelta(minutes=11))
    url = f"/v1/merchants/{db['merchant']}/exceptions/{exception.id}/resolve"
    denied = operator_client.post(
        url,
        headers=operator_headers,
        json={"reason": "Corrected source", "evidence_run_id": later_run.id},
    )
    assert denied.status_code == 403
    invalid_evidence = reviewer_client.post(
        url,
        headers=reviewer_headers,
        json={"reason": "Old statement", "evidence_run_id": first_run.id},
    )
    assert invalid_evidence.status_code == 409
    resolved = reviewer_client.post(
        url,
        headers=reviewer_headers,
        json={
            "reason": "Corrected revision proves the provider value.",
            "evidence_run_id": later_run.id,
        },
    )
    assert resolved.status_code == 200, resolved.text
    assert resolved.json()["status"] == "resolved"
    assert resolved.json()["resolved_by"]["id"] == reviewer_id
    reviewer_client.close()
    operator_client.close()


def test_exception_transitions_are_audited(db):
    operation = _settle_capture(db, "M4-AUDITED-EXCEPTION")
    statement_id, _ = _import_statement(
        db, "willow-audited", 1, [_line(operation.provider_reference, "capture", 12600)]
    )
    run = _queue_and_run(db, statement_id, END + timedelta(minutes=10))
    exception = _latest_exception(db, run.id)
    operator = _user(db, "m4-transition-operator")
    assignee = _user(db, "m4-transition-assignee")
    with db["factory"].begin() as session:
        row = session.get(ReconciliationException, exception.id)
        exception_assign(
            session, row, user_id=assignee, actor_id=operator, correlation_id="cor_m4_assign"
        )
        exception_note(
            session,
            row,
            actor_id=operator,
            text_value="Reviewed independent evidence.",
            correlation_id="cor_m4_note_audit",
        )
    reviewer = _user(db, "m4-transition-reviewer", "reviewer")
    corrected, _ = _import_statement(
        db,
        "willow-audited",
        2,
        [_line(operation.provider_reference, "capture", 12500)],
    )
    evidence = _queue_and_run(db, corrected, END + timedelta(minutes=11))
    with db["factory"].begin() as session:
        exception_resolve(
            session,
            session.get(ReconciliationException, exception.id),
            reviewer_id=reviewer,
            reason="The later revision matches the ledger.",
            evidence_run_id=evidence.id,
            correlation_id="cor_m4_resolve_audit",
        )
    with db["factory"]() as session:
        actions = session.scalars(
            select(AuditEvent.action).where(
                AuditEvent.object_type == "reconciliation_exception",
                AuditEvent.object_id == exception.id,
            )
        ).all()
        history = session.scalars(
            select(ReconciliationException).where(ReconciliationException.id == exception.id)
        ).one()
        assert set(actions) == {
            "reconciliation.exception.detected",
            "reconciliation.exception.assigned",
            "reconciliation.exception.note_added",
            "reconciliation.exception.resolved",
        }
        assert history.assigned_to_user_id == assignee
        assert history.status == "resolved"
        assert (
            session.scalar(
                select(func.count())
                .select_from(AuditEvent)
                .where(AuditEvent.object_id == exception.id)
            )
            == 4
        )


def test_simulator_import_by_period_and_revision(db, live_processor):
    now = datetime.now(UTC)
    start = now - timedelta(minutes=1)
    end = now + timedelta(minutes=20)
    provider_headers = {
        "Authorization": "Bearer " + live_processor.settings.processor_api_token.get_secret_value()
    }

    def fetch(merchant_id, period_start, period_end, requested_revision):
        issued = live_processor.provider.post(
            "/statements",
            headers=provider_headers,
            json={
                "merchant_id": merchant_id,
                "start": period_start.isoformat().replace("+00:00", "Z"),
                "end": period_end.isoformat().replace("+00:00", "Z"),
                "currency": "GBP",
            },
        )
        assert issued.status_code == 200, issued.text
        payload = issued.json()
        selected = requested_revision or payload["revision"]
        if selected != payload["revision"]:
            response = live_processor.provider.get(
                f"/statements/{payload['statement_id']}/revisions/{selected}",
                params={"format": "json"},
                headers=provider_headers,
            )
            assert response.status_code == 200, response.text
            payload = response.json()
        return payload

    def provider_capture(reference: str, amount: int):
        response = live_processor.provider.post(
            "/captures",
            headers=provider_headers,
            json={
                "reference": reference,
                "merchant_id": db["merchant"],
                "amount_minor": amount,
                "currency": "GBP",
                "payment_method": "sim_success",
                "original_reference": None,
                "correlation_id": "cor_m4_sim_import",
            },
        )
        assert response.status_code == 200, response.text

    provider_capture("cap_m4_revision_one", 1000)
    _user(db, "m4-simulator-importer")
    client = TestClient(create_app(live_processor.settings, db["factory"]))
    login = client.post(
        "/v1/auth/login",
        json={"username": "m4-simulator-importer", "password": "demo-password-123"},
    )
    assert login.status_code == 200, login.text
    headers = {"X-CSRF-Token": login.json()["csrf_token"]}
    base = f"/v1/merchants/{db['merchant']}/statements/import"
    first = client.post(
        base,
        headers=headers,
        json={
            "source": "simulator",
            "period_start": start.isoformat(),
            "period_end": end.isoformat(),
        },
    )
    assert first.status_code == 202, first.text
    first_import = first.json()["import_id"]
    assert first.json()["status"] == "queued"
    assert process_due_statement_imports(db["factory"], now=now, fetch_simulator=fetch) == 1
    with db["factory"]() as session:
        first_id = session.get(StatementImportJob, first_import).statement_id
    provider_capture("cap_m4_revision_two", 2000)
    selected_one = client.post(
        base,
        headers=headers,
        json={
            "source": "simulator",
            "period_start": start.isoformat(),
            "period_end": end.isoformat(),
            "revision": 1,
        },
    )
    assert selected_one.status_code == 202, selected_one.text
    assert process_due_statement_imports(db["factory"], now=now, fetch_simulator=fetch) == 1
    with db["factory"]() as session:
        selected_id = session.get(StatementImportJob, selected_one.json()["import_id"]).statement_id
    assert selected_id == first_id
    latest = client.post(
        base,
        headers=headers,
        json={
            "source": "simulator",
            "period_start": start.isoformat(),
            "period_end": end.isoformat(),
        },
    )
    assert latest.status_code == 202, latest.text
    assert process_due_statement_imports(db["factory"], now=now, fetch_simulator=fetch) == 1
    with db["factory"]() as session:
        latest_id = session.get(StatementImportJob, latest.json()["import_id"]).statement_id
    assert latest_id != first_id
    with db["factory"]() as session:
        versions = session.scalars(
            select(StatementVersion).order_by(StatementVersion.revision)
        ).all()
        assert [row.revision for row in versions] == [1, 2]
        assert versions[0].superseded_by == versions[1].id
    client.close()


def test_import_survives_worker_crash(db):
    statement_id, _ = _import_statement(
        db, "willow-crash-recovery", 1, [_line("cap_crash", "capture", 1000)]
    )
    with db["factory"].begin() as session:
        statement = session.get(StatementVersion, statement_id)
        run, _ = create_reconciliation_run(
            session,
            statement,
            actor_type="system",
            actor_id="worker-crash-test",
            now=END + timedelta(minutes=10),
            correlation_id="cor_m4_worker_crash",
        )
        run_id = run.id
    with db["factory"]() as session:
        assert session.get(ReconciliationRun, run_id).status == "queued"
    now = END + timedelta(minutes=10)
    with db["factory"].begin() as session:
        claimed = session.get(ReconciliationRun, run_id)
        claimed.status = "running"
        claimed.lease_until = now - timedelta(seconds=1)
    assert process_due_reconciliation_runs(db["factory"], now) == 1
    with db["factory"]() as session:
        assert session.get(ReconciliationRun, run_id).status == "exceptions"


def test_dry_run_stores_nothing(db):
    client, headers, _ = _api_client(db, "m4-dry-run-operator")
    before = 0
    with db["factory"]() as session:
        before = session.scalar(select(func.count()).select_from(StatementVersion))
    response = client.post(
        f"/v1/merchants/{db['merchant']}/statements/import?dry_run=true",
        headers=headers,
        json={
            "source": "csv",
            "statement_identifier": "willow-dry",
            "revision": 1,
            "currency": "GBP",
            "opening_balance_minor": 0,
            "closing_balance_minor": 1000,
            "period_start": START.isoformat(),
            "period_end": END.isoformat(),
            "csv": _csv_text([_line("cap_dry", "capture", 1000)]),
        },
    )
    assert response.status_code == 200, response.text
    assert response.json()["valid"] is True
    with db["factory"]() as session:
        after = session.scalar(select(func.count()).select_from(StatementVersion))
    assert before == after
    viewer, viewer_headers, _ = _api_client(db, "m4-dry-run-viewer", "viewer")
    denied = viewer.post(
        f"/v1/merchants/{db['merchant']}/statements/import?dry_run=true",
        headers=viewer_headers,
        json={
            "source": "csv",
            "statement_identifier": "willow-dry-viewer",
            "revision": 1,
            "currency": "GBP",
            "opening_balance_minor": 0,
            "closing_balance_minor": 1000,
            "period_start": START.isoformat(),
            "period_end": END.isoformat(),
            "csv": _csv_text([_line("cap_dry_viewer", "capture", 1000)]),
        },
    )
    assert denied.status_code == 403
    viewer.close()
    client.close()


def test_compare_revisions(db):
    first, _ = _import_statement(db, "willow-compare", 1, [_line("cap_compare_a", "capture", 1000)])
    second, _ = _import_statement(
        db,
        "willow-compare",
        2,
        [
            _line("cap_compare_a", "capture", 1100),
            _line("cap_compare_b", "capture", 100, line_id="L2"),
        ],
    )
    client = TestClient(create_app(db["settings"], db["factory"]))
    response = client.get(
        f"/v1/merchants/{db['merchant']}/statements/compare",
        params={"left": first, "right": second},
        headers={"Authorization": f"Bearer {db['key']}"},
    )
    assert response.status_code == 200, response.text
    changes = {row["operation_reference"]: row["change"] for row in response.json()["rows"]}
    assert changes == {"cap_compare_a": "changed", "cap_compare_b": "added"}
    client.close()


def test_export_escapes_formula_prefixes_and_keeps_numbers(db):
    statement_id, _ = _import_statement(db, "willow-export", 1, [])
    with db["factory"].begin() as session:
        run, _ = create_reconciliation_run(
            session,
            session.get(StatementVersion, statement_id),
            actor_type="system",
            actor_id="export-test",
            now=END + timedelta(minutes=10),
            correlation_id="cor_export_run",
        )
    dangerous = ["=SUM(A1:A2)", "+CMD", "-FORMULA", "@x", "\tTAB", "\rRETURN"]
    with db["factory"].begin() as session:
        for index, value in enumerate(dangerous):
            session.add(
                ReconciliationMatch(
                    id=new_id("mtc"),
                    run_id=run.id,
                    merchant_id=db["merchant"],
                    match_key=f"export:{index}",
                    operation_reference=value,
                    kind="capture",
                    currency="GBP",
                    provider_amount_minor=-12500,
                    application_amount_minor=-12500,
                    difference_minor=0,
                    reason="exact",
                    material=False,
                    exception_id=None,
                )
            )
    client = TestClient(create_app(db["settings"], db["factory"]))
    base = f"/v1/merchants/{db['merchant']}/reconciliation-runs/{run.id}/export"
    headers = {"Authorization": f"Bearer {db['key']}"}
    csv_response = client.get(base, params={"format": "csv"}, headers=headers)
    assert csv_response.status_code == 200
    assert "'=SUM(A1:A2)" in csv_response.text and "'+CMD" in csv_response.text
    json_response = client.get(base, params={"format": "json"}, headers=headers)
    payload = json_response.json()
    assert payload["run_id"] == run.id
    assert payload["statement_revision"] == 1
    assert payload["matches"][0]["operation_reference"].startswith("'")
    assert payload["matches"][0]["provider_amount_minor"] == -12500
    assert type(payload["matches"][0]["provider_amount_minor"]) is int
    client.close()


def test_reconciliation_routes_are_cross_tenant_404(db):
    statement_id, _ = _import_statement(db, "willow-cross-tenant", 1, [])
    run = _queue_and_run(db, statement_id, END + timedelta(minutes=10))
    client = TestClient(create_app(db["settings"], db["factory"]))
    other_merchant = new_id("mer")
    with db["factory"].begin() as session:
        from ledgerflow.persistence.models import Merchant

        session.add(Merchant(id=other_merchant, organisation_id=db["org"], name="Foreign merchant"))
    headers = {"Authorization": f"Bearer {db['key']}"}
    for path in (
        f"/v1/merchants/{other_merchant}/statements",
        f"/v1/merchants/{other_merchant}/statements/{statement_id}",
        f"/v1/merchants/{other_merchant}/reconciliation-runs/{run.id}",
        f"/v1/merchants/{other_merchant}/exceptions",
    ):
        assert client.get(path, headers=headers).status_code == 404
    client.close()


def test_demo_discrepancy_plus_100_then_corrected_and_resolved(db):
    fixtures = Path(__file__).parents[2] / "fixtures"
    capture = _settle_capture(db, "WB-1042-CAPTURE", 12500, at=START + timedelta(hours=9))
    # Replace fixture references with the references persisted by the payment commands.
    refund_id: str
    from ledgerflow.domain.financial import request_refund

    with db["factory"].begin() as session:
        result = request_refund(
            session,
            merchant_id=db["merchant"],
            payment_id=capture.payment_id,
            amount_minor=2500,
            idempotency_key="wb1042-refund-2500",
            correlation_id="cor_wb1042_refund",
            actor_id=None,
        )
        refund_id = result["refund_id"]
        refund_operation_id = result["operation_id"]
    with db["factory"].begin() as session:
        apply_provider_fact(
            session,
            operation_id=refund_operation_id,
            status="succeeded",
            correlation_id="cor_wb1042_refund_succeeded",
            effective_at=(START + timedelta(hours=9, minutes=5)).isoformat(),
        )
    with db["factory"]() as session:
        refund_operation = session.scalar(select(Operation).where(Operation.refund_id == refund_id))
        before_journals = session.scalar(select(func.count()).select_from(Journal))
    wrong_path = fixtures / "statement-wrong-refund-v1.csv"
    wrong_csv = (
        wrong_path.read_text(encoding="utf-8")
        .replace("cap_WB1042", capture.provider_reference)
        .replace("ref_WB1042", refund_operation.provider_reference)
    )
    wrong_lines = [
        _line(
            capture.provider_reference,
            "capture",
            12500,
            at=START + timedelta(hours=9),
            line_id="L1",
        ),
        _line(
            refund_operation.provider_reference,
            "refund",
            -2400,
            at=START + timedelta(hours=9, minutes=5),
            line_id="L2",
        ),
    ]
    first_statement, _ = _import_statement(
        db, "willow-wb1042", 1, wrong_lines, closing=10100, csv_text=wrong_csv
    )
    first_run = _queue_and_run(db, first_statement, END + timedelta(minutes=10))
    exception = _latest_exception(db, first_run.id)
    assert first_run.difference_minor == 100
    assert first_run.status == "exceptions"
    requester = _user(db, "wb1042-payout-requester")
    reviewer = _user(db, "wb1042-reviewer", "reviewer")
    with (
        db["factory"].begin() as session,
        pytest.raises(DomainConflict, match="reconciliation_hold"),
    ):
        request_payout(
            session,
            merchant_id=db["merchant"],
            amount_minor=9750,
            idempotency_key="wb1042-blocked",
            correlation_id="cor_wb1042_blocked",
            actor_id=requester,
            key_id=None,
        )

    corrected_csv = (
        (fixtures / "statement-corrected-v2.csv")
        .read_text(encoding="utf-8")
        .replace("cap_WB1042", capture.provider_reference)
        .replace("ref_WB1042", refund_operation.provider_reference)
    )
    corrected_lines = [
        _line(
            capture.provider_reference,
            "capture",
            12500,
            at=START + timedelta(hours=9),
            line_id="L1",
        ),
        _line(
            refund_operation.provider_reference,
            "refund",
            -2500,
            at=START + timedelta(hours=9, minutes=5),
            line_id="L2",
        ),
    ]
    corrected_statement, _ = _import_statement(
        db, "willow-wb1042", 2, corrected_lines, closing=10000, csv_text=corrected_csv
    )
    corrected_run = _queue_and_run(db, corrected_statement, END + timedelta(minutes=11))
    assert corrected_run.status == "clean" and corrected_run.difference_minor == 0
    with db["factory"].begin() as session:
        exception_resolve(
            session,
            session.get(ReconciliationException, exception.id),
            reviewer_id=reviewer,
            reason="Revision 2 matches the posted refund journal.",
            evidence_run_id=corrected_run.id,
            correlation_id="cor_wb1042_resolved",
        )
    with db["factory"].begin() as session:
        payout_id = request_payout(
            session,
            merchant_id=db["merchant"],
            amount_minor=9750,
            idempotency_key="wb1042-payout",
            correlation_id="cor_wb1042_payout",
            actor_id=requester,
            key_id=None,
        )["payout_id"]
        result = decide_payout(
            session,
            merchant_id=db["merchant"],
            payout_id=payout_id,
            reviewer_id=reviewer,
            approve=True,
            reason=None,
            correlation_id="cor_wb1042_approved",
            idempotency_key="wb1042-payout-approve",
        )
        payout_operation_id = result["operation_id"]
    with db["factory"].begin() as session:
        apply_provider_fact(
            session,
            operation_id=payout_operation_id,
            status="succeeded",
            correlation_id="cor_wb1042_payout_succeeded",
            effective_at=(START + timedelta(hours=9, minutes=30)).isoformat(),
        )
    with db["factory"]() as session:
        payout_operation = session.get(Operation, payout_operation_id)
        journals = session.scalar(select(func.count()).select_from(Journal))
        postings = session.scalar(select(func.count()).select_from(Posting))
    final_csv = (
        (fixtures / "statement-final-v3.csv")
        .read_text(encoding="utf-8")
        .replace("cap_WB1042", capture.provider_reference)
        .replace("ref_WB1042", refund_operation.provider_reference)
        .replace("pay_WB1042", payout_operation.provider_reference)
    )
    final_lines = [
        _line(
            capture.provider_reference,
            "capture",
            12500,
            at=START + timedelta(hours=9),
            line_id="L1",
        ),
        _line(
            refund_operation.provider_reference,
            "refund",
            -2500,
            at=START + timedelta(hours=9, minutes=5),
            line_id="L2",
        ),
        _line(
            payout_operation.provider_reference,
            "payout",
            -9750,
            at=START + timedelta(hours=9, minutes=30),
            line_id="L3",
        ),
    ]
    final_statement, _ = _import_statement(
        db, "willow-wb1042", 3, final_lines, closing=250, csv_text=final_csv
    )
    final_run = _queue_and_run(db, final_statement, END + timedelta(minutes=12))
    assert before_journals == 2
    assert journals == 3
    assert postings == 7
    assert final_run.status == "clean"
    assert final_run.provider_closing_minor == final_run.application_closing_minor == 250
    assert final_run.open_material_exceptions == 0


def test_final_statement_closes_at_250_with_no_open_exceptions(db):
    capture = _settle_capture(db, "M4-FINAL-CAPTURE", 12500, at=START + timedelta(hours=9))
    from ledgerflow.domain.financial import request_refund

    with db["factory"].begin() as session:
        refund = request_refund(
            session,
            merchant_id=db["merchant"],
            payment_id=capture.payment_id,
            amount_minor=2500,
            idempotency_key="m4-final-refund",
            correlation_id="cor_m4_final_refund",
            actor_id=None,
        )
    with db["factory"].begin() as session:
        apply_provider_fact(
            session,
            operation_id=refund["operation_id"],
            status="succeeded",
            correlation_id="cor_m4_final_refund_succeeded",
            effective_at=(START + timedelta(hours=9, minutes=5)).isoformat(),
        )
    requester = _user(db, "m4-final-requester")
    reviewer = _user(db, "m4-final-reviewer", "reviewer")
    with db["factory"].begin() as session:
        payout = request_payout(
            session,
            merchant_id=db["merchant"],
            amount_minor=9750,
            idempotency_key="m4-final-payout",
            correlation_id="cor_m4_final_payout",
            actor_id=requester,
            key_id=None,
        )
        approval = decide_payout(
            session,
            merchant_id=db["merchant"],
            payout_id=payout["payout_id"],
            reviewer_id=reviewer,
            approve=True,
            reason=None,
            correlation_id="cor_m4_final_approval",
            idempotency_key="m4-final-approval",
        )
    with db["factory"].begin() as session:
        apply_provider_fact(
            session,
            operation_id=approval["operation_id"],
            status="succeeded",
            correlation_id="cor_m4_final_payout_succeeded",
            effective_at=(START + timedelta(hours=9, minutes=30)).isoformat(),
        )
    with db["factory"]() as session:
        refund_operation = session.scalar(
            select(Operation).where(Operation.refund_id == refund["refund_id"])
        )
        payout_operation = session.get(Operation, approval["operation_id"])
    lines = [
        _line(
            capture.provider_reference,
            "capture",
            12500,
            at=START + timedelta(hours=9),
            line_id="L1",
        ),
        _line(
            refund_operation.provider_reference,
            "refund",
            -2500,
            at=START + timedelta(hours=9, minutes=5),
            line_id="L2",
        ),
        _line(
            payout_operation.provider_reference,
            "payout",
            -9750,
            at=START + timedelta(hours=9, minutes=30),
            line_id="L3",
        ),
    ]
    statement_id, _ = _import_statement(db, "willow-final-proof", 1, lines, closing=250)
    run = _queue_and_run(db, statement_id, END + timedelta(minutes=10))
    with db["factory"]() as session:
        journals = session.scalar(
            select(func.count()).select_from(Journal).where(Journal.merchant_id == db["merchant"])
        )
        postings = session.scalar(
            select(func.count())
            .select_from(Posting)
            .join(Journal)
            .where(Journal.merchant_id == db["merchant"])
        )
        clearing = session.scalar(
            text(
                """SELECT coalesce(sum(CASE WHEN p.side='debit' THEN p.amount_minor
                ELSE -p.amount_minor END), 0) FROM postings p
                JOIN accounts a ON a.id=p.account_id
                WHERE a.merchant_id=:merchant AND a.code='provider_clearing'"""
            ),
            {"merchant": db["merchant"]},
        )
    assert run.status == "clean"
    assert run.provider_closing_minor == run.application_closing_minor == 250
    assert run.open_material_exceptions == 0
    assert run.counts["exact"] == 3
    assert journals == 3 and postings == 7 and clearing == 250


def test_ledger_catching_up_clears_missing_locally_on_same_statement(db):
    operation = _payment_command(db, "M4-SAME-STATEMENT-CATCHUP")
    statement_id, _ = _import_statement(
        db,
        "willow-same-statement-catchup",
        1,
        [_line(operation.provider_reference, "capture", 12500)],
    )
    first = _queue_and_run(db, statement_id, END + timedelta(minutes=10))
    assert first.counts["missing_locally"] == 1
    with db["factory"].begin() as session:
        apply_provider_fact(
            session,
            operation_id=operation.id,
            status="succeeded",
            correlation_id="cor_m4_catchup",
            effective_at=(START + timedelta(hours=9)).isoformat(),
        )
    second = _queue_and_run(db, statement_id, END + timedelta(minutes=11))
    assert second.id != first.id and second.counts["exact"] == 1
    exception = _latest_exception(db, first.id)
    reviewer = _user(db, "m4-same-statement-reviewer", "reviewer")
    with db["factory"].begin() as session:
        exception_resolve(
            session,
            session.get(ReconciliationException, exception.id),
            reviewer_id=reviewer,
            reason="The ledger caught up and this later run matches the statement.",
            evidence_run_id=second.id,
            correlation_id="cor_m4_same_statement_resolution",
        )
    with db["factory"]() as session:
        match = session.scalar(
            select(ReconciliationMatch).where(ReconciliationMatch.run_id == second.id)
        )
        assert match.reason == "exact"
        assert session.get(ReconciliationException, exception.id).status == "resolved"


def test_rerun_without_changes_returns_existing_run(db):
    statement_id, _ = _import_statement(
        db, "willow-rerun-idempotent", 1, [_line("cap_rerun", "capture", 500)]
    )
    first = _queue_and_run(db, statement_id, END + timedelta(minutes=10))
    with db["factory"].begin() as session:
        latest, existing = create_reconciliation_run(
            session,
            session.get(StatementVersion, statement_id),
            actor_type="system",
            actor_id="repeat",
            now=END + timedelta(minutes=11),
            correlation_id="cor_m4_rerun",
        )
        assert existing and latest.id == first.id


def test_finished_run_is_immutable_in_database(db):
    statement_id, _ = _import_statement(
        db, "willow-finished-immutable", 1, [_line("cap_finished_immutable", "capture", 1000)]
    )
    run = _queue_and_run(db, statement_id, END + timedelta(minutes=10))
    with db["factory"]() as session:
        match_id = session.scalar(
            select(ReconciliationMatch.id).where(ReconciliationMatch.run_id == run.id)
        )
    owner_engine = create_engine(
        db["settings"].database_url("owner", db["database"]), pool_pre_ping=True
    )
    try:
        with pytest.raises(DBAPIError), owner_engine.begin() as connection:
            connection.execute(
                text("UPDATE reconciliation_runs SET difference_minor=1 WHERE id=:id"),
                {"id": run.id},
            )
        with pytest.raises(DBAPIError), owner_engine.begin() as connection:
            connection.execute(
                text("UPDATE reconciliation_matches SET difference_minor=1 WHERE id=:id"),
                {"id": match_id},
            )
        with owner_engine.begin() as connection:
            connection.execute(
                text("UPDATE reconciliation_runs SET open_material_exceptions=7 WHERE id=:id"),
                {"id": run.id},
            )
    finally:
        owner_engine.dispose()


def test_recheck_creates_new_run_and_keeps_old_one(db):
    operation = _payment_command(db, "M4-RECHECK-NEW-RUN")
    statement_id, _ = _import_statement(
        db,
        "willow-recheck-new-run",
        1,
        [_line(operation.provider_reference, "capture", 12500, at=END - timedelta(seconds=5))],
    )
    first = _queue_and_run(db, statement_id, END + timedelta(seconds=20))
    assert first.status == "pending"
    old_match_id = None
    with db["factory"]() as session:
        old_match_id = session.scalar(
            select(ReconciliationMatch.id).where(ReconciliationMatch.run_id == first.id)
        )
    with db["factory"].begin() as session:
        apply_provider_fact(
            session,
            operation_id=operation.id,
            status="succeeded",
            correlation_id="cor_m4_recheck_new_run",
            effective_at=(END - timedelta(seconds=5)).isoformat(),
        )
    assert process_due_reconciliation_runs(db["factory"], DEADLINE) == 1
    with db["factory"]() as session:
        later = session.scalar(
            select(ReconciliationRun)
            .where(
                ReconciliationRun.statement_version_id == statement_id,
                ReconciliationRun.id != first.id,
            )
            .order_by(ReconciliationRun.created_at.desc(), ReconciliationRun.id.desc())
        )
        assert later.status == "clean"
        assert session.get(ReconciliationRun, first.id).status == "pending"
        assert (
            session.scalar(
                select(ReconciliationMatch.reason).where(ReconciliationMatch.id == old_match_id)
            )
            == "timing_pending"
        )


def test_same_problem_in_two_runs_is_one_exception(db):
    operation = _settle_capture(db, "M4-SAME-PROBLEM-TWICE")
    first_statement, _ = _import_statement(
        db,
        "willow-same-problem",
        1,
        [_line(operation.provider_reference, "capture", 12600)],
    )
    first = _queue_and_run(db, first_statement, END + timedelta(minutes=10))
    second_statement, _ = _import_statement(
        db,
        "willow-same-problem",
        2,
        [_line(operation.provider_reference, "capture", 12600, line_id="L2")],
    )
    second = _queue_and_run(db, second_statement, END + timedelta(minutes=11))
    with db["factory"]() as session:
        exceptions = session.scalars(
            select(ReconciliationException).where(
                ReconciliationException.merchant_id == db["merchant"],
                ReconciliationException.operation_reference == operation.provider_reference,
                ReconciliationException.kind == "capture",
                ReconciliationException.status.in_(("open", "investigating")),
            )
        ).all()
        matches = session.scalars(
            select(ReconciliationMatch).where(ReconciliationMatch.run_id.in_((first.id, second.id)))
        ).all()
        assert len(exceptions) == 1
        assert {match.exception_id for match in matches} == {exceptions[0].id}
        assert exceptions[0].last_seen_run_id == second.id
        assert (
            session.scalar(
                select(func.count())
                .select_from(ReconciliationExceptionHistory)
                .where(
                    ReconciliationExceptionHistory.exception_id == exceptions[0].id,
                    ReconciliationExceptionHistory.action == "reobserved",
                )
            )
            == 1
        )


def test_resolving_does_not_rewrite_original_run_result(db):
    operation = _settle_capture(db, "M4-RESOLVE-RUN-IMMUTABLE")
    first_statement, _ = _import_statement(
        db,
        "willow-resolve-run-immutable",
        1,
        [_line(operation.provider_reference, "capture", 12600)],
    )
    first = _queue_and_run(db, first_statement, END + timedelta(minutes=10))
    exception = _latest_exception(db, first.id)
    corrected, _ = _import_statement(
        db,
        "willow-resolve-run-immutable",
        2,
        [_line(operation.provider_reference, "capture", 12500)],
    )
    evidence = _queue_and_run(db, corrected, END + timedelta(minutes=11))
    reviewer = _user(db, "m4-resolve-run-reviewer", "reviewer")
    with db["factory"].begin() as session:
        exception_resolve(
            session,
            session.get(ReconciliationException, exception.id),
            reviewer_id=reviewer,
            reason="Corrected statement now agrees.",
            evidence_run_id=evidence.id,
            correlation_id="cor_m4_resolve_run_immutable",
        )
    with db["factory"]() as session:
        original = session.get(ReconciliationRun, first.id)
        assert original.status == "exceptions"
        assert original.difference_minor == 100
        assert original.open_material_exceptions == 0


def test_run_with_only_timing_differences_is_pending_not_clean(db):
    operation = _payment_command(db, "M4-PENDING-STATUS")
    statement_id, _ = _import_statement(
        db,
        "willow-pending-status",
        1,
        [_line(operation.provider_reference, "capture", 12500, at=END - timedelta(seconds=1))],
    )
    run = _queue_and_run(db, statement_id, END + timedelta(seconds=30))
    assert run.status == "pending"
    assert run.counts["timing_pending"] == 1
    assert run.open_material_exceptions == 0


def test_opening_balance_difference_is_not_clean(db):
    statement_id, _ = _import_statement(
        db, "willow-opening-difference", 1, [], opening=100, closing=100
    )
    run = _queue_and_run(db, statement_id, END + timedelta(minutes=10))
    assert run.difference_minor == 100
    assert run.status == "exceptions"
    assert run.open_material_exceptions == 1
    assert _latest_exception(db, run.id).kind == "balance"


def test_grace_seconds_of_the_run_is_used(db):
    statement_id, _ = _import_statement(
        db, "willow-custom-grace", 1, [_line("cap_grace", "capture", 1000)]
    )
    with db["factory"].begin() as session:
        run, existing = create_reconciliation_run(
            session,
            session.get(StatementVersion, statement_id),
            actor_type="system",
            actor_id="grace-test",
            now=END + timedelta(seconds=30),
            grace_seconds=60,
            correlation_id="cor_m4_custom_grace",
        )
        assert not existing
        run_id = run.id
    assert process_reconciliation_run(db["factory"], run_id, now=END + timedelta(seconds=30))
    with db["factory"]() as session:
        run = session.get(ReconciliationRun, run_id)
        assert run.status == "pending"
        assert run.grace_seconds == 60
        assert run.next_recheck_at == END + timedelta(seconds=60)


def test_duplicate_lines_keep_difference_identity(db):
    operation = _settle_capture(db, "M4-DUPLICATE-IDENTITY")
    lines = [
        _line(operation.provider_reference, "capture", 12500, line_id="L1"),
        _line(operation.provider_reference, "capture", 12500, line_id="L2"),
    ]
    statement_id, _ = _import_statement(db, "willow-duplicate-identity", 1, lines)
    run = _queue_and_run(db, statement_id, END + timedelta(minutes=10))
    with db["factory"]() as session:
        matches = session.scalars(
            select(ReconciliationMatch).where(ReconciliationMatch.run_id == run.id)
        ).all()
        assert all(match.reason == "duplicate" for match in matches)
        assert sum(match.difference_minor for match in matches) == 12500
        assert any(
            match.provider_amount_minor == 12500 and match.application_amount_minor is None
            for match in matches
        )
        assert any(
            match.provider_amount_minor == 12500 and match.application_amount_minor == 12500
            for match in matches
        )


def test_unmatched_totals_per_side(db):
    wrong = _settle_capture(db, "M4-UNMATCHED-WRONG", 12500)
    missing_provider = _settle_capture(db, "M4-UNMATCHED-APP", 3000)
    lines = [_line(wrong.provider_reference, "capture", 12600, line_id="L1")]
    missing_local = _payment_command(db, "M4-UNMATCHED-LOCAL", 2000)
    lines.append(_line(missing_local.provider_reference, "capture", 2000, line_id="L2"))
    statement_id, _ = _import_statement(db, "willow-unmatched-sides", 1, lines, closing=14600)
    run = _queue_and_run(db, statement_id, END + timedelta(minutes=10))
    assert missing_provider.provider_reference not in {
        line["operation_reference"] for line in lines
    }
    assert run.unmatched_provider_minor == 14600
    assert run.unmatched_application_minor == 15500


def test_import_runs_as_background_job_with_status(db):
    client, headers, _ = _api_client(db, "m4-import-job-operator")
    response = client.post(
        f"/v1/merchants/{db['merchant']}/statements/import",
        headers=headers,
        json={
            "source": "csv",
            "statement_identifier": "willow-import-job",
            "revision": 1,
            "currency": "GBP",
            "opening_balance_minor": 0,
            "closing_balance_minor": 1000,
            "period_start": START.isoformat(),
            "period_end": END.isoformat(),
            "csv": _csv_text([_line("cap_import_job", "capture", 1000)]),
        },
    )
    assert response.status_code == 202, response.text
    import_id = response.json()["import_id"]
    assert response.json()["status"] == "queued"
    with db["factory"]() as session:
        assert session.scalar(select(func.count()).select_from(StatementVersion)) == 0
        assert session.get(StatementImportJob, import_id).csv_text is not None
    assert process_due_statement_imports(db["factory"], now=END) == 1
    status = client.get(
        f"/v1/merchants/{db['merchant']}/statement-imports/{import_id}", headers=headers
    )
    assert status.status_code == 200
    assert status.json()["status"] == "imported"
    assert status.json()["statement_id"]
    with db["factory"]() as session:
        assert session.get(StatementImportJob, import_id).csv_text is None
    client.close()


def test_import_job_survives_crash_and_is_applied_once(db):
    source = _csv_text([_line("cap_job_recovery", "capture", 1000)])
    with db["factory"].begin() as session:
        job = StatementImportJob(
            id=new_id("imp"),
            organisation_id=db["org"],
            merchant_id=db["merchant"],
            source="csv",
            period_start=START,
            period_end=END,
            requested_revision=1,
            statement_identifier="willow-job-recovery",
            currency="GBP",
            opening_balance_minor=0,
            closing_balance_minor=1000,
            csv_text=source,
            actor_type="system",
            actor_id="crashed-worker",
            imported_by_user_id=None,
            correlation_id="cor_m4_import_crash",
            status="running",
            lease_until=END - timedelta(seconds=1),
            created_at=END - timedelta(minutes=1),
        )
        session.add(job)
        import_id = job.id
    assert process_due_statement_imports(db["factory"], now=END) == 1
    assert process_due_statement_imports(db["factory"], now=END + timedelta(seconds=1)) == 0
    with db["factory"]() as session:
        saved = session.get(StatementImportJob, import_id)
        assert saved.status == "imported" and saved.csv_text is None
        assert session.scalar(select(func.count()).select_from(StatementVersion)) == 1
        assert session.scalar(select(func.count()).select_from(StatementLine)) == 1


def test_import_job_rejects_with_row_errors(db):
    invalid = (
        "line_id,operation_reference,kind,amount_minor,currency,effective_at\n"
        "L1,cap_bad,capture,1000,GBP,not-a-time\n"
    )
    with db["factory"].begin() as session:
        job = StatementImportJob(
            id=new_id("imp"),
            organisation_id=db["org"],
            merchant_id=db["merchant"],
            source="csv",
            period_start=START,
            period_end=END,
            requested_revision=1,
            statement_identifier="willow-job-invalid",
            currency="GBP",
            opening_balance_minor=0,
            closing_balance_minor=1000,
            csv_text=invalid,
            actor_type="system",
            actor_id="invalid-worker-test",
            imported_by_user_id=None,
            correlation_id="cor_m4_invalid_job",
            status="queued",
            created_at=START,
        )
        session.add(job)
        import_id = job.id
    assert process_due_statement_imports(db["factory"], now=END) == 1
    with db["factory"]() as session:
        job = session.get(StatementImportJob, import_id)
        assert job.status == "rejected"
        assert job.errors[0]["row"] == 2
        assert "not-a-time" not in str(job.errors)
        assert job.csv_text is None
        assert session.scalar(select(func.count()).select_from(StatementVersion)) == 0


def test_ten_thousand_lines_import_and_match_within_limits(db):
    operation = _settle_capture(db, "M4-10K-REFERENCE", 10000)
    lines = [
        _line(operation.provider_reference, "capture", 1, line_id=f"L{index}")
        for index in range(10_000)
    ]
    started = datetime.now(UTC)
    statement_id, _ = _import_statement(db, "willow-10k-lines", 1, lines, closing=10000)
    run = _queue_and_run(db, statement_id, END + timedelta(minutes=10))
    elapsed = (datetime.now(UTC) - started).total_seconds()
    assert elapsed < 30, f"10,000 line import and match took {elapsed:.2f}s"
    assert run.counts["duplicate"] == 10_000
    with db["factory"]() as session:
        assert (
            session.scalar(
                select(func.count())
                .select_from(ReconciliationMatch)
                .where(ReconciliationMatch.run_id == run.id)
            )
            == 10_000
        )


def test_resolution_race_resolves_once(db):
    operation = _settle_capture(db, "M4-RESOLUTION-RACE")
    first_statement, _ = _import_statement(
        db,
        "willow-resolution-race",
        1,
        [_line(operation.provider_reference, "capture", 12600)],
    )
    first = _queue_and_run(db, first_statement, END + timedelta(minutes=10))
    exception = _latest_exception(db, first.id)
    corrected, _ = _import_statement(
        db,
        "willow-resolution-race",
        2,
        [_line(operation.provider_reference, "capture", 12500)],
    )
    evidence = _queue_and_run(db, corrected, END + timedelta(minutes=11))
    reviewers = [
        _user(db, "m4-race-reviewer-one", "reviewer"),
        _user(db, "m4-race-reviewer-two", "reviewer"),
    ]

    def resolve(reviewer_id):
        try:
            with db["factory"].begin() as session:
                exception_resolve(
                    session,
                    session.get(ReconciliationException, exception.id),
                    reviewer_id=reviewer_id,
                    reason="Independent reviewer verified the corrected run.",
                    evidence_run_id=evidence.id,
                    correlation_id=new_id("cor"),
                )
            return "resolved"
        except ValueError as exc:
            return str(exc)

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(resolve, reviewers))
    assert results.count("resolved") == 1
    assert results.count("exception_already_resolved") == 1
    with db["factory"]() as session:
        assert session.get(ReconciliationException, exception.id).status == "resolved"


def test_reconciliation_rows_cannot_cross_merchants_in_database(db):
    statement_id, _ = _import_statement(db, "willow-merchant-fk", 1, [])
    run = _queue_and_run(db, statement_id, END + timedelta(minutes=10))
    other_merchant = new_id("mer")
    with db["factory"].begin() as session:
        from ledgerflow.persistence.models import Merchant

        session.add(Merchant(id=other_merchant, organisation_id=db["org"], name="Other merchant"))
    with pytest.raises(DBAPIError), db["factory"].begin() as session:
        session.add(
            ReconciliationMatch(
                id=new_id("mtc"),
                run_id=run.id,
                merchant_id=other_merchant,
                match_key="cross-merchant",
                operation_reference="cap_cross",
                kind="capture",
                currency="GBP",
                provider_amount_minor=100,
                application_amount_minor=None,
                difference_minor=100,
                reason="missing_locally",
                statement_line_id=None,
                line_id=None,
                journal_id=None,
                material=True,
                exception_id=None,
            )
        )
        session.flush()


def test_app_role_cannot_change_matches_or_exception_amounts(db):
    operation = _settle_capture(db, "M4-ROLE-COLUMN-GRANTS")
    statement_id, _ = _import_statement(
        db,
        "willow-role-column-grants",
        1,
        [_line(operation.provider_reference, "capture", 12600)],
    )
    run = _queue_and_run(db, statement_id, END + timedelta(minutes=10))
    with db["factory"]() as session:
        match_id = session.scalar(
            select(ReconciliationMatch.id).where(ReconciliationMatch.run_id == run.id)
        )
        exception_id = session.scalar(
            select(ReconciliationException.id).where(ReconciliationException.run_id == run.id)
        )
    with pytest.raises(DBAPIError), db["factory"].begin() as session:
        session.execute(
            text("UPDATE reconciliation_matches SET difference_minor=0 WHERE id=:id"),
            {"id": match_id},
        )
    with pytest.raises(DBAPIError), db["factory"].begin() as session:
        session.execute(
            text("UPDATE reconciliation_exceptions SET difference_minor=0 WHERE id=:id"),
            {"id": exception_id},
        )
