import json
import os
import subprocess
import sys
from datetime import UTC, datetime

import psycopg
import pytest
from sqlalchemy import MetaData, select, text

from ledgerflow.domain.financial import decide_payout, request_payout, request_refund
from ledgerflow.domain.payments import submit_payment
from ledgerflow.domain.transitions import apply_provider_fact
from ledgerflow.ids import new_id
from ledgerflow.persistence.models import (
    Operation,
    Payment,
    Payout,
    ReconciliationRun,
    Reservation,
    StatementVersion,
    User,
)
from ledgerflow.verification import CHECKS, check_invariants

pytestmark = pytest.mark.integration


def _capture(db, amount=12500, order="WB-1042", status="succeeded"):
    with db["factory"].begin() as session:
        _, result = submit_payment(
            session,
            merchant_id=db["merchant"],
            idempotency_key="verify-" + order,
            order_reference=order,
            amount_minor=amount,
            currency="GBP",
            payment_method="sim_success",
            correlation_id="verify-correlation",
        )
    with db["factory"].begin() as session:
        apply_provider_fact(
            session,
            operation_id=result["operation_id"],
            status=status,
            correlation_id="verify-correlation",
        )
    return result["operation_id"]


def _command(db, order="WB-1042"):
    with db["factory"].begin() as session:
        _, result = submit_payment(
            session,
            merchant_id=db["merchant"],
            idempotency_key="verify-command-" + order,
            order_reference=order,
            amount_minor=12500,
            currency="GBP",
            payment_method="sim_success",
            correlation_id="verify-correlation",
        )
    return result["operation_id"]


def _owner(db):
    return psycopg.connect(
        host=db["settings"].db_host,
        port=db["settings"].db_port,
        user="ledgerflow_owner",
        password=db["settings"].ledgerflow_db_owner_password.get_secret_value(),
        dbname=db["database"],
        autocommit=True,
    )


def _verify_cli(db, *args):
    env = dict(os.environ)
    env.update(
        {
            "PYTHONPATH": str(__import__("pathlib").Path(__file__).parents[2] / "src"),
            "LEDGERFLOW_DB_NAME": db["database"],
            "LEDGERFLOW_DB_APP_PASSWORD": db[
                "settings"
            ].ledgerflow_db_app_password.get_secret_value(),
            "PGOPTIONS": "-c default_transaction_read_only=on",
        }
    )
    return subprocess.run(
        [sys.executable, "-m", "ledgerflow.cli.main", "verify", *args],
        env=env,
        capture_output=True,
        text=True,
        timeout=30,
    )


def test_canonical_history_verifies_and_json_shape_is_stable(db):
    capture_id = _capture(db)
    with db["factory"]() as session:
        payment_id = session.scalar(select(Operation.payment_id).where(Operation.id == capture_id))
    with db["factory"].begin() as session:
        refund = request_refund(
            session,
            merchant_id=db["merchant"],
            payment_id=payment_id,
            amount_minor=2500,
            idempotency_key="verify-refund",
            correlation_id="verify-correlation",
            actor_id=None,
        )
    with db["factory"].begin() as session:
        op_id = session.scalar(
            select(Operation.id).where(Operation.refund_id == refund["refund_id"])
        )
        apply_provider_fact(
            session, operation_id=op_id, status="succeeded", correlation_id="verify-correlation"
        )
    with db["factory"].begin() as session:
        session.add_all(
            [
                User(id="usr_vreq", username="vreq", password_hash="x"),
                User(id="usr_vrev", username="vrev", password_hash="x"),
            ]
        )
    with db["factory"].begin() as session:
        payout = request_payout(
            session,
            merchant_id=db["merchant"],
            amount_minor=9750,
            idempotency_key="verify-payout",
            correlation_id="verify-correlation",
            actor_id="usr_vreq",
            key_id=None,
        )
    with db["factory"].begin() as session:
        decide_payout(
            session,
            merchant_id=db["merchant"],
            payout_id=payout["payout_id"],
            reviewer_id="usr_vrev",
            approve=True,
            reason=None,
            correlation_id="verify-correlation",
            idempotency_key="verify-approve",
        )
        op_id = session.scalar(
            select(Operation.id).where(Operation.payout_id == payout["payout_id"])
        )
        apply_provider_fact(
            session, operation_id=op_id, status="succeeded", correlation_id="verify-correlation"
        )
    with db["factory"]() as session:
        violations = check_invariants(session)
        assert violations == [], [(item.code, item.detail) for item in violations]
    result = _verify_cli(db, "--json")
    assert result.returncode == 0, result.stderr + result.stdout
    report = json.loads(result.stdout)
    assert set(report) == {"ok", "checked_at", "scope", "checks", "totals"}
    assert [c["name"] for c in report["checks"]] == list(CHECKS)
    assert all(c["ok"] and c["violations"] == 0 and c["examples"] == [] for c in report["checks"])
    assert report["totals"] == {
        "payments": 1,
        "operations": 3,
        "journals": 3,
        "postings": 7,
        "debit_minor": 24750,
        "credit_minor": 24750,
    }


