import hashlib
import hmac
import json
import os
import socket
import subprocess
import sys
import time
from pathlib import Path
from threading import Event
from uuid import uuid4

import httpx
import psycopg
import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient
from sqlalchemy import func, select

from ledgerflow.api.app import create_app
from ledgerflow.api.callbacks import _handle_callback
from ledgerflow.auth.users import password_hash
from ledgerflow.config import Settings, get_settings
from ledgerflow.domain.payments import submit_payment
from ledgerflow.messaging.broker import (
    RETRY_LEVELS,
    activity_queue,
    dead_exchange,
    events_exchange,
    resource_name,
    retry_exchange,
    retry_queue,
    work_queue,
)
from ledgerflow.messaging.broker import connection as broker_connection
from ledgerflow.persistence.models import (
    AuditEvent,
    CallbackReceipt,
    DeadLetter,
    DeliveryAttempt,
    Investigation,
    Journal,
    Membership,
    Operation,
    OutboxEvent,
    User,
)


def _callback(
    db,
    merchant_id: str,
    operation: Operation,
    *,
    event_id: str,
    delivery_id: str,
    kind: str,
    status: str,
    amount: int | None = None,
):
    body = {
        "schema_version": 1,
        "event_id": event_id,
        "type": f"operation.{status}",
        "merchant_id": merchant_id,
        "operation_reference": operation.provider_reference,
        "kind": kind,
        "amount_minor": operation.amount_minor if amount is None else amount,
        "currency": operation.currency,
        "provider_operation_id": "po_test_1",
        "failure_code": "declined" if status == "failed" else None,
        "effective_at": "2026-01-15T09:00:00Z",
        "occurred_at": "2026-01-15T09:00:00Z",
    }
    raw = json.dumps(body, separators=(",", ":")).encode()
    timestamp = str(int(time.time()))
    signature = hmac.new(
        db["settings"].callback_signing_secret.get_secret_value().encode(),
        timestamp.encode() + b"." + raw,
        hashlib.sha256,
    ).hexdigest()
    return TestClient(create_app(db["settings"], db["factory"])).post(
        "/internal/processor/callbacks",
        content=raw,
        headers={
            "X-Sim-Timestamp": timestamp,
            "X-Sim-Delivery-Id": delivery_id,
            "X-Sim-Signature": f"v1={signature}",
        },
    )


def test_signed_success_duplicate_and_stale_callback_converge_once(db):
    with db["factory"].begin() as session:
        _, result = submit_payment(
            session,
            merchant_id=db["merchant"],
            idempotency_key="callback-test",
            order_reference="CALLBACK-1",
            amount_minor=12500,
            currency="GBP",
            payment_method="sim_success",
            correlation_id="cor_callback_test",
        )
        operation = session.scalar(select(Operation).where(Operation.id == result["operation_id"]))
        assert operation is not None
        operation_id = operation.id
    with db["factory"]() as session:
        operation = session.get(Operation, operation_id)
        assert operation is not None
        operation_copy = operation
    success = _callback(
        db,
        db["merchant"],
        operation_copy,
        event_id="evt_success_callback",
        delivery_id="delivery_success_1",
        kind="capture",
        status="succeeded",
    )
    duplicate = _callback(
        db,
        db["merchant"],
        operation_copy,
        event_id="evt_success_callback",
        delivery_id="delivery_success_2",
        kind="capture",
        status="succeeded",
    )
    stale = _callback(
        db,
        db["merchant"],
        operation_copy,
        event_id="evt_stale_processing",
        delivery_id="delivery_processing_1",
        kind="capture",
        status="processing",
    )
    assert [success.status_code, duplicate.status_code, stale.status_code] == [202, 202, 202]
    with db["factory"]() as session:
        assert session.get(Operation, operation_id).status == "succeeded"
        assert (
            session.scalar(
                select(func.count())
                .select_from(Journal)
                .where(Journal.operation_id == operation_id)
            )
            == 1
        )
        assert (
            session.scalar(
                select(func.count())
                .select_from(CallbackReceipt)
                .where(CallbackReceipt.operation_id == operation_id)
            )
            == 3
        )
        assert (
            session.scalar(
                select(func.count())
                .select_from(DeliveryAttempt)
                .where(DeliveryAttempt.operation_id == operation_id)
            )
            == 3
        )
        assert (
            session.scalar(
                select(func.count())
                .select_from(OutboxEvent)
                .where(OutboxEvent.operation_id == operation_id)
            )
            == 2
        )
        assert (
            session.scalar(
                select(func.count())
                .select_from(AuditEvent)
                .where(
                    AuditEvent.action == "operation.succeeded",
                    AuditEvent.object_id == operation_id,
                )
            )
            == 1
        )


