"""Durable six-step demo orchestration.

Step work runs in a bounded (three thread) executor owned by the API process. The request
transaction only claims a database lease; provider, RabbitMQ, and reconciliation work happens
after that transaction closes. PostgreSQL row locks and unique step rows coordinate API workers.
"""

from __future__ import annotations

import hashlib
import json
import secrets
import time
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx
import psycopg
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from ledgerflow.config import Settings
from ledgerflow.domain.financial import (
    account_balance,
    active_reserved,
    decide_payout,
    request_payout,
    request_refund,
)
from ledgerflow.domain.payments import DomainConflict, submit_payment
from ledgerflow.domain.reconciliation import (
    ParsedLine,
    create_reconciliation_run,
    exception_note,
    exception_resolve,
    find_or_create_statement,
    process_reconciliation_run,
    proving_runs,
    statement_csv_bytes,
    validate_statement_csv,
)
from ledgerflow.ids import new_id
from ledgerflow.persistence.models import (
    Account,
    AuditEvent,
    CallbackReceipt,
    DeliveryAttempt,
    DemoRun,
    DemoStep,
    IdempotencyRecord,
    Journal,
    Membership,
    Merchant,
    Operation,
    Organisation,
    OutboxEvent,
    Payment,
    Posting,
    ReconciliationException,
    ReconciliationRun,
    Refund,
    StatementLine,
    StatementVersion,
    User,
)
from ledgerflow.verification import build_report

SCENARIO = "lost-response"
CAPTURE_ORDER = "WB-1042"
CAPTURE_KEY = "willow-WB-1042-capture-1"
REFUND_KEY = "willow-WB-1042-refund-1"
PAYOUT_KEY = "willow-WB-1042-payout-1"
PAYOUT_APPROVE_KEY = "willow-WB-1042-payout-approve-1"
STEP_TIMEOUT_SECONDS = 75
LEASE_SECONDS = 120

# These are scenario targets. Every reported actual below is read from PostgreSQL or the
# processor's separately authenticated inspector.
DEMO_EXPECTED = {
    "capture_minor": 12_500,
    "refund_minor": 2_500,
    "payout_minor": 9_750,
    "fee_minor": 250,
    "payable_after_refund_minor": 9_750,
    "refundable_after_refund_minor": 10_000,
    "wrong_statement_difference_minor": 100,
    "final_clearing_minor": 250,
    "final_revenue_minor": 250,
    "final_payable_minor": 0,
    "capture_count": 1,
    "duplicate_success_callbacks": 2,
    "stale_processing_callbacks": 1,
    "refund_count": 1,
    "payout_count": 1,
    "independent_provider_operation_count": 3,
    "journal_count": 3,
    "posting_count": 7,
    "turnover_minor": 24_750,
    "active_reservations": 0,
    "unexplained_differences": 0,
    "unbalanced_journals": 0,
}

STEP_DEFINITIONS = (
    (1, "charge", "Charge", "The processor may accept a capture even if its reply is lost."),
    (2, "retry", "Retry safely", "The original key must return the original operation."),
    (3, "refund", "Refund", "The fee stays earned and the refund reserves payable funds."),
    (
        4,
        "reconcile",
        "Reconcile",
        "Compare independent statement and ledger records, then preserve the correction.",
    ),
    (5, "payout", "Pay out", "A second person approves the payout after rechecking availability."),
    (6, "prove", "Prove it", "Verify the final balances, journals, postings, and statement."),
)


class DemoError(RuntimeError):
    """A safe, user-facing explanation of a failed demo step."""


def _utc_iso(value: datetime | None) -> str | None:
    return value.astimezone(UTC).isoformat().replace("+00:00", "Z") if value else None


def _check(name: str, expected: str | int, actual: str | int) -> dict[str, Any]:
    return {"name": name, "expected": expected, "actual": actual, "ok": expected == actual}


def _sentence(message: str) -> str:
    cleaned = " ".join(message.strip().split()).strip(" .")
    if not cleaned:
        cleaned = "The demo step could not complete"
    # Domain errors are controlled codes; never persist raw exception strings from HTTP clients.
    return f"{cleaned[:400]}."


def create_demo_run(
    session: Session,
    *,
    created_by_user_id: str,
    source_organisation_id: str,
    operator_user_id: str,
    reviewer_user_id: str,
) -> DemoRun:
    """Create an isolated merchant, accounts, identities, and six durable step rows."""
    if operator_user_id == reviewer_user_id:
        raise DemoError("The demo needs two different operator and reviewer accounts")
    run_id = new_id("demo")
    organisation = Organisation(id=new_id("org"), name=f"Willow Books demo {run_id[-8:]}")
    session.add(organisation)
    session.flush()
    merchant = Merchant(
        id=new_id("mer"),
        organisation_id=organisation.id,
        name="Willow Books",
        is_demo_run=True,
    )
    session.add(merchant)
    session.flush()
    session.add_all(
        [
            Account(
                id=new_id("acct"),
                organisation_id=organisation.id,
                merchant_id=merchant.id,
                currency="GBP",
                code=code,
                account_type=account_type,
            )
            for code, account_type in (
                ("provider_clearing", "asset"),
                ("merchant_payable", "liability"),
                ("platform_fee_revenue", "revenue"),
            )
        ]
    )
    session.add_all(
        [
            Membership(
                id=new_id("mem"),
                user_id=operator_user_id,
                merchant_id=merchant.id,
                organisation_id=organisation.id,
                role="operator",
            ),
            Membership(
                id=new_id("mem"),
                user_id=reviewer_user_id,
                merchant_id=merchant.id,
                organisation_id=organisation.id,
                role="reviewer",
            ),
        ]
    )
    showcase = session.scalar(select(User).where(User.username == "ledgerflow-showcase"))
    if showcase is None:
        from ledgerflow.auth.users import password_hash

        showcase = User(
            id=new_id("usr"),
            username="ledgerflow-showcase",
            password_hash=password_hash(secrets.token_urlsafe(32)),
        )
        session.add(showcase)
        session.flush()
    session.add(
        Membership(
            id=new_id("mem"),
            user_id=showcase.id,
            merchant_id=merchant.id,
            organisation_id=organisation.id,
            role="viewer",
        )
    )
    run = DemoRun(
        id=run_id,
        organisation_id=organisation.id,
        merchant_id=merchant.id,
        scenario=SCENARIO,
        status="in_progress",
        created_by_user_id=created_by_user_id,
        operator_user_id=operator_user_id,
        reviewer_user_id=reviewer_user_id,
        references={"order_reference": CAPTURE_ORDER},
    )
    session.add(run)
    session.flush()
    session.add_all(
        [
            DemoStep(
                id=new_id("dstep"),
                run_id=run.id,
                organisation_id=organisation.id,
                merchant_id=merchant.id,
                number=number,
                key=key,
                title=title,
                why=why,
                status="ready" if number == 1 else "locked",
                required_role="operator",
            )
            for number, key, title, why in STEP_DEFINITIONS
        ]
    )
    session.flush()
    # The unused source argument documents and validates the tenant the caller was authorized in.
    if not session.scalar(
        select(Membership.id).where(
            Membership.user_id == created_by_user_id,
            Membership.organisation_id == source_organisation_id,
            Membership.revoked_at.is_(None),
        )
    ):
        raise DemoError("The signed-in user no longer belongs to the source organisation")
    return run