def test_decline_pending_refund_rejected_payout_and_unknown_pass(db):
    capture_id = _capture(db, order="declined", status="failed")
    unknown_id = _capture(db, order="unknown", status="unknown")
    assert capture_id and unknown_id
    # These unresolved operations have matching active reservations by design.
    _capture(db, order="funding")
    with db["factory"]() as session:
        payment_id = session.scalar(select(Payment.id).where(Payment.order_reference == "funding"))
    with db["factory"].begin() as session:
        request_refund(
            session,
            merchant_id=db["merchant"],
            payment_id=payment_id,
            amount_minor=100,
            idempotency_key="pending-refund",
            correlation_id="verify-correlation",
            actor_id=None,
        )
        payout = request_payout(
            session,
            merchant_id=db["merchant"],
            amount_minor=100,
            idempotency_key="rejected-payout",
            correlation_id="verify-correlation",
            actor_id=None,
            key_id=None,
        )
        session.scalar(
            select(Reservation).where(Reservation.payout_id == payout["payout_id"])
        ).status = "released"
        session.get(Payout, payout["payout_id"]).status = "rejected"
    with db["factory"]() as session:
        violations = check_invariants(session)
        assert violations == [], [(item.code, item.detail) for item in violations]
    assert _verify_cli(db).returncode == 0


def test_read_only_snapshot_does_not_change_rows(db):
    _capture(db)
    metadata = MetaData()
    metadata.reflect(bind=db["engine"])

    def snapshot():
        with db["engine"].connect() as connection:
            result = {}
            for table in sorted(metadata.tables.values(), key=lambda item: item.name):
                keys = [column.name for column in table.primary_key.columns]
                order = ",".join(f'"{key}"' for key in keys) or "1"
                rows = connection.exec_driver_sql(
                    f'SELECT * FROM "{table.name}" ORDER BY {order}'
                ).all()
                result[table.name] = tuple(tuple(row) for row in rows)
            return result

    before = snapshot()
    with db["factory"]() as session:
        assert session.execute(text("SHOW default_transaction_read_only")).scalar_one() == "off"
    result = _verify_cli(db, "--json")
    assert result.returncode == 0, result.stderr + result.stdout
    assert snapshot() == before


def test_unknown_merchant_returns_two_without_json_stdout(db):
    result = _verify_cli(db, "--merchant", "mer_missing", "--json")
    assert result.returncode == 2
    assert result.stdout == ""
    assert "Unknown merchant" in result.stderr


def test_unreachable_database_returns_two_and_no_json_stdout(db):
    env = dict(os.environ)
    env.update(
        {
            "PYTHONPATH": str(__import__("pathlib").Path(__file__).parents[2] / "src"),
            "LEDGERFLOW_DB_NAME": db["database"],
            "LEDGERFLOW_DB_HOST": "127.0.0.1",
            "DB_PORT": "1",
            "LEDGERFLOW_DB_APP_PASSWORD": db[
                "settings"
            ].ledgerflow_db_app_password.get_secret_value(),
        }
    )
    result = subprocess.run(
        [sys.executable, "-m", "ledgerflow.cli.main", "verify", "--json"],
        env=env,
        capture_output=True,
        text=True,
        timeout=10,
    )
    assert result.returncode == 2
    assert result.stdout == ""
    assert "Database unavailable" in result.stderr