def test_bad_signature_expired_and_mismatched_callback_are_rejected_and_recorded(db):
    with db["factory"].begin() as session:
        _, result = submit_payment(
            session,
            merchant_id=db["merchant"],
            idempotency_key="callback-reject-test",
            order_reference="CALLBACK-2",
            amount_minor=2100,
            currency="GBP",
            payment_method="sim_success",
            correlation_id="cor_callback_test",
        )
        operation_id = result["operation_id"]
    with db["factory"]() as session:
        operation = session.get(Operation, operation_id)
        assert operation is not None
        operation_copy = operation
    mismatch = _callback(
        db,
        db["merchant"],
        operation_copy,
        event_id="evt_mismatch_callback",
        delivery_id="delivery_mismatch_1",
        kind="capture",
        status="succeeded",
        amount=2101,
    )
    assert mismatch.status_code == 422
    with TestClient(create_app(db["settings"], db["factory"])) as client:
        expired_time = str(int(time.time()) - 400)
        expired_body = b"{}"
        expired_signature = hmac.new(
            db["settings"].callback_signing_secret.get_secret_value().encode(),
            expired_time.encode() + b"." + expired_body,
            hashlib.sha256,
        ).hexdigest()
        expired = client.post(
            "/internal/processor/callbacks",
            content=expired_body,
            headers={
                "X-Sim-Timestamp": expired_time,
                "X-Sim-Delivery-Id": "delivery_expired_1",
                "X-Sim-Signature": f"v1={expired_signature}",
            },
        )
        bad = client.post(
            "/internal/processor/callbacks",
            content=expired_body,
            headers={
                "X-Sim-Timestamp": str(int(time.time())),
                "X-Sim-Delivery-Id": "delivery_bad_signature_1",
                "X-Sim-Signature": "v1=bad",
            },
        )
    assert expired.status_code == 401
    assert bad.status_code == 401
    for signature in ("v1=é", "a" * 64):
        with db["factory"]() as session, pytest.raises(HTTPException) as error:
            _handle_callback(
                b"{}",
                str(int(time.time())),
                "delivery_invalid_header",
                signature,
                "cor_callback_test",
                session,
                db["settings"],
            )
        assert error.value.status_code == 401
    with db["factory"]() as session:
        assert session.get(Operation, operation_id).status == "accepted"
        assert (
            session.scalar(
                select(func.count())
                .select_from(Journal)
                .where(Journal.operation_id == operation_id)
            )
            == 0
        )
        assert (
            session.scalar(
                select(func.count())
                .select_from(CallbackReceipt)
                .where(CallbackReceipt.operation_id == operation_id)
            )
            == 1
        )
        assert (
            session.scalar(
                select(func.count())
                .select_from(Investigation)
                .where(
                    Investigation.operation_id == operation_id,
                    Investigation.reason == "provider_identity_mismatch",
                )
            )
            == 1
        )


def test_dead_letter_redrive_queues_original_operation_and_terminal_is_noop(db):
    with db["factory"].begin() as session:
        operator = User(
            id="usr_dlq_operator",
            username="dlq-operator",
            password_hash=password_hash("test-password-1"),
        )
        session.add(operator)
        session.flush()
        session.add(
            Membership(
                id="mem_dlq_operator",
                user_id=operator.id,
                merchant_id=db["merchant"],
                organisation_id=db["org"],
                role="operator",
            )
        )
    with db["factory"].begin() as session:
        _, result = submit_payment(
            session,
            merchant_id=db["merchant"],
            idempotency_key="dead-letter-test",
            order_reference="DLQ-1",
            amount_minor=3000,
            currency="GBP",
            payment_method="sim_success",
            correlation_id="cor_dead_letter_test",
        )
        operation_id = result["operation_id"]
        operation = session.get(Operation, operation_id)
        assert operation is not None
        dead_id = "dlq_test_redrive"
        session.add(
            DeadLetter(
                id=dead_id,
                event_id="evt_dead_letter_original",
                operation_id=operation_id,
                merchant_id=operation.merchant_id,
                organisation_id=operation.organisation_id,
                reason="provider_rejected_request",
                envelope={"payload": "redacted"},
            )
        )
    with TestClient(create_app(db["settings"], db["factory"])) as client:
        login = client.post(
            "/v1/auth/login",
            json={"username": "dlq-operator", "password": "test-password-1"},
        )
        assert login.status_code == 200
        headers = {"X-CSRF-Token": login.json()["csrf_token"]}
        base = f"/v1/merchants/{db['merchant']}"
        listed = client.get(f"{base}/dead-letters")
        replayed = client.post(
            f"{base}/dead-letters/{dead_id}/redrive",
            headers=headers,
            json={"reason": "Checked the original event before retrying."},
        )
    assert listed.status_code == 200
    assert any(row["id"] == dead_id for row in listed.json()["items"])
    assert replayed.status_code == 200 and replayed.json()["status"] == "queued"
    with db["factory"].begin() as session:
        operation = session.get(Operation, operation_id)
        assert operation is not None
        operation.status = "failed"
    with TestClient(create_app(db["settings"], db["factory"])) as client:
        login = client.post(
            "/v1/auth/login",
            json={"username": "dlq-operator", "password": "test-password-1"},
        )
        terminal = client.post(
            f"/v1/merchants/{db['merchant']}/dead-letters/{dead_id}/redrive",
            headers={"X-CSRF-Token": login.json()["csrf_token"]},
            json={"reason": "The provider result is terminal."},
        )
    assert terminal.status_code == 200 and terminal.json()["status"] == "noop"
    with TestClient(create_app(db["settings"], db["factory"])) as client:
        login = client.post(
            "/v1/auth/login",
            json={"username": "dlq-operator", "password": "test-password-1"},
        )
        repeated = client.post(
            f"/v1/merchants/{db['merchant']}/dead-letters/{dead_id}/redrive",
            headers={"X-CSRF-Token": login.json()["csrf_token"]},
            json={"reason": "The existing redrive is already recorded."},
        )
    assert repeated.status_code == 200 and repeated.json()["status"] == "noop"
    with db["factory"]() as session:
        redrive = session.scalar(
            select(OutboxEvent).where(
                OutboxEvent.operation_id == operation_id,
                OutboxEvent.event_id != "evt_dead_letter_original",
            )
        )
        assert redrive is not None
        assert (
            redrive.payload["payload"]["provider_reference"]
            == session.get(Operation, operation_id).provider_reference
        )
        assert (
            session.scalar(
                select(func.count())
                .select_from(AuditEvent)
                .where(
                    AuditEvent.action == "dead_letter.redriven",
                    AuditEvent.object_id == operation_id,
                )
            )
            == 1
        )