def claim_demo_step(
    session: Session, *, run_id: str, actor_id: str, now: datetime | None = None
) -> tuple[DemoRun, DemoStep, str] | None:
    """Atomically claim one ready/waiting step. A live lease suppresses simultaneous clicks."""
    current = now or datetime.now(UTC)
    run = session.scalar(
        select(DemoRun)
        .where(DemoRun.id == run_id)
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    if run is None or run.status != "in_progress":
        return None
    step = session.scalar(
        select(DemoStep)
        .where(DemoStep.run_id == run_id, DemoStep.status.in_(("ready", "waiting", "running")))
        .order_by(DemoStep.number)
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    if step is None:
        return None
    expected_actor = (
        run.operator_user_id if step.required_role == "operator" else run.reviewer_user_id
    )
    if actor_id != expected_actor:
        raise PermissionError("wrong_role")
    if step.status == "running" and step.lease_until is not None and step.lease_until > current:
        return None
    token = new_id("lease")
    step.status = "running"
    step.attempt_count += 1
    step.started_at = step.started_at or current
    step.lease_token = token
    step.lease_until = current + timedelta(seconds=LEASE_SECONDS)
    run.lease_token = token
    run.lease_until = step.lease_until
    session.flush()
    return run, step, token


def recover_expired_demo_step(factory, *, run_id: str) -> bool:
    """Schedule the expired durable lease when a client reloads or polls after an API restart."""
    with factory.begin() as session:
        run = session.scalar(
            select(DemoRun).where(DemoRun.id == run_id, DemoRun.status == "in_progress")
        )
        if run is None:
            return False
        step = session.scalar(
            select(DemoStep).where(DemoStep.run_id == run_id, DemoStep.status == "running")
        )
        return bool(step and (step.lease_until is None or step.lease_until <= datetime.now(UTC)))


@contextmanager
def _listener(settings: Settings, channel: str) -> Iterator[psycopg.Connection]:
    if channel not in {
        "ledgerflow_operation_status",
        "ledgerflow_callback_receipt",
        "ledgerflow_demo_progress",
    }:
        raise ValueError("unsupported_demo_notification")
    password = settings.ledgerflow_db_app_password
    if password is None:
        raise DemoError("The application database credentials are unavailable")
    with psycopg.connect(
        host=settings.db_host,
        port=settings.db_port,
        dbname=settings.ledgerflow_db_name,
        user="ledgerflow_app",
        password=password.get_secret_value(),
        autocommit=True,
    ) as connection:
        connection.execute(f"LISTEN {channel}")
        yield connection


def _operation_snapshot(factory, operation_id: str) -> tuple[str | None, bool]:
    with factory() as session:
        operation = session.get(Operation, operation_id)
        saw_unknown = bool(
            session.scalar(
                select(AuditEvent.id).where(
                    AuditEvent.object_type == "operation",
                    AuditEvent.object_id == operation_id,
                    AuditEvent.action == "operation.unknown",
                )
            )
        )
        return (operation.status if operation else None), saw_unknown


def wait_operation(
    factory,
    settings: Settings,
    operation_id: str,
    *,
    status: str,
    timeout_seconds: int = STEP_TIMEOUT_SECONDS,
) -> str:
    """Wait for a committed operation transition using a PostgreSQL NOTIFY event."""
    deadline = time.monotonic() + timeout_seconds
    with _listener(settings, "ledgerflow_operation_status") as connection:
        while True:
            current, saw_unknown = _operation_snapshot(factory, operation_id)
            if status == "unknown" and saw_unknown:
                return "unknown"
            if current == status:
                return status
            if current in {"succeeded", "failed"}:
                raise DemoError(f"Operation ended as {current} before it reached {status}")
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError(
                    f"Operation did not reach {status} before the {timeout_seconds}-second deadline"
                )
            next(connection.notifies(timeout=remaining, stop_after=1), None)


def wait_demo_step(
    factory,
    settings: Settings,
    run_id: str,
    step_number: int,
    *,
    timeout_seconds: int = STEP_TIMEOUT_SECONDS,
) -> dict[str, Any]:
    """Wait for a step's persisted phase/status to change, for the CLI and recovery tooling."""
    deadline = time.monotonic() + timeout_seconds
    with _listener(settings, "ledgerflow_demo_progress") as connection:
        while True:
            with factory() as session:
                step = session.scalar(
                    select(DemoStep).where(
                        DemoStep.run_id == run_id, DemoStep.number == step_number
                    )
                )
                if step is None:
                    raise DemoError("The requested demo step does not exist")
                snapshot = {
                    "status": step.status,
                    "phase": step.phase,
                    "required_role": step.required_role,
                    "failure_sentence": step.failure_sentence,
                }
            if snapshot["status"] != "running":
                if snapshot["status"] == "failed":
                    raise DemoError(str(snapshot["failure_sentence"]))
                return snapshot
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError(
                    "Demo step "
                    f"{step_number} did not finish before the {timeout_seconds}-second deadline"
                )
            next(connection.notifies(timeout=remaining, stop_after=1), None)


def _wait_provider_callbacks(
    connection: psycopg.Connection,
    client: httpx.Client,
    settings: Settings,
    merchant_id: str,
    provider_reference: str,
    *,
    timeout_seconds: int = STEP_TIMEOUT_SECONDS,
) -> list[dict[str, Any]]:
    """Wait for independent processor callback records to reach terminal delivery states."""
    deadline = time.monotonic() + timeout_seconds
    while True:
        operation = next(
            (
                item
                for item in _provider_operations(client, settings, merchant_id)
                if item.get("reference") == provider_reference
            ),
            None,
        )
        callbacks = operation.get("callbacks", []) if operation else []
        types = {item.get("type") for item in callbacks}
        terminal = all(
            item.get("state") in {"delivered", "failed", "rejected"} for item in callbacks
        )
        if "operation.succeeded" in types and "operation.processing" in types and terminal:
            failed = [item for item in callbacks if item.get("state") != "delivered"]
            if failed:
                raise DemoError("A processor callback delivery did not succeed")
            return callbacks
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise TimeoutError(
                "Processor success and stale processing callbacks did not finish delivery "
                f"before the {timeout_seconds}-second deadline"
            )
        # The application receipt trigger wakes this listener for callback progress. The
        # bounded timeout also covers the short gap before the processor commits delivery state.
        next(connection.notifies(timeout=min(remaining, 0.5), stop_after=1), None)


def _admin_headers(settings: Settings) -> dict[str, str]:
    return {"Authorization": f"Bearer {settings.secret('processor_admin_token')}"}


def _provider_headers(settings: Settings) -> dict[str, str]:
    return {"Authorization": f"Bearer {settings.secret('processor_api_token')}"}


def _arm_fault(
    client: httpx.Client,
    settings: Settings,
    merchant_id: str,
    fault: str,
    *,
    params: dict[str, Any] | None = None,
) -> None:
    response = client.get(
        f"{settings.processor_base_url.rstrip('/')}/admin/faults",
        headers=_admin_headers(settings),
        params={"merchant_id": merchant_id},
    )
    if response.status_code == 404:
        raise DemoError(
            "The simulator's fault controls are switched off; set PROCESSOR_ADMIN_ENABLED=true in "
            ".env and start the release again"
        )
    if response.status_code != 200:
        raise DemoError("The simulator fault controller could not be reached")
    if any(item.get("fault") == fault for item in response.json().get("items", [])):
        return
    response = client.post(
        f"{settings.processor_base_url.rstrip('/')}/admin/faults",
        headers=_admin_headers(settings),
        json={
            "merchant_id": merchant_id,
            "fault": fault,
            "count": 1,
            "params": params or {},
            "expires_in_seconds": 600,
        },
    )
    if response.status_code != 201:
        raise DemoError("The simulator rejected a required demo fault control")


def clear_demo_faults(client: httpx.Client, settings: Settings, merchant_id: str) -> None:
    """Remove every fault scoped to this run; simulator expiry remains a second safety net."""
    try:
        result = client.get(
            f"{settings.processor_base_url.rstrip('/')}/admin/faults",
            headers=_admin_headers(settings),
            params={"merchant_id": merchant_id},
        )
        if result.status_code != 200:
            return
        for fault in result.json().get("items", []):
            client.delete(
                f"{settings.processor_base_url.rstrip('/')}/admin/faults/{fault['fault_id']}",
                headers=_admin_headers(settings),
            )
    except (httpx.HTTPError, ValueError, KeyError):
        # Expiring simulator faults are still bounded if its admin service is temporarily down.
        return


def _provider_operations(
    client: httpx.Client, settings: Settings, merchant_id: str
) -> list[dict[str, Any]]:
    response = client.get(
        f"{settings.processor_base_url.rstrip('/')}/inspector/operations",
        headers=_provider_headers(settings),
        params={"merchant_id": merchant_id},
    )
    if response.status_code != 200:
        raise DemoError("The independent processor inspector did not return operations")
    items = response.json().get("items")
    if not isinstance(items, list):
        raise DemoError("The independent processor inspector returned an invalid response")
    return items


def _issue_statement(client: httpx.Client, settings: Settings, run: DemoRun) -> dict[str, Any]:
    start = run.created_at.astimezone(UTC)
    end = start + timedelta(days=1)
    response = client.post(
        f"{settings.processor_base_url.rstrip('/')}/statements",
        headers=_provider_headers(settings),
        json={
            "merchant_id": run.merchant_id,
            "start": _utc_iso(start),
            "end": _utc_iso(end),
            "currency": "GBP",
        },
    )
    if response.status_code != 200:
        raise DemoError("The processor did not issue the requested statement version")
    value = response.json()
    if value.get("merchant_id") != run.merchant_id or value.get("currency") != "GBP":
        raise DemoError("The processor statement does not belong to this demo merchant")
    return value


def _import_statement(
    factory,
    payload: dict[str, Any],
    *,
    actor_id: str,
    correlation_id: str,
) -> tuple[str, int]:
    try:
        raw_lines = payload["lines"]
        csv_bytes = statement_csv_bytes(raw_lines)
        csv_text = csv_bytes.decode("utf-8")
        period_start = datetime.fromisoformat(payload["start"].replace("Z", "+00:00")).astimezone(
            UTC
        )
        period_end = datetime.fromisoformat(payload["end"].replace("Z", "+00:00")).astimezone(UTC)
        lines = [
            ParsedLine(
                index + 2,
                row["line_id"],
                row["operation_reference"],
                row["kind"],
                int(row["amount_minor"]),
                row["currency"],
                datetime.fromisoformat(row["effective_at"].replace("Z", "+00:00")).astimezone(UTC),
            )
            for index, row in enumerate(raw_lines)
        ]
        validation = validate_statement_csv(
            csv_text,
            currency=payload["currency"],
            opening_balance_minor=int(payload["opening_balance_minor"]),
            closing_balance_minor=int(payload["closing_balance_minor"]),
            period_start=period_start,
            period_end=period_end,
        )
        if not validation.valid:
            raise DemoError(validation.errors[0]["message"])
    except (KeyError, TypeError, ValueError, AttributeError) as exc:
        if isinstance(exc, DemoError):
            raise
        raise DemoError("The processor statement failed validation") from None
    checksum = hashlib.sha256(csv_bytes).hexdigest()
    with factory.begin() as session:
        merchant = session.get(Merchant, payload["merchant_id"])
        if merchant is None:
            raise DemoError("The statement merchant no longer exists")
        statement, _ = find_or_create_statement(
            session,
            merchant_id=merchant.id,
            organisation_id=merchant.organisation_id,
            statement_identifier=payload["statement_id"],
            revision=int(payload["revision"]),
            source="simulator",
            currency=payload["currency"],
            opening_balance_minor=int(payload["opening_balance_minor"]),
            closing_balance_minor=int(payload["closing_balance_minor"]),
            period_start=period_start,
            period_end=period_end,
            checksum=checksum,
            lines=lines,
            actor_type="user",
            actor_id=actor_id,
            user_id=actor_id,
            correlation_id=correlation_id,
        )
        return statement.id, statement.revision


def _reconcile(factory, statement_id: str, actor_id: str, correlation_id: str) -> str:
    with factory.begin() as session:
        statement = session.get(StatementVersion, statement_id)
        if statement is None:
            raise DemoError("The imported statement version no longer exists")
        run, _ = create_reconciliation_run(
            session,
            statement,
            actor_type="user",
            actor_id=actor_id,
            now=datetime.now(UTC),
            grace_seconds=0,
            correlation_id=correlation_id,
        )
        run_id = run.id
    process_reconciliation_run(factory, run_id)
    with factory() as session:
        completed = session.get(ReconciliationRun, run_id)
        if completed is None or completed.status not in {"clean", "pending", "exceptions"}:
            raise DemoError("The reconciliation run did not finish")
        return completed.id


def _run_details(factory, run_id: str) -> dict[str, Any]:
    with factory() as session:
        row = session.get(ReconciliationRun, run_id)
        if row is None:
            raise DemoError("The reconciliation result is missing")
        return {
            "status": row.status,
            "difference_minor": row.difference_minor,
            "open_material_exceptions": row.open_material_exceptions,
            "statement_id": row.statement_version_id,
        }


def _step_one(factory, settings: Settings, run: DemoRun) -> dict[str, Any]:
    with httpx.Client(timeout=5) as client:
        _arm_fault(client, settings, run.merchant_id, "accept_then_drop_response")
        _arm_fault(client, settings, run.merchant_id, "hold_callbacks")
        _arm_fault(client, settings, run.merchant_id, "duplicate_callback", params={"copies": 2})
        _arm_fault(client, settings, run.merchant_id, "stale_processing_after_final")
    with factory.begin() as session:
        command_status, body = submit_payment(
            session,
            merchant_id=run.merchant_id,
            idempotency_key=CAPTURE_KEY,
            order_reference=CAPTURE_ORDER,
            amount_minor=DEMO_EXPECTED["capture_minor"],
            currency="GBP",
            payment_method="sim_success",
            correlation_id=new_id("cor"),
            actor_type="user",
            actor_id=run.operator_user_id,
        )
        payment_id, operation_id = body["payment_id"], body["operation_id"]
    seen = wait_operation(factory, settings, operation_id, status="unknown")
    with factory() as session:
        payment = session.get(Payment, payment_id)
        operation = session.get(Operation, operation_id)
        provider_reference = operation.provider_reference if operation else ""
    if payment is None:
        raise DemoError("The capture command did not persist a payment")
    return {
        "checks": [
            _check("payment command HTTP status", 202, command_status),
            _check("payment status after lost reply", "unknown", seen),
        ],
        "events": [
            {
                "at": _utc_iso(datetime.now(UTC)),
                "title": "Processor accepted capture; reply was lost and callbacks are held.",
            }
        ],
        "evidence": [
            {"label": "Payment detail", "href": f"/m/{run.merchant_id}/payments/{payment_id}"},
            {
                "label": "Capture operation",
                "href": f"/v1/merchants/{run.merchant_id}/operations/{operation_id}",
            },
        ],
        "references": {
            "payment_id": payment_id,
            "capture_operation_id": operation_id,
            "capture_provider_reference": provider_reference,
        },
    }


def _step_two(factory, settings: Settings, run: DemoRun, refs: dict[str, Any]) -> dict[str, Any]:
    operation_id = str(refs["capture_operation_id"])
    with _listener(settings, "ledgerflow_callback_receipt") as connection:
        with factory.begin() as session:
            retry_status, response = submit_payment(
                session,
                merchant_id=run.merchant_id,
                idempotency_key=CAPTURE_KEY,
                order_reference=CAPTURE_ORDER,
                amount_minor=DEMO_EXPECTED["capture_minor"],
                currency="GBP",
                payment_method="sim_success",
                correlation_id=new_id("cor"),
                actor_type="user",
                actor_id=run.operator_user_id,
            )
            if response["operation_id"] != operation_id:
                raise DemoError("The retry returned a different operation")
        with httpx.Client(timeout=5) as client:
            released = client.post(
                f"{settings.processor_base_url.rstrip('/')}/admin/callbacks/release",
                headers=_admin_headers(settings),
                json={"merchant_id": run.merchant_id},
            )
            if released.status_code != 200:
                raise DemoError("The processor did not release the held callbacks")
            callbacks = _wait_provider_callbacks(
                connection,
                client,
                settings,
                run.merchant_id,
                str(refs["capture_provider_reference"]),
            )
            success_event_id = next(
                event["event_id"] for event in callbacks if event["type"] == "operation.succeeded"
            )
            stale_event_id = next(
                event["event_id"] for event in callbacks if event["type"] == "operation.processing"
            )
            with factory() as session:
                success_receipts = int(
                    session.scalar(
                        select(func.count())
                        .select_from(CallbackReceipt)
                        .where(
                            CallbackReceipt.operation_id == operation_id,
                            CallbackReceipt.event_id == success_event_id,
                        )
                    )
                    or 0
                )
                stale_receipts = int(
                    session.scalar(
                        select(func.count())
                        .select_from(CallbackReceipt)
                        .where(
                            CallbackReceipt.operation_id == operation_id,
                            CallbackReceipt.event_id == stale_event_id,
                        )
                    )
                    or 0
                )
            provider_delivery_attempts = sum(
                len(event.get("deliveries", [])) for event in callbacks
            )
            provider_operations = _provider_operations(client, settings, run.merchant_id)
    final_status = wait_operation(factory, settings, operation_id, status="succeeded")
    with factory() as session:
        journal_count = int(
            session.scalar(
                select(func.count())
                .select_from(Journal)
                .where(Journal.operation_id == operation_id)
            )
            or 0
        )
    provider_capture_count = sum(
        item.get("reference") == refs["capture_provider_reference"] for item in provider_operations
    )
    return {
        "checks": [
            _check("retry HTTP status", 202, retry_status),
            _check("retry payment id", refs["payment_id"], response["payment_id"]),
            _check("retry operation id", operation_id, str(response["operation_id"])),
            _check(
                "independent provider capture count",
                DEMO_EXPECTED["capture_count"],
                provider_capture_count,
            ),
            _check("capture journal count", 1, journal_count),
            _check(
                "duplicate success callback deliveries",
                DEMO_EXPECTED["duplicate_success_callbacks"],
                success_receipts,
            ),
            _check(
                "stale processing callback deliveries",
                DEMO_EXPECTED["stale_processing_callbacks"],
                stale_receipts,
            ),
            _check(
                "independent processor callback delivery attempts",
                DEMO_EXPECTED["duplicate_success_callbacks"]
                + DEMO_EXPECTED["stale_processing_callbacks"],
                provider_delivery_attempts,
            ),
            _check("capture final status", "succeeded", final_status),
        ],
        "events": [
            {
                "at": _utc_iso(datetime.now(UTC)),
                "title": (
                    "Original key replayed; held callbacks delivered with duplicate success "
                    "and stale processing."
                ),
            }
        ],
        "evidence": [
            {
                "label": "Capture payment",
                "href": f"/m/{run.merchant_id}/payments/{refs['payment_id']}",
            }
        ],
        "references": {},
    }


def _step_three(factory, settings: Settings, run: DemoRun, refs: dict[str, Any]) -> dict[str, Any]:
    with factory.begin() as session:
        result = request_refund(
            session,
            merchant_id=run.merchant_id,
            payment_id=str(refs["payment_id"]),
            amount_minor=DEMO_EXPECTED["refund_minor"],
            idempotency_key=REFUND_KEY,
            correlation_id=new_id("cor"),
            actor_id=run.operator_user_id,
        )
        refund_id, operation_id = result["refund_id"], result["operation_id"]
    status = wait_operation(factory, settings, operation_id, status="succeeded")
    with factory() as session:
        payable = account_balance(session, run.merchant_id, "merchant_payable")
        payment = session.get(Payment, str(refs["payment_id"]))
        refunds = session.scalars(
            select(Refund).where(Refund.payment_id == refs["payment_id"])
        ).all()
        refundable = (
            payment.amount_minor
            - sum(row.amount_minor for row in refunds if row.status == "succeeded")
            if payment
            else -1
        )
    return {
        "checks": [
            _check("refund status", "succeeded", status),
            _check(
                "refundable amount after refund",
                DEMO_EXPECTED["refundable_after_refund_minor"],
                refundable,
            ),
            _check(
                "merchant payable after refund",
                DEMO_EXPECTED["payable_after_refund_minor"],
                payable,
            ),
        ],
        "events": [
            {
                "at": _utc_iso(datetime.now(UTC)),
                "title": "£25.00 refund completed; £100.00 remains refundable.",
            }
        ],
        "evidence": [{"label": "Refund", "href": f"/m/{run.merchant_id}/refunds/{refund_id}"}],
        "references": {"refund_id": refund_id, "refund_operation_id": operation_id},
    }


def _step_four_operator(
    factory, settings: Settings, run: DemoRun, refs: dict[str, Any]
) -> dict[str, Any]:
    with factory() as session:
        journals_before = int(
            session.scalar(
                select(func.count())
                .select_from(Journal)
                .where(Journal.merchant_id == run.merchant_id)
            )
            or 0
        )
    with httpx.Client(timeout=5) as client:
        _arm_fault(
            client,
            settings,
            run.merchant_id,
            "statement_amount_error",
            params={"kind": "refund", "amount_delta_minor": 100},
        )
        wrong_payload = _issue_statement(client, settings, run)
        wrong_statement_id, _ = _import_statement(
            factory,
            wrong_payload,
            actor_id=run.operator_user_id,
            correlation_id=new_id("cor"),
        )
        wrong_run_id = _reconcile(factory, wrong_statement_id, run.operator_user_id, new_id("cor"))
        wrong = _run_details(factory, wrong_run_id)
        if wrong["difference_minor"] != DEMO_EXPECTED["wrong_statement_difference_minor"]:
            raise DemoError(
                "The wrong refund statement differed by "
                f"{wrong['difference_minor']} pence, not 100 pence"
            )
        try:
            with factory.begin() as session:
                request_payout(
                    session,
                    merchant_id=run.merchant_id,
                    amount_minor=DEMO_EXPECTED["payout_minor"],
                    idempotency_key="willow-WB-1042-hold-check",
                    correlation_id=new_id("cor"),
                    actor_id=run.operator_user_id,
                    key_id=None,
                )
        except DomainConflict as exc:
            payout_blocked = exc.code == "reconciliation_hold"
        else:
            raise DemoError("A payout was allowed while the wrong statement exception was open")
        corrected_payload = _issue_statement(client, settings, run)
    corrected_statement_id, corrected_revision = _import_statement(
        factory,
        corrected_payload,
        actor_id=run.operator_user_id,
        correlation_id=new_id("cor"),
    )
    corrected_run_id = _reconcile(
        factory, corrected_statement_id, run.operator_user_id, new_id("cor")
    )
    corrected = _run_details(factory, corrected_run_id)
    with factory() as session:
        exception = session.scalar(
            select(ReconciliationException).where(
                ReconciliationException.merchant_id == run.merchant_id,
                ReconciliationException.kind == "refund",
                ReconciliationException.status.in_(("open", "investigating")),
            )
        )
        if exception is None:
            raise DemoError("The first reconciliation exception was not preserved")
        proving = proving_runs(session, [exception.id])
        evidence_run_id = proving.get(exception.id)
        if evidence_run_id != corrected_run_id:
            raise DemoError(
                "The corrected statement did not provide evidence for the original exception"
            )
        exception_note(
            session,
            exception,
            actor_id=run.operator_user_id,
            text_value="Corrected processor revision matches the posted refund movement.",
            correlation_id=new_id("cor"),
        )
        exception_id = exception.id
        journals_after = int(
            session.scalar(
                select(func.count())
                .select_from(Journal)
                .where(Journal.merchant_id == run.merchant_id)
            )
            or 0
        )
    if corrected["difference_minor"] != 0 or corrected["status"] != "clean":
        raise DemoError("The corrected statement did not reconcile cleanly")
    return {
        "checks": [
            _check(
                "incorrect statement difference in pence",
                DEMO_EXPECTED["wrong_statement_difference_minor"],
                wrong["difference_minor"],
            ),
            _check(
                "payout blocked by material exception",
                "blocked",
                "blocked" if payout_blocked else "allowed",
            ),
            _check("corrected statement difference in pence", 0, corrected["difference_minor"]),
            _check(
                "journal rows changed during statement correction",
                0,
                journals_after - journals_before,
            ),
        ],
        "events": [
            {
                "at": _utc_iso(datetime.now(UTC)),
                "title": "Revision 1 showed a £1.00 refund mismatch; the payout hold was active.",
            },
            {
                "at": _utc_iso(datetime.now(UTC)),
                "title": (
                    f"Revision {corrected_revision} reconciled; the original exception "
                    "awaits reviewer resolution."
                ),
            },
        ],
        "evidence": [
            {
                "label": "Wrong statement",
                "href": f"/m/{run.merchant_id}/reconciliation/statements/{wrong_statement_id}",
            },
            {
                "label": "Corrected statement",
                "href": f"/m/{run.merchant_id}/reconciliation/statements/{corrected_statement_id}",
            },
            {
                "label": "Original exception",
                "href": f"/m/{run.merchant_id}/reconciliation/exceptions/{exception_id}",
            },
        ],
        "references": {
            "wrong_statement_id": wrong_statement_id,
            "wrong_reconciliation_run_id": wrong_run_id,
            "corrected_statement_id": corrected_statement_id,
            "corrected_reconciliation_run_id": corrected_run_id,
            "reconciliation_exception_id": exception_id,
        },
        "wait_role": "reviewer",
        "phase": "resolve",
    }


def _step_four_reviewer(factory, run: DemoRun, refs: dict[str, Any]) -> dict[str, Any]:
    with factory.begin() as session:
        exception = session.get(ReconciliationException, str(refs["reconciliation_exception_id"]))
        if exception is None:
            raise DemoError("The refund discrepancy is no longer available to resolve")
        exception_resolve(
            session,
            exception,
            reviewer_id=run.reviewer_user_id,
            reason="Corrected provider statement revision matches the application ledger.",
            evidence_run_id=str(refs["corrected_reconciliation_run_id"]),
            correlation_id=new_id("cor"),
        )
        actual = exception.status
    return {
        "checks": [_check("original exception resolution", "resolved", actual)],
        "events": [
            {
                "at": _utc_iso(datetime.now(UTC)),
                "title": "Reviewer resolved the original exception with the clean corrected run.",
            }
        ],
        "evidence": [
            {
                "label": "Resolved exception",
                "href": (
                    f"/m/{run.merchant_id}/reconciliation/exceptions/"
                    f"{refs['reconciliation_exception_id']}"
                ),
            }
        ],
        "references": {},
    }


def _step_five_operator(factory, run: DemoRun) -> dict[str, Any]:
    with factory.begin() as session:
        result = request_payout(
            session,
            merchant_id=run.merchant_id,
            amount_minor=DEMO_EXPECTED["payout_minor"],
            idempotency_key=PAYOUT_KEY,
            correlation_id=new_id("cor"),
            actor_id=run.operator_user_id,
            key_id=None,
        )
    return {
        "checks": [_check("payout request status", "awaiting_approval", result["status"])],
        "events": [
            {
                "at": _utc_iso(datetime.now(UTC)),
                "title": "Operator reserved £97.50 and requested payout approval.",
            }
        ],
        "evidence": [
            {
                "label": "Payout request",
                "href": f"/m/{run.merchant_id}/payouts/{result['payout_id']}",
            }
        ],
        "references": {"payout_id": result["payout_id"]},
        "wait_role": "reviewer",
        "phase": "approve",
    }


def _step_five_reviewer(
    factory, settings: Settings, run: DemoRun, refs: dict[str, Any]
) -> dict[str, Any]:
    with factory.begin() as session:
        payout_id = str(refs["payout_id"])
        result = decide_payout(
            session,
            merchant_id=run.merchant_id,
            payout_id=payout_id,
            reviewer_id=run.reviewer_user_id,
            approve=True,
            reason=None,
            correlation_id=new_id("cor"),
            idempotency_key=PAYOUT_APPROVE_KEY,
        )
        operation_id = str(result["operation_id"])
    status = wait_operation(factory, settings, operation_id, status="succeeded")
    with httpx.Client(timeout=5) as client:
        final_payload = _issue_statement(client, settings, run)
    final_statement_id, _ = _import_statement(
        factory,
        final_payload,
        actor_id=run.reviewer_user_id,
        correlation_id=new_id("cor"),
    )
    final_run_id = _reconcile(factory, final_statement_id, run.reviewer_user_id, new_id("cor"))
    final = _run_details(factory, final_run_id)
    if final["status"] != "clean" or final["difference_minor"] != 0:
        raise DemoError("The final statement did not reconcile with zero difference")
    with factory() as session:
        payable = account_balance(session, run.merchant_id, "merchant_payable")
        clearing = account_balance(session, run.merchant_id, "provider_clearing")
    return {
        "checks": [
            _check("payout status", "succeeded", status),
            _check(
                "remaining provider clearing in pence",
                DEMO_EXPECTED["final_clearing_minor"],
                clearing,
            ),
            _check("final statement difference in pence", 0, final["difference_minor"]),
            _check("payable after payout in pence", DEMO_EXPECTED["final_payable_minor"], payable),
        ],
        "events": [
            {
                "at": _utc_iso(datetime.now(UTC)),
                "title": (
                    "Reviewer approved payout; provider settled it and final statement reconciled."
                ),
            }
        ],
        "evidence": [
            {"label": "Payout", "href": f"/m/{run.merchant_id}/payouts/{refs['payout_id']}"},
            {
                "label": "Final statement",
                "href": f"/m/{run.merchant_id}/reconciliation/statements/{final_statement_id}",
            },
        ],
        "references": {
            "payout_operation_id": operation_id,
            "final_statement_id": final_statement_id,
            "final_reconciliation_run_id": final_run_id,
        },
    }


def _step_six(factory, settings: Settings, run: DemoRun, refs: dict[str, Any]) -> dict[str, Any]:
    with httpx.Client(timeout=5) as client:
        provider_operations = _provider_operations(client, settings, run.merchant_id)
    with factory() as session:
        report = build_report(session, run.merchant_id)
        counts = {
            "capture_count": int(
                session.scalar(
                    select(func.count())
                    .select_from(Operation)
                    .where(
                        Operation.merchant_id == run.merchant_id,
                        Operation.kind == "capture",
                        Operation.status == "succeeded",
                    )
                )
                or 0
            ),
            "refund_count": int(
                session.scalar(
                    select(func.count())
                    .select_from(Operation)
                    .where(
                        Operation.merchant_id == run.merchant_id,
                        Operation.kind == "refund",
                        Operation.status == "succeeded",
                    )
                )
                or 0
            ),
            "payout_count": int(
                session.scalar(
                    select(func.count())
                    .select_from(Operation)
                    .where(
                        Operation.merchant_id == run.merchant_id,
                        Operation.kind == "payout",
                        Operation.status == "succeeded",
                    )
                )
                or 0
            ),
            "journal_count": int(
                session.scalar(
                    select(func.count())
                    .select_from(Journal)
                    .where(Journal.merchant_id == run.merchant_id)
                )
                or 0
            ),
            "posting_count": int(
                session.scalar(
                    select(func.count())
                    .select_from(Posting)
                    .where(Posting.merchant_id == run.merchant_id)
                )
                or 0
            ),
            "debit_turnover_minor": int(
                session.scalar(
                    select(func.coalesce(func.sum(Posting.amount_minor), 0)).where(
                        Posting.merchant_id == run.merchant_id, Posting.side == "debit"
                    )
                )
                or 0
            ),
            "credit_turnover_minor": int(
                session.scalar(
                    select(func.coalesce(func.sum(Posting.amount_minor), 0)).where(
                        Posting.merchant_id == run.merchant_id, Posting.side == "credit"
                    )
                )
                or 0
            ),
            "clearing_minor": account_balance(session, run.merchant_id, "provider_clearing"),
            "revenue_minor": account_balance(session, run.merchant_id, "platform_fee_revenue"),
            "payable_minor": account_balance(session, run.merchant_id, "merchant_payable"),
            "active_reservations": active_reserved(session, run.merchant_id),
            "unresolved_exceptions": int(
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
            ),
        }
        final_run = session.get(ReconciliationRun, str(refs["final_reconciliation_run_id"]))
        counts["final_difference_minor"] = final_run.difference_minor if final_run else -1
        counts["unbalanced_journals"] = int(
            next(
                check["violations"]
                for check in report["checks"]
                if check["name"] == "journal_unbalanced"
            )
        )
        counts["provider_operations"] = len(provider_operations)
        capture_provider_count = sum(item.get("kind") == "capture" for item in provider_operations)
    expected_actual = {
        "capture_count": (DEMO_EXPECTED["capture_count"], counts["capture_count"]),
        "refund_count": (DEMO_EXPECTED["refund_count"], counts["refund_count"]),
        "payout_count": (DEMO_EXPECTED["payout_count"], counts["payout_count"]),
        "journal_count": (DEMO_EXPECTED["journal_count"], counts["journal_count"]),
        "posting_count": (DEMO_EXPECTED["posting_count"], counts["posting_count"]),
        "debit_turnover_minor": (DEMO_EXPECTED["turnover_minor"], counts["debit_turnover_minor"]),
        "credit_turnover_minor": (DEMO_EXPECTED["turnover_minor"], counts["credit_turnover_minor"]),
        "provider_clearing_minor": (
            DEMO_EXPECTED["final_clearing_minor"],
            counts["clearing_minor"],
        ),
        "platform_fee_revenue_minor": (
            DEMO_EXPECTED["final_revenue_minor"],
            counts["revenue_minor"],
        ),
        "merchant_payable_minor": (DEMO_EXPECTED["final_payable_minor"], counts["payable_minor"]),
        "active_reservations": (
            DEMO_EXPECTED["active_reservations"],
            counts["active_reservations"],
        ),
        "final_statement_difference_minor": (
            DEMO_EXPECTED["unexplained_differences"],
            counts["final_difference_minor"],
        ),
        "unresolved_exceptions": (
            DEMO_EXPECTED["unexplained_differences"],
            counts["unresolved_exceptions"],
        ),
        "unbalanced_journals": (
            DEMO_EXPECTED["unbalanced_journals"],
            counts["unbalanced_journals"],
        ),
        "independent_provider_capture_count": (
            DEMO_EXPECTED["capture_count"],
            capture_provider_count,
        ),
        "independent_provider_operation_count": (
            DEMO_EXPECTED["independent_provider_operation_count"],
            counts["provider_operations"],
        ),
    }
    checks = [
        _check(name, expected, actual) for name, (expected, actual) in expected_actual.items()
    ]
    with httpx.Client(timeout=5) as client:
        clear_demo_faults(client, settings, run.merchant_id)
    return {
        "checks": checks,
        "events": [
            {
                "at": _utc_iso(datetime.now(UTC)),
                "title": "Canonical ledger and independent processor totals agree.",
            }
        ],
        "evidence": [{"label": "Evidence bundle", "href": f"/v1/demo/runs/{run.id}/evidence"}],
        "references": {},
    }


def perform_demo_step(
    factory, settings: Settings, run_id: str, step_id: str, lease_token: str
) -> None:
    """Run one claimed step outside its claim transaction and persist its result atomically."""
    with factory() as session:
        run = session.get(DemoRun, run_id)
        step = session.get(DemoStep, step_id)
        if run is None or step is None or step.lease_token != lease_token:
            return
        refs = dict(run.references)
        step_number = step.number
        phase = step.phase
    result: dict[str, Any] = {}
    try:
        if step_number == 1:
            result = _step_one(factory, settings, run)
        elif step_number == 2:
            result = _step_two(factory, settings, run, refs)
        elif step_number == 3:
            result = _step_three(factory, settings, run, refs)
        elif step_number == 4 and phase == "main":
            result = _step_four_operator(factory, settings, run, refs)
        elif step_number == 4:
            result = _step_four_reviewer(factory, run, refs)
        elif step_number == 5 and phase == "main":
            result = _step_five_operator(factory, run)
        elif step_number == 5:
            result = _step_five_reviewer(factory, settings, run, refs)
        elif step_number == 6:
            result = _step_six(factory, settings, run, refs)
        else:
            raise DemoError("The demo step has an unsupported scenario action")
        failed_checks = [item for item in result.get("checks", []) if not item.get("ok")]
        if failed_checks:
            failed = failed_checks[0]
            raise DemoError(
                f"{failed['name']} differed: expected {failed['expected']}; "
                f"actual {failed['actual']}"
            )
        with factory.begin() as session:
            current_run = session.scalar(
                select(DemoRun).where(DemoRun.id == run_id).with_for_update()
            )
            locked = session.scalar(
                select(DemoStep).where(DemoStep.id == step_id).with_for_update()
            )
            if locked is None or current_run is None or locked.lease_token != lease_token:
                return
            locked.checks = [*locked.checks, *result.get("checks", [])]
            locked.events = [*locked.events, *result.get("events", [])]
            locked.evidence = [*locked.evidence, *result.get("evidence", [])]
            current_run.references = {**current_run.references, **result.get("references", {})}
            locked.lease_until = None
            locked.lease_token = None
            current_run.lease_until = None
            current_run.lease_token = None
            if result.get("wait_role"):
                locked.status = "waiting"
                locked.required_role = result["wait_role"]
                locked.phase = result["phase"]
                locked.completed_at = None
            else:
                locked.status = "passed"
                locked.completed_at = datetime.now(UTC)
                following = session.scalar(
                    select(DemoStep).where(
                        DemoStep.run_id == run_id, DemoStep.number == step_number + 1
                    )
                )
                if following is not None:
                    following.status = "ready"
                else:
                    current_run.status = "passed"
                    current_run.completed_at = datetime.now(UTC)
    except Exception as exc:
        with httpx.Client(timeout=4) as client:
            clear_demo_faults(client, settings, run.merchant_id)
        message = (
            exc.args[0]
            if isinstance(exc, (DemoError, DomainConflict, TimeoutError)) and exc.args
            else "The demo action failed while processing its evidence"
        )
        sentence = _sentence(str(message).replace("_", " "))
        with factory.begin() as session:
            current_run = session.scalar(
                select(DemoRun).where(DemoRun.id == run_id).with_for_update()
            )
            locked = session.scalar(
                select(DemoStep).where(DemoStep.id == step_id).with_for_update()
            )
            if locked is not None and current_run is not None and locked.lease_token == lease_token:
                locked.status = "failed"
                locked.failure_sentence = sentence
                locked.checks = [*locked.checks, *result.get("checks", [])]
                locked.events = [
                    *locked.events,
                    *result.get("events", []),
                    {"at": _utc_iso(datetime.now(UTC)), "title": sentence},
                ]
                locked.evidence = [*locked.evidence, *result.get("evidence", [])]
                current_run.references = {**current_run.references, **result.get("references", {})}
                if not result.get("checks"):
                    locked.checks = [
                        *locked.checks,
                        _check("step completion", "completed", sentence),
                    ]
                locked.lease_until = None
                locked.lease_token = None
                current_run.status = "failed"
                current_run.lease_until = None
                current_run.lease_token = None
                current_run.completed_at = datetime.now(UTC)


def demo_evidence(factory, settings: Settings, run_id: str) -> dict[str, Any] | None:
    """Build a sanitized, relational evidence bundle without credentials or raw secrets."""
    with factory() as session:
        run = session.get(DemoRun, run_id)
        if run is None:
            return None
        merchant = session.get(Merchant, run.merchant_id)
        payments = session.scalars(
            select(Payment).where(Payment.merchant_id == run.merchant_id)
        ).all()
        operations = session.scalars(
            select(Operation)
            .where(Operation.merchant_id == run.merchant_id)
            .order_by(Operation.created_at, Operation.id)
        ).all()
        operation_ids = [row.id for row in operations]
        journals = session.scalars(
            select(Journal)
            .where(Journal.merchant_id == run.merchant_id)
            .order_by(Journal.created_at, Journal.id)
        ).all()
        statements = session.scalars(
            select(StatementVersion)
            .where(StatementVersion.merchant_id == run.merchant_id)
            .order_by(StatementVersion.revision)
        ).all()
        statement_ids = [row.id for row in statements]
        statement_lines = (
            session.scalars(
                select(StatementLine)
                .where(StatementLine.statement_version_id.in_(statement_ids))
                .order_by(StatementLine.statement_version_id, StatementLine.row_number)
            ).all()
            if statement_ids
            else []
        )
        requests = session.scalars(
            select(IdempotencyRecord)
            .where(IdempotencyRecord.merchant_id == run.merchant_id)
            .order_by(IdempotencyRecord.created_at, IdempotencyRecord.id)
        ).all()
        outbox = session.scalars(
            select(OutboxEvent)
            .where(OutboxEvent.merchant_id == run.merchant_id)
            .order_by(OutboxEvent.created_at, OutboxEvent.id)
        ).all()
        attempts = (
            session.scalars(
                select(DeliveryAttempt)
                .where(DeliveryAttempt.operation_id.in_(operation_ids))
                .order_by(DeliveryAttempt.created_at, DeliveryAttempt.attempt_no)
            ).all()
            if operation_ids
            else []
        )
        receipts = session.scalars(
            select(CallbackReceipt)
            .where(CallbackReceipt.merchant_id == run.merchant_id)
            .order_by(CallbackReceipt.created_at, CallbackReceipt.id)
        ).all()
        postings = session.scalars(
            select(Posting)
            .where(Posting.merchant_id == run.merchant_id)
            .order_by(Posting.created_at, Posting.id)
        ).all()
        posted_journals = [
            {
                "journal_id": journal.id,
                "operation_id": journal.operation_id,
                "event_reference": journal.event_reference,
                "currency": journal.currency,
                "created_at": _utc_iso(journal.created_at),
                "postings": [
                    {
                        "account_id": posting.account_id,
                        "side": posting.side,
                        "amount_minor": posting.amount_minor,
                        "currency": posting.currency,
                    }
                    for posting in postings
                    if posting.journal_id == journal.id
                ],
            }
            for journal in journals
        ]
        reconciliation_runs = session.scalars(
            select(ReconciliationRun)
            .where(ReconciliationRun.merchant_id == run.merchant_id)
            .order_by(ReconciliationRun.created_at, ReconciliationRun.id)
        ).all()
        step_rows = session.scalars(
            select(DemoStep).where(DemoStep.run_id == run.id).order_by(DemoStep.number)
        ).all()
        request_rows = [
            {
                "method": row.method,
                "action_path": row.action_path,
                "response_status": row.response_status,
                "response": row.response_body,
                "key_redacted": True,
                "created_at": _utc_iso(row.created_at),
            }
            for row in requests
        ]
        bundle = {
            "schema_version": 1,
            "run": {
                "id": run.id,
                "scenario": run.scenario,
                "status": run.status,
                "merchant_id": run.merchant_id,
                "merchant_name": merchant.name if merchant else "Willow Books",
                "created_at": _utc_iso(run.created_at),
            },
            "order": [
                {
                    "payment_id": payment.id,
                    "order_reference": payment.order_reference,
                    "amount_minor": payment.amount_minor,
                    "currency": payment.currency,
                    "fee_minor": payment.fee_minor,
                    "fee_rule": payment.fee_rule,
                    "status": payment.status,
                }
                for payment in payments
            ],
            "requests": request_rows,
            "operations": [
                {
                    "operation_id": operation.id,
                    "provider_reference": operation.provider_reference,
                    "kind": operation.kind,
                    "amount_minor": operation.amount_minor,
                    "currency": operation.currency,
                    "status": operation.status,
                    "provider_operation_id": operation.provider_operation_id,
                    "payment_id": operation.payment_id,
                    "refund_id": operation.refund_id,
                    "payout_id": operation.payout_id,
                    "provider_effective_at": _utc_iso(operation.provider_effective_at),
                    "provider_occurred_at": _utc_iso(operation.provider_occurred_at),
                }
                for operation in operations
            ],
            "events": {
                "outbox": [
                    {
                        "event_id": event.event_id,
                        "type": event.event_type,
                        "operation_id": event.operation_id,
                        "published": event.published_at is not None,
                        "attempt_count": event.attempt_count,
                        "created_at": _utc_iso(event.created_at),
                    }
                    for event in outbox
                ],
                "http_attempts": [
                    {
                        "operation_id": attempt.operation_id,
                        "channel": attempt.channel,
                        "attempt_no": attempt.attempt_no,
                        "outcome": attempt.outcome,
                        "http_status": attempt.http_status,
                        "created_at": _utc_iso(attempt.created_at),
                    }
                    for attempt in attempts
                ],
                "callback_receipts": [
                    {
                        "event_id": receipt.event_id,
                        "delivery_id": receipt.delivery_id,
                        "operation_id": receipt.operation_id,
                        "result": receipt.result,
                        "created_at": _utc_iso(receipt.created_at),
                    }
                    for receipt in receipts
                ],
            },
            "journals": posted_journals,
            "statements": [
                {
                    "statement_id": statement.id,
                    "statement_identifier": statement.statement_identifier,
                    "revision": statement.revision,
                    "source": statement.source,
                    "opening_balance_minor": statement.opening_balance_minor,
                    "closing_balance_minor": statement.closing_balance_minor,
                    "checksum": statement.checksum,
                    "period_start": _utc_iso(statement.period_start),
                    "period_end": _utc_iso(statement.period_end),
                    "lines": [
                        {
                            "line_id": line.line_id,
                            "operation_reference": line.operation_reference,
                            "kind": line.kind,
                            "amount_minor": line.amount_minor,
                            "currency": line.currency,
                            "effective_at": _utc_iso(line.effective_at),
                        }
                        for line in statement_lines
                        if line.statement_version_id == statement.id
                    ],
                }
                for statement in statements
            ],
            "reconciliation_runs": [
                {
                    "run_id": item.id,
                    "statement_id": item.statement_version_id,
                    "status": item.status,
                    "difference_minor": item.difference_minor,
                    "open_material_exceptions": item.open_material_exceptions,
                }
                for item in reconciliation_runs
            ],
            "steps": [
                {
                    "number": step.number,
                    "key": step.key,
                    "status": step.status,
                    "checks": step.checks,
                    "events": step.events,
                    "evidence": step.evidence,
                }
                for step in step_rows
            ],
            "sanitization": {
                "credentials_included": False,
                "session_tokens_included": False,
                "api_keys_included": False,
                "idempotency_keys_included": False,
                "processor_admin_token_included": False,
                "callback_signatures_included": False,
            },
        }
    # Provider-side operation and callback facts are fetched independently over the inspector.
    with httpx.Client(timeout=5) as client:
        bundle["processor_inspector"] = _provider_operations(client, settings, run.merchant_id)
    return bundle


def run_demo_via_api(settings: Settings, credentials_path: str) -> dict[str, Any]:
    """Run the walkthrough as two independently logged-in users through the public API."""
    try:
        with open(credentials_path, encoding="utf-8") as stream:
            credential_bundle = json.load(stream)
        users = credential_bundle.get("users", {})
        operator_password = users["willow-operator"]["password"]
        reviewer_password = users["willow-reviewer"]["password"]
    except (OSError, ValueError, KeyError, TypeError):
        return {
            "scenario": SCENARIO,
            "status": "failed",
            "error": "Seeded operator and reviewer credentials are unavailable.",
        }
    base_url = f"http://127.0.0.1:{settings.api_port}"
    timeout = httpx.Timeout(10, connect=2)
    with (
        httpx.Client(base_url=base_url, timeout=timeout) as operator,
        httpx.Client(base_url=base_url, timeout=timeout) as reviewer,
    ):
        operator_login = operator.post(
            "/v1/auth/login",
            json={"username": "willow-operator", "password": operator_password},
        )
        reviewer_login = reviewer.post(
            "/v1/auth/login",
            json={"username": "willow-reviewer", "password": reviewer_password},
        )
        if operator_login.status_code != 200 or reviewer_login.status_code != 200:
            return {
                "scenario": SCENARIO,
                "status": "failed",
                "error": "The operator and reviewer could not sign in.",
            }
        operator_csrf = operator_login.json()["csrf_token"]
        reviewer_csrf = reviewer_login.json()["csrf_token"]
        created = operator.post(
            "/v1/demo/runs",
            json={"scenario": SCENARIO},
            headers={"X-CSRF-Token": operator_csrf},
        )
        if created.status_code != 201:
            return {
                "scenario": SCENARIO,
                "status": "failed",
                "error": "The demo run could not be created through the API.",
            }
        run_id = created.json()["id"]
        factory = None
        engine = None
        try:
            from ledgerflow.persistence.db import make_engine, make_session_factory

            engine = make_engine(settings)
            factory = make_session_factory(engine)
            while True:
                current_response = operator.get(f"/v1/demo/runs/{run_id}")
                if current_response.status_code != 200:
                    raise DemoError("The demo run could not be read after creation")
                current = current_response.json()
                if current["status"] in {"passed", "failed"}:
                    break
                action = current.get("next_action")
                if action is None:
                    raise DemoError("The demo run has no available next action")
                action_client = operator if action["required_role"] == "operator" else reviewer
                csrf = operator_csrf if action["required_role"] == "operator" else reviewer_csrf
                caller_view_response = action_client.get(f"/v1/demo/runs/{run_id}")
                if caller_view_response.status_code != 200:
                    raise DemoError("The assigned operator or reviewer could not read the run")
                caller_view = caller_view_response.json()
                action = caller_view.get("next_action")
                if action is None:
                    current = caller_view
                    continue
                if action["can_act"]:
                    advanced = action_client.post(
                        f"/v1/demo/runs/{run_id}/advance",
                        headers={"X-CSRF-Token": csrf},
                    )
                    if advanced.status_code not in {200, 202}:
                        raise DemoError("The signed-in user could not advance the next demo action")
                elif current["steps"][action["step"] - 1]["status"] != "running":
                    raise DemoError(
                        str(action.get("blocked_reason") or "The next demo action is blocked")
                    )
                wait_demo_step(factory, settings, run_id, int(action["step"]))
            flattened = [check for step in current["steps"] for check in step["checks"]]
            report = {
                "scenario": current["scenario"],
                "status": current["status"],
                "run_id": current["id"],
                "merchant_id": current["merchant_id"],
                "steps": current["steps"],
                "checks": flattened,
                "evidence_url": f"/v1/demo/runs/{run_id}/evidence",
            }
            report["ok"] = current["status"] == "passed" and all(check["ok"] for check in flattened)
            return report
        except (httpx.HTTPError, DemoError, TimeoutError, KeyError, TypeError) as exc:
            failure_report: dict[str, Any] = {
                "scenario": SCENARIO,
                "status": "failed",
                "run_id": run_id,
                "error": _sentence(str(exc).replace("_", " ")),
            }
            if factory is not None:
                response = operator.get(f"/v1/demo/runs/{run_id}")
                if response.status_code == 200:
                    failed_run = response.json()
                    checks = [check for step in failed_run["steps"] for check in step["checks"]]
                    failure_report.update(
                        {
                            "status": failed_run["status"],
                            "merchant_id": failed_run["merchant_id"],
                            "steps": failed_run["steps"],
                            "checks": checks,
                            "evidence_url": f"/v1/demo/runs/{run_id}/evidence",
                        }
                    )
            failure_report["ok"] = False
            return failure_report
        finally:
            if engine is not None:
                engine.dispose()