def test_each_detected_corruption_fails_cli_with_exit_one(db):
    capture_id = _capture(db)
    with db["factory"]() as session:
        payment_id = session.scalar(select(Operation.payment_id).where(Operation.id == capture_id))
    with db["factory"].begin() as session:
        refund = request_refund(
            session,
            merchant_id=db["merchant"],
            payment_id=payment_id,
            amount_minor=100,
            idempotency_key="corrupt-reservation",
            correlation_id="verify-correlation",
            actor_id=None,
        )
        refund_id = refund["refund_id"]
    with db["factory"].begin() as session:
        session.scalar(
            select(Reservation).where(Reservation.refund_id == refund_id)
        ).status = "released"
    result = _verify_cli(db, "--json")
    assert result.returncode == 1
    report = json.loads(result.stdout)
    assert report["ok"] is False
    assert report["checks"][7]["name"] == "reservation_state"
    assert report["checks"][7]["violations"] == 1


def test_negative_availability_is_derived_from_active_holds(db):
    _capture(db)
    with db["factory"].begin() as session:
        payout = request_payout(
            session,
            merchant_id=db["merchant"],
            amount_minor=100,
            idempotency_key="oversized-hold",
            correlation_id="verify-correlation",
            actor_id=None,
            key_id=None,
        )
        hold_id = session.scalar(
            select(Reservation).where(Reservation.payout_id == payout["payout_id"])
        ).id
    connection = psycopg.connect(
        host=db["settings"].db_host,
        port=db["settings"].db_port,
        user="ledgerflow_owner",
        password=db["settings"].ledgerflow_db_owner_password.get_secret_value(),
        dbname=db["database"],
        autocommit=True,
    )
    connection.execute("ALTER TABLE reservations DISABLE TRIGGER trg_reservation_transition_guard")
    connection.execute("UPDATE reservations SET amount_minor=13000 WHERE id=%s", (hold_id,))
    connection.execute("UPDATE payouts SET amount_minor=13000 WHERE id=%s", (payout["payout_id"],))
    connection.close()
    with db["factory"]() as session:
        codes = {item.code for item in check_invariants(session)}
    assert codes == {"negative_availability"}


def test_duplicate_provider_reference_is_reported_after_constraint_removal(db):
    first = _capture(db, order="duplicate-a", status="unknown")
    second = _capture(db, order="duplicate-b", status="unknown")
    connection = psycopg.connect(
        host=db["settings"].db_host,
        port=db["settings"].db_port,
        user="ledgerflow_owner",
        password=db["settings"].ledgerflow_db_owner_password.get_secret_value(),
        dbname=db["database"],
        autocommit=True,
    )
    with connection:
        connection.execute(
            "ALTER TABLE operations DROP CONSTRAINT uq_operations_provider_reference"
        )
        connection.execute(
            "UPDATE operations SET provider_reference=(SELECT provider_reference "
            "FROM operations WHERE id=%s) WHERE id=%s",
            (first, second),
        )
    connection.close()
    with db["factory"]() as session:
        violations = check_invariants(session)
    assert {item.code for item in violations} == {"duplicate_reference"}


def test_status_projection_corruption_is_detected(db):
    capture_id = _capture(db)
    with db["factory"]() as session:
        payment_id = session.scalar(select(Operation.payment_id).where(Operation.id == capture_id))
    with db["factory"].begin() as session:
        session.get(Payment, payment_id).status = "failed"
    with db["factory"]() as session:
        violations = check_invariants(session)
    assert {item.code for item in violations} == {"status_projection"}


def test_journal_unbalanced_corruption_is_reported(db):
    operation_id = _capture(db)
    connection = _owner(db)
    connection.execute("ALTER TABLE postings DISABLE TRIGGER posting_final_guard")
    connection.execute(
        "UPDATE postings SET amount_minor=amount_minor+1 WHERE id=(SELECT p.id FROM postings p "
        "JOIN journals j ON j.id=p.journal_id WHERE j.operation_id=%s AND p.side='debit' LIMIT 1)",
        (operation_id,),
    )
    connection.close()
    with db["factory"]() as session:
        assert "journal_unbalanced" in {item.code for item in check_invariants(session)}