@pytest.mark.slow
def test_j_dropped_response_with_held_callbacks_recovers_one_journal(db, monkeypatch):
    queue_prefix = f"lftest_{uuid4().hex[:8]}."
    monkeypatch.setenv("RABBITMQ_QUEUE_PREFIX", queue_prefix)
    get_settings.cache_clear()
    settings = get_settings()
    processor_db = "lftest_" + uuid4().hex[:10]
    with psycopg.connect(
        host=settings.db_host,
        port=settings.db_port,
        user="postgres",
        password=settings.postgres_password.get_secret_value(),
        dbname="postgres",
        autocommit=True,
    ) as admin:
        admin.execute(f'CREATE DATABASE "{processor_db}" OWNER processor_owner')
    root = Path(__file__).parents[2]
    child_env = os.environ.copy()
    processor_admin_secret = Settings().processor_admin_token
    if processor_admin_secret is None or not processor_admin_secret.get_secret_value():
        raise AssertionError("the processor admin test token is unavailable")
    child_env["PROCESSOR_ADMIN_TOKEN"] = processor_admin_secret.get_secret_value()
    child_env["PROCESSOR_DB_NAME"] = processor_db
    child_env["PROCESSOR_ADMIN_ENABLED"] = "true"
    child_env["PROCESSOR_PORT"] = "0"
    port_socket = socket.socket()
    port_socket.bind(("127.0.0.1", 0))
    port = port_socket.getsockname()[1]
    port_socket.close()
    child_env["PROCESSOR_PORT"] = str(port)
    child_env["LEDGERFLOW_DB_NAME"] = db["database"]
    child_env["PROCESSOR_BASE_URL"] = f"http://127.0.0.1:{port}"
    child_env["RABBITMQ_QUEUE_PREFIX"] = queue_prefix
    server = None
    worker = None
    relay = None
    old_base = os.environ.get("PROCESSOR_BASE_URL")
    monkeypatch.setenv("PROCESSOR_BASE_URL", f"http://127.0.0.1:{port}")
    get_settings.cache_clear()
    try:
        subprocess.run(
            ["uv", "run", "processor-sim", "migrate"],
            cwd=root,
            env=child_env,
            check=True,
            capture_output=True,
            timeout=30,
        )
        server = subprocess.Popen(
            [
                sys.executable,
                "-m",
                "processor_sim.main",
                "serve",
                "--host",
                "127.0.0.1",
                "--port",
                str(port),
            ],
            cwd=root,
            env=child_env,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        provider = httpx.Client(base_url=f"http://127.0.0.1:{port}", timeout=2)
        deadline = time.monotonic() + 20
        ready = Event()
        while time.monotonic() < deadline:
            try:
                if provider.get("/health/ready").status_code == 200:
                    break
            except httpx.HTTPError:
                pass
            ready.wait(0.1)
        else:
            raise AssertionError("real processor did not become ready before deadline")
        processor_settings = get_settings()
        processor_admin_token = child_env.get("PROCESSOR_ADMIN_TOKEN")
        assert processor_admin_token
        admin_headers = {"Authorization": f"Bearer {processor_admin_token}"}
        api_headers = {
            "Authorization": f"Bearer {processor_settings.processor_api_token.get_secret_value()}"
        }
        merchant_id = db["merchant"]
        provider.post(
            "/admin/faults",
            headers=admin_headers,
            json={"merchant_id": merchant_id, "fault": "hold_callbacks"},
        ).raise_for_status()
        provider.post(
            "/admin/faults",
            headers=admin_headers,
            json={"merchant_id": merchant_id, "fault": "accept_then_drop_response"},
        ).raise_for_status()
        worker = subprocess.Popen(
            [sys.executable, "-m", "ledgerflow.cli.main", "worker"],
            cwd=root,
            env=child_env,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        relay = subprocess.Popen(
            [sys.executable, "-m", "ledgerflow.cli.main", "relay"],
            cwd=root,
            env=child_env,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        with db["factory"].begin() as session:
            _, result = submit_payment(
                session,
                merchant_id=merchant_id,
                idempotency_key="accepted-drop-real-processor",
                order_reference="DROP-REAL-1",
                amount_minor=12500,
                currency="GBP",
                payment_method="sim_success",
                correlation_id="cor_drop_real_processor",
            )
        wait_event = Event()

        def wait_for_status(status: str) -> Operation:
            status_deadline = time.monotonic() + 30
            while time.monotonic() < status_deadline:
                with db["factory"]() as session:
                    operation = session.get(Operation, result["operation_id"])
                    if operation is not None and operation.status == status:
                        return operation
                wait_event.wait(0.05)
            raise AssertionError(f"operation did not reach {status} before deadline")

        unknown = wait_for_status("unknown")
        provider_reference = unknown.provider_reference
        with db["factory"]() as session:
            assert (
                session.scalar(
                    select(func.count())
                    .select_from(Journal)
                    .where(Journal.operation_id == unknown.id)
                )
                == 0
            )
        wait_for_status("succeeded")
        with db["factory"]() as session:
            operation = session.get(Operation, result["operation_id"])
            assert operation is not None and operation.status == "succeeded"
            assert (
                session.scalar(
                    select(func.count())
                    .select_from(Journal)
                    .where(Journal.operation_id == operation.id)
                )
                == 1
            )
            assert (
                session.scalar(
                    select(func.count())
                    .select_from(DeliveryAttempt)
                    .where(
                        DeliveryAttempt.operation_id == operation.id,
                        DeliveryAttempt.channel == "provider_http",
                    )
                )
                == 2
            )
        inspector = provider.get(
            "/inspector/operations", headers=api_headers, params={"merchant_id": merchant_id}
        )
        assert inspector.status_code == 200
        matches = [
            operation
            for operation in inspector.json()["items"]
            if operation["reference"] == provider_reference
        ]
        assert len(matches) == 1 and matches[0]["attempt_count"] == 1
        assert len(matches[0]["callbacks"]) == 1
        assert matches[0]["callbacks"][0]["state"] == "held"
    finally:
        if server is not None:
            server.terminate()
            try:
                server.wait(timeout=5)
            except subprocess.TimeoutExpired:
                server.kill()
                server.wait()
        for process in (worker, relay):
            if process is not None:
                process.terminate()
                try:
                    process.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    process.kill()
                    process.wait()
        if old_base is None:
            os.environ.pop("PROCESSOR_BASE_URL", None)
        else:
            os.environ["PROCESSOR_BASE_URL"] = old_base
        get_settings.cache_clear()
        broker = None
        try:
            broker = broker_connection(settings)
            channel = broker.channel()
            for queue in (
                work_queue(settings),
                activity_queue(settings),
                *(retry_queue(level, settings) for level in RETRY_LEVELS),
                resource_name("ledgerflow.dead.v1", settings),
            ):
                channel.queue_delete(queue)
            for exchange in (
                events_exchange(settings),
                retry_exchange(settings),
                dead_exchange(settings),
            ):
                channel.exchange_delete(exchange)
            channel.close()
        finally:
            if broker is not None and broker.is_open:
                broker.close()
        if not processor_db.startswith("lftest_"):
            raise RuntimeError("refusing to drop a non-test processor database")
        with psycopg.connect(
            host=settings.db_host,
            port=settings.db_port,
            user="postgres",
            password=settings.postgres_password.get_secret_value(),
            dbname="postgres",
            autocommit=True,
        ) as admin:
            admin.execute(
                "SELECT pg_terminate_backend(pid) FROM pg_stat_activity WHERE datname = %s",
                (processor_db,),
            )
            admin.execute(f'DROP DATABASE "{processor_db}"')
