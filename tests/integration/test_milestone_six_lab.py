"""Named Milestone 6 scenarios shared by the CLI and pytest."""

from __future__ import annotations

import json
import select as socket_select
import socket
import subprocess
import sys
import threading
from concurrent.futures import ThreadPoolExecutor
from typing import Any

import httpx
import pytest
from sqlalchemy import func, select

from ledgerflow.domain.financial import (
    account_balance,
    active_reserved,
    request_payout,
    request_refund,
)
from ledgerflow.domain.payments import DomainConflict
from ledgerflow.persistence.models import (
    AuditEvent,
    DeadLetter,
    InboxEvent,
    Journal,
    Operation,
    OutboxEvent,
    Payment,
    ReconciliationException,
    ReconciliationRun,
    StatementVersion,
)

pytestmark = pytest.mark.integration


def _evidence(request, values: dict[str, Any]) -> None:
    request.node.user_properties.append(("lab_evidence", json.dumps(values, sort_keys=True)))


def _verify(live, request, evidence: dict[str, Any]) -> None:
    env = live.env.copy()
    env["LEDGERFLOW_DB_NAME"] = live.db["database"]
    env["PROCESSOR_DB_NAME"] = live.processor_db
    env["RABBITMQ_QUEUE_PREFIX"] = live.prefix
    result = subprocess.run(
        [
            sys.executable,
            "-m",
            "ledgerflow.cli.main",
            "verify",
            "--merchant",
            live.merchant_id,
            "--json",
        ],
        cwd=live.root,
        env=env,
        check=False,
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert result.returncode == 0, result.stderr[-1000:]
    report = json.loads(result.stdout)
    assert report["ok"] is True
    evidence["verify"] = {"ok": True, "checks": len(report["checks"])}
    _evidence(request, evidence)


def _wait_background(live, component: str):
    process = live.start([sys.executable, "-m", "ledgerflow.cli.main", component])
    heartbeat_dir = live.heartbeat_dirs[-1]
    heartbeat = heartbeat_dir / f"ledgerflow-{component}.heartbeat.json"
    from tests.integration.test_milestone_two_failure_lab import _wait_until

    _wait_until(lambda: heartbeat.exists(), timeout=15, description=f"{component} heartbeat")
    env = live.env.copy()
    env["LEDGERFLOW_HEARTBEAT_DIR"] = str(heartbeat_dir)
    health = subprocess.run(
        [sys.executable, "-m", "ledgerflow.cli.main", "health", component],
        cwd=live.root,
        env=env,
        check=False,
        capture_output=True,
        text=True,
        timeout=10,
    )
    assert health.returncode == 0, health.stdout + health.stderr
    return process


def _scenario_counts(live, operation_id: str) -> dict[str, int]:
    with live.db["factory"]() as session:
        return {
            "journals": int(
                session.scalar(
                    select(func.count())
                    .select_from(Journal)
                    .where(Journal.operation_id == operation_id)
                )
                or 0
            ),
            "outbox": int(
                session.scalar(
                    select(func.count())
                    .select_from(OutboxEvent)
                    .where(OutboxEvent.operation_id == operation_id)
                )
                or 0
            ),
        }


def _outbox_published(live, operation_id: str) -> bool:
    with live.db["factory"]() as session:
        published_at = session.scalar(
            select(OutboxEvent.published_at).where(OutboxEvent.operation_id == operation_id)
        )
        return published_at is not None


class _RabbitFaultProxy:
    """Private loopback TCP proxy that closes broker sessions until opened."""

    def __init__(self, upstream_host: str, upstream_port: int):
        self.upstream_host = upstream_host
        self.upstream_port = upstream_port
        self.active = False
        self.stopping = threading.Event()
        self.server = socket.socket()
        self.server.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self.server.bind(("127.0.0.1", 0))
        self.server.listen()
        self.server.settimeout(0.2)
        self.port = int(self.server.getsockname()[1])
        self.accept_thread = threading.Thread(target=self._accept, daemon=True)
        self.handlers: list[threading.Thread] = []

    def __enter__(self):
        self.accept_thread.start()
        return self

    def _accept(self) -> None:
        while not self.stopping.is_set():
            try:
                client, _ = self.server.accept()
            except TimeoutError:
                continue
            except OSError:
                return
            handler = threading.Thread(target=self._handle, args=(client,), daemon=True)
            self.handlers.append(handler)
            handler.start()

    def _handle(self, client: socket.socket) -> None:
        upstream: socket.socket | None = None
        try:
            if not self.active:
                return
            upstream = socket.create_connection((self.upstream_host, self.upstream_port), timeout=3)
            client.setblocking(False)
            upstream.setblocking(False)
            peers = (client, upstream)
            while not self.stopping.is_set():
                readable, _, _ = socket_select.select(peers, [], [], 0.2)
                for source in readable:
                    data = source.recv(65536)
                    if not data:
                        return
                    target = upstream if source is client else client
                    target.sendall(data)
        except (OSError, TimeoutError, ValueError):
            return
        finally:
            client.close()
            if upstream is not None:
                upstream.close()

    def __exit__(self, exc_type, exc, traceback) -> None:
        del exc_type, exc, traceback
        self.stopping.set()
        self.server.close()
        self.accept_thread.join(timeout=2)
        for handler in self.handlers:
            handler.join(timeout=1)


def _post_payment(live, key: str, order: str) -> httpx.Response:
    with httpx.Client(base_url=f"http://127.0.0.1:{live.api_port}", timeout=4) as client:
        return client.post(
            f"/v1/merchants/{live.merchant_id}/payments",
            headers={**live.api_headers, "Idempotency-Key": key},
            json={
                "order_reference": order,
                "amount_minor": 12500,
                "currency": "GBP",
                "payment_method": "sim_success",
            },
        )


def test_lab_api_disconnect_after_commit_returns_original_operation(live_processor, request):
    live = live_processor
    from tests.integration.test_milestone_two_failure_lab import _wait_until

    _wait_background(live, "relay")
    _wait_background(live, "worker")
    _wait_background(live, "scheduler")
    api = live.start_api(wait=False, LEDGERFLOW_CRASH_POINT="after_payment_commit_before_response")
    client = httpx.Client(base_url=f"http://127.0.0.1:{live.api_port}", timeout=1)

    def api_ready() -> bool:
        if api.poll() is not None:
            raise AssertionError(f"faulting API exited before the request: {api.returncode}")
        try:
            return client.get("/health/ready").status_code == 200
        except httpx.HTTPError:
            return False

    try:
        _wait_until(
            api_ready,
            timeout=15,
            description="faulting API readiness",
        )
        try:
            _post_payment(live, "lab-api-disconnect-wb1042", "LAB-API-DISCONNECT")
        except httpx.HTTPError:
            pass
        else:
            raise AssertionError("the API response unexpectedly reached the caller")
    finally:
        client.close()
    assert api.wait(timeout=15) == 91
    live.start_api()
    retry = _post_payment(live, "lab-api-disconnect-wb1042", "LAB-API-DISCONNECT")
    assert retry.status_code == 202, retry.text
    retry_again = _post_payment(live, "lab-api-disconnect-wb1042", "LAB-API-DISCONNECT")
    assert retry_again.status_code == 202 and retry_again.json() == retry.json()
    from tests.integration.test_milestone_two_failure_lab import _wait_status

    _wait_status(live, retry.json()["operation_id"], "succeeded")
    with live.db["factory"]() as session:
        assert session.scalar(select(func.count()).select_from(Payment)) == 1
        assert session.scalar(select(func.count()).select_from(Operation)) == 1
    counts = _scenario_counts(live, retry.json()["operation_id"])
    assert counts["journals"] == 1 and counts["outbox"] >= 2
    with live.db["factory"]() as session:
        capture_events = session.scalar(
            select(func.count())
            .select_from(OutboxEvent)
            .where(
                OutboxEvent.operation_id == retry.json()["operation_id"],
                OutboxEvent.event_type == "payment.capture.requested",
            )
        )
    assert capture_events == 1
    _verify(
        live,
        request,
        {
            "retry_response": retry.json(),
            "matching_retry_replay": retry_again.json() == retry.json(),
            "command_count": 1,
            "outbox_count": counts["outbox"],
            "logical_capture_events": capture_events,
            "journal_count": counts["journals"],
        },
    )


def test_lab_broker_down_during_submission_publishes_after_recovery(live_processor, request):
    live = live_processor
    from tests.integration.test_milestone_two_failure_lab import _wait_status, _wait_until

    with _RabbitFaultProxy(live.settings.rabbitmq_host, live.settings.rabbitmq_port) as proxy:
        overrides = {"RABBITMQ_HOST": "127.0.0.1", "RABBITMQ_PORT": str(proxy.port)}
        relay = live.start_relay(**overrides)
        _wait_background(live, "worker")
        _wait_background(live, "scheduler")
        live.start_api()
        response = _post_payment(live, "lab-broker-down-wb1042", "LAB-BROKER-DOWN")
        assert response.status_code == 202, response.text
        operation_id = response.json()["operation_id"]
        with live.db["factory"]() as session:
            row = session.scalar(
                select(OutboxEvent).where(OutboxEvent.operation_id == operation_id)
            )
            assert row is not None and row.published_at is None
            assert row.attempt_count == 0
        proxy.active = True
        _wait_until(
            lambda: _outbox_published(live, operation_id),
            timeout=35,
            description="outbox publication after proxy recovery",
        )
        _wait_status(live, operation_id, "succeeded", timeout=45)
        with live.db["factory"]() as session:
            published = session.scalar(
                select(OutboxEvent.published_at).where(OutboxEvent.operation_id == operation_id)
            )
            assert published is not None
            assert session.scalar(select(func.count()).select_from(Journal)) == 1
        evidence = {
            "accepted_command": True,
            "outbox_before_recovery": "unpublished",
            "outbox_after_recovery": "published",
            "relay_alive": relay.poll() is None,
        }
    _verify(live, request, evidence)


def test_lab_relay_killed_after_confirm_yields_one_operation(live_processor, request):
    from tests.integration.test_milestone_two_failure_lab import (
        test_b_relay_crash_after_publish_redelivers_one_logical_message,
    )

    live = live_processor
    _wait_background(live, "scheduler")
    live.start_api()
    test_b_relay_crash_after_publish_redelivers_one_logical_message(live)
    with live.db["factory"]() as session:
        operation = session.scalar(
            select(Operation)
            .join(Payment, Operation.payment_id == Payment.id)
            .where(Payment.order_reference == "FAIL-B")
        )
        assert operation is not None
        journals = session.scalar(
            select(func.count()).select_from(Journal).where(Journal.operation_id == operation.id)
        )
        inbox = session.scalar(
            select(InboxEvent)
            .join(OutboxEvent, InboxEvent.event_id == OutboxEvent.event_id)
            .where(OutboxEvent.operation_id == operation.id)
        )
    assert journals == 1 and inbox is not None and inbox.attempt_count == 2
    _verify(
        live,
        request,
        {
            "process_exit_code": 91,
            "provider_operations": 1,
            "journals": journals,
            "inbox_attempts": inbox.attempt_count,
        },
    )


def test_lab_worker_killed_after_capture_converges_to_one_journal(live_processor, request):
    from tests.integration.test_milestone_two_failure_lab import (
        test_a_worker_crash_after_provider_acceptance_recovers_one_capture_and_journal,
    )

    live = live_processor
    _wait_background(live, "scheduler")
    live.start_api()
    test_a_worker_crash_after_provider_acceptance_recovers_one_capture_and_journal(live)
    with live.db["factory"]() as session:
        operation = session.scalar(select(Operation).where(Operation.payment_id.is_not(None)))
        assert operation is not None
        journal_count = session.scalar(
            select(func.count()).select_from(Journal).where(Journal.operation_id == operation.id)
        )
    assert journal_count == 1
    _verify(
        live,
        request,
        {
            "process_exit_code": 91,
            "provider_operations": 1,
            "journals": journal_count,
        },
    )


def test_lab_delayed_and_duplicate_callbacks_never_regress(live_processor, request):
    from tests.integration.test_milestone_two_failure_lab import (
        _count_receipts,
        _operation,
        _relay_once,
        _stop_process,
        _submit,
        _wait_status,
        _wait_until,
    )

    live = live_processor
    live.set_fault("duplicate_callback", params={"copies": 2})
    live.set_fault("delay_response", params={"delay_ms": 100})
    relay = _wait_background(live, "relay")
    _wait_background(live, "worker")
    _wait_background(live, "scheduler")
    live.start_api()
    duplicate_operation_id = _submit(live, "LAB-CALLBACK-DUPLICATE")
    _wait_status(live, duplicate_operation_id, "succeeded")
    _wait_until(
        lambda: _count_receipts(live, duplicate_operation_id) == 2,
        timeout=30,
        description="two duplicate callback deliveries",
    )
    _stop_process(relay)
    live.set_fault("stale_processing_after_final")
    stale_operation_id = _submit(live, "LAB-CALLBACK-STALE")
    assert _relay_once(live) >= 1
    _wait_status(live, stale_operation_id, "succeeded")
    _wait_until(
        lambda: _count_receipts(live, stale_operation_id) == 2,
        timeout=30,
        description="final and stale callback receipts",
    )
    with live.db["factory"]() as session:
        operations = session.scalars(select(Operation)).all()
        journals = int(session.scalar(select(func.count()).select_from(Journal)) or 0)
    receipt_count = sum(_count_receipts(live, operation.id) for operation in operations)
    assert operations and all(operation.status == "succeeded" for operation in operations)
    assert journals == len(operations)
    stale_operation = _operation(live, stale_operation_id)
    assert stale_operation is not None and stale_operation.status == "succeeded"
    assert _count_receipts(live, stale_operation_id) == 2
    _verify(
        live,
        request,
        {
            "operation_status": [operation.status for operation in operations],
            "callback_deliveries": receipt_count,
            "journal_count": journals,
        },
    )


def test_lab_two_refunds_and_payout_never_overspend(live_processor, request):
    live = live_processor
    from tests.integration.test_milestone_two_failure_lab import _submit, _wait_status

    _wait_background(live, "relay")
    _wait_background(live, "worker")
    _wait_background(live, "scheduler")
    live.start_api()
    operation_id = _submit(live, "LAB-RESERVATION-RACE")
    _wait_status(live, operation_id, "succeeded")
    with live.db["factory"]() as session:
        payment_id = session.scalar(
            select(Operation.payment_id).where(Operation.id == operation_id)
        )
    assert payment_id

    def request_refund_once(index: int) -> tuple[str, str | None]:
        try:
            with live.db["factory"].begin() as session:
                result = request_refund(
                    session,
                    merchant_id=live.merchant_id,
                    payment_id=payment_id,
                    amount_minor=7000,
                    idempotency_key=f"lab-race-refund-{index}",
                    correlation_id=f"cor_lab_refund_{index}",
                    actor_id=None,
                )
                return "accepted", str(result["refund_id"])
        except DomainConflict as exc:
            return exc.code, None

    def request_payout_once() -> tuple[str, str | None]:
        try:
            with live.db["factory"].begin() as session:
                result = request_payout(
                    session,
                    merchant_id=live.merchant_id,
                    amount_minor=6000,
                    idempotency_key="lab-race-payout",
                    correlation_id="cor_lab_payout",
                    actor_id=None,
                    key_id=None,
                )
                return "accepted", str(result["payout_id"])
        except DomainConflict as exc:
            return exc.code, None

    with ThreadPoolExecutor(max_workers=3) as pool:
        futures = [pool.submit(request_refund_once, 1), pool.submit(request_refund_once, 2)]
        futures.append(pool.submit(request_payout_once))
        results = [future.result(timeout=20) for future in futures]
    accepted = sum(status == "accepted" for status, _ in results)
    with live.db["factory"]() as session:
        available = account_balance(
            session, live.merchant_id, "merchant_payable"
        ) - active_reserved(session, live.merchant_id)
        active_holds = active_reserved(session, live.merchant_id)
        overspend = int(available < 0 or active_holds > 12250)
        journal_count = int(session.scalar(select(func.count()).select_from(Journal)) or 0)
    assert accepted == 1
    assert available >= 0 and active_holds <= 12250 and overspend == 0
    _verify(
        live,
        request,
        {
            "accepted_reservations": accepted,
            "available_minor": available,
            "active_reserved_minor": active_holds,
            "overspend_count": overspend,
            "journals": journal_count,
        },
    )


def test_lab_poison_message_then_redrive_posts_nothing_twice(live_processor, request):
    from tests.integration.test_milestone_two_failure_lab import (
        test_l_poison_retries_are_bounded_dead_letter_is_sanitised_and_redrive_is_noop,
    )

    live = live_processor
    _wait_background(live, "scheduler")
    live.start_api()
    test_l_poison_retries_are_bounded_dead_letter_is_sanitised_and_redrive_is_noop(live)
    with live.db["factory"]() as session:
        dead_letters = int(session.scalar(select(func.count()).select_from(DeadLetter)) or 0)
        audits = int(
            session.scalar(
                select(func.count())
                .select_from(AuditEvent)
                .where(AuditEvent.action == "dead_letter.redriven")
            )
            or 0
        )
        journals = int(session.scalar(select(func.count()).select_from(Journal)) or 0)
        operation = session.scalar(select(Operation))
        inbox = session.scalar(select(InboxEvent))
    assert dead_letters == 1 and audits == 1 and journals == 0
    assert operation is not None and operation.status == "unknown"
    assert inbox is not None and inbox.attempt_count == 2
    _verify(
        live,
        request,
        {
            "attempt_count": inbox.attempt_count,
            "dead_letter_count": dead_letters,
            "redrive_audits": audits,
            "journals": journals,
            "operation_status": operation.status,
        },
    )


def test_lab_corrupted_statement_then_correction_keeps_journals(live_processor, request):
    from tests.integration.test_reconciliation_required import (
        test_demo_discrepancy_plus_100_then_corrected_and_resolved,
    )

    live = live_processor
    _wait_background(live, "relay")
    _wait_background(live, "worker")
    _wait_background(live, "scheduler")
    live.start_api()
    test_demo_discrepancy_plus_100_then_corrected_and_resolved(live.db)
    with live.db["factory"]() as session:
        versions = session.scalars(
            select(StatementVersion).order_by(StatementVersion.revision)
        ).all()
        runs = session.scalars(
            select(ReconciliationRun).order_by(ReconciliationRun.created_at)
        ).all()
        exception_rows = session.scalars(select(ReconciliationException)).all()
        journals = int(session.scalar(select(func.count()).select_from(Journal)) or 0)
    assert len(versions) == 3 and [row.revision for row in versions] == [1, 2, 3]
    assert any(run.difference_minor == 100 for run in runs)
    assert runs[-1].status == "clean" and runs[-1].difference_minor == 0
    assert len(exception_rows) == 1 and exception_rows[0].status == "resolved"
    assert journals == 3
    _verify(
        live,
        request,
        {
            "statement_revisions": [row.revision for row in versions],
            "exception_difference_minor": next(
                run.difference_minor for run in runs if run.difference_minor == 100
            ),
            "journal_delta": 0,
            "journal_count": journals,
            "final_run_status": runs[-1].status,
        },
    )