def test_journal_shape_corruption_is_reported(db):
    operation_id = _capture(db)
    connection = _owner(db)
    connection.execute("ALTER TABLE postings DISABLE TRIGGER posting_final_guard")
    connection.execute(
        "UPDATE postings SET account_id=(SELECT a.id FROM accounts a JOIN journals j "
        "ON j.merchant_id=a.merchant_id WHERE j.operation_id=%s AND a.code='merchant_payable') "
        "WHERE id=(SELECT p.id FROM postings p JOIN journals j ON j.id=p.journal_id "
        "WHERE j.operation_id=%s AND p.side='debit' LIMIT 1)",
        (operation_id, operation_id),
    )
    connection.close()
    with db["factory"]() as session:
        assert "journal_shape" in {item.code for item in check_invariants(session)}


def test_success_without_journal_is_reported(db):
    operation_id = _command(db)
    connection = _owner(db)
    connection.execute("UPDATE operations SET status='succeeded' WHERE id=%s", (operation_id,))
    connection.execute(
        "UPDATE payments SET status='succeeded' "
        "WHERE id=(SELECT payment_id FROM operations WHERE id=%s)",
        (operation_id,),
    )
    connection.close()
    with db["factory"]() as session:
        assert "success_without_journal" in {item.code for item in check_invariants(session)}


def test_journal_without_success_is_reported(db):
    operation_id = _capture(db)
    connection = _owner(db)
    connection.execute("UPDATE operations SET status='failed' WHERE id=%s", (operation_id,))
    connection.execute(
        "UPDATE payments SET status='failed' "
        "WHERE id=(SELECT payment_id FROM operations WHERE id=%s)",
        (operation_id,),
    )
    connection.close()
    with db["factory"]() as session:
        assert "journal_without_success" in {item.code for item in check_invariants(session)}


def test_clearing_mismatch_is_reported(db):
    operation_id = _capture(db)
    connection = _owner(db)
    connection.execute("ALTER TABLE postings DISABLE TRIGGER posting_final_guard")
    connection.execute(
        "UPDATE postings SET amount_minor=amount_minor+1 WHERE id=(SELECT p.id FROM postings p "
        "JOIN journals j ON j.id=p.journal_id WHERE j.operation_id=%s AND p.side='debit' LIMIT 1)",
        (operation_id,),
    )
    connection.close()
    with db["factory"]() as session:
        assert "clearing_mismatch" in {item.code for item in check_invariants(session)}


def test_payout_two_people_corruption_is_reported(db):
    _capture(db)
    with db["factory"].begin() as session:
        session.add_all(
            [
                User(id="usr_check_requester", username="check-requester", password_hash="x"),
                User(id="usr_check_reviewer", username="check-reviewer", password_hash="x"),
            ]
        )
    with db["factory"].begin() as session:
        payout = request_payout(
            session,
            merchant_id=db["merchant"],
            amount_minor=100,
            idempotency_key="payout-two-people",
            correlation_id="verify-correlation",
            actor_id="usr_check_requester",
            key_id=None,
        )
    with db["factory"].begin() as session:
        decide_payout(
            session,
            merchant_id=db["merchant"],
            payout_id=payout["payout_id"],
            reviewer_id="usr_check_reviewer",
            approve=True,
            reason=None,
            correlation_id="verify-correlation",
            idempotency_key="payout-two-people-approval",
        )
    connection = _owner(db)
    connection.execute("ALTER TABLE payouts DROP CONSTRAINT ck_payout_checker_distinct")
    connection.execute("ALTER TABLE payouts DROP CONSTRAINT ck_payout_two_people")
    connection.execute(
        "UPDATE payouts SET approved_by_user_id=requested_by_user_id WHERE id=%s",
        (payout["payout_id"],),
    )
    connection.close()
    with db["factory"]() as session:
        assert "payout_two_people" in {item.code for item in check_invariants(session)}


def test_reconciliation_totals_corruption_is_reported(db):
    statement_id = new_id("stm")
    run_id = new_id("rec")
    start = datetime(2026, 1, 1, tzinfo=UTC)
    with db["factory"].begin() as session:
        session.add(
            StatementVersion(
                id=statement_id,
                organisation_id=db["org"],
                merchant_id=db["merchant"],
                statement_identifier="verify-statement",
                revision=1,
                status="imported",
                source="csv",
                currency="GBP",
                opening_balance_minor=0,
                closing_balance_minor=0,
                period_start=start,
                period_end=datetime(2026, 1, 2, tzinfo=UTC),
                checksum="0" * 64,
                line_count=0,
                imported_by_type="system",
                imported_by_id="verify-test",
            )
        )
        session.flush()
        session.add(
            ReconciliationRun(
                id=run_id,
                organisation_id=db["org"],
                merchant_id=db["merchant"],
                statement_version_id=statement_id,
                status="clean",
                created_by_type="system",
                created_by_id="verify-test",
                cutoff_at=datetime.now(UTC),
                difference_minor=0,
                provider_closing_minor=0,
                application_closing_minor=0,
                open_material_exceptions=0,
            )
        )
        session.flush()
        session.get(StatementVersion, statement_id).latest_run_id = run_id
    connection = _owner(db)
    connection.execute(
        "ALTER TABLE reconciliation_runs DISABLE TRIGGER trg_reconciliation_run_guard"
    )
    connection.execute("UPDATE reconciliation_runs SET difference_minor=1 WHERE id=%s", (run_id,))
    connection.close()
    with db["factory"]() as session:
        assert "reconciliation_totals" in {item.code for item in check_invariants(session)}


def test_ten_thousand_payments_verify_without_per_row_work(db):
    """A check that joins per row needs minutes here; the statement limit makes it fail instead."""
    with _owner(db) as connection:
        org = connection.execute(
            "SELECT organisation_id FROM merchants WHERE id=%s", (db["merchant"],)
        ).fetchone()[0]
        for table in ("operations", "journals", "postings", "payments"):
            connection.execute(f"ALTER TABLE {table} DISABLE TRIGGER USER")
        for code, kind in (
            ("provider_clearing", "asset"),
            ("merchant_payable", "liability"),
            ("platform_fee_revenue", "revenue"),
        ):
            connection.execute(
                "INSERT INTO accounts (id, organisation_id, merchant_id, currency, code,"
                " account_type, lock_version) VALUES (%s, %s, %s, 'GBP', %s, %s, 0)"
                " ON CONFLICT DO NOTHING",
                (f"acc_{code}", org, db["merchant"], code, kind),
            )
        params = {"org": org, "merchant": db["merchant"]}
        for statement in (
            "INSERT INTO payments (id, organisation_id, merchant_id, order_reference, amount_minor,"
            " currency, payment_method, fee_minor, fee_rule, status) SELECT 'pay_'||n, %(org)s,"
            " %(merchant)s, 'ORDER-'||n, 10000, 'GBP', 'sim_success', 200, 'volume', 'succeeded'"
            " FROM generate_series(1, 10000) n",
            "INSERT INTO operations (id, organisation_id, merchant_id, payment_id, kind, status,"
            " amount_minor, currency, provider_reference) SELECT 'op_'||n, %(org)s, %(merchant)s,"
            " 'pay_'||n, 'capture', 'succeeded', 10000, 'GBP', 'cap_'||n"
            " FROM generate_series(1, 10000) n",
            "INSERT INTO journals (id, organisation_id, merchant_id, operation_id, event_reference,"
            " currency, finalised) SELECT 'jrn_'||n, %(org)s, %(merchant)s, 'op_'||n, 'cap_'||n,"
            " 'GBP', true FROM generate_series(1, 10000) n",
            "INSERT INTO postings (id, journal_id, merchant_id, account_id, currency, side,"
            " amount_minor) SELECT 'pst_'||code||n, 'jrn_'||n, %(merchant)s,"
            " (SELECT id FROM accounts a WHERE a.code=v.code), 'GBP',"
            " side, amount FROM generate_series(1, 10000) n CROSS JOIN (VALUES"
            " ('provider_clearing', 'debit', 10000), ('merchant_payable', 'credit', 9800),"
            " ('platform_fee_revenue', 'credit', 200)) v(code, side, amount)",
        ):
            connection.execute(statement, params)
        connection.execute("ANALYZE")
    with db["factory"]() as session:
        session.execute(text("SET LOCAL statement_timeout = '5s'"))
        assert check_invariants(session) == []
        assert check_invariants(session, db["merchant"]) == []
