"""Isolated process recovery scenarios for Milestone 2."""

from __future__ import annotations

import hashlib
import hmac
import json
import os
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import time
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path
from threading import Barrier, Event, Thread
from typing import Any
from uuid import uuid4

import httpx
import psycopg
import pytest
from fastapi.testclient import TestClient
from sqlalchemy import func, select

from ledgerflow.api.app import create_app
from ledgerflow.auth.users import password_hash
from ledgerflow.config import Settings, get_settings
from ledgerflow.domain.payments import submit_payment
from ledgerflow.domain.transitions import apply_provider_fact
from ledgerflow.messaging.broker import (
    RETRY_LEVELS,
    activity_queue,
    dead_exchange,
    declare,
    events_exchange,
    resource_name,
    retry_exchange,
    retry_queue,
    work_queue,
)
from ledgerflow.messaging.broker import connection as broker_connection
from ledgerflow.messaging.relay import relay_once
from ledgerflow.persistence.models import (
    AuditEvent,
    CallbackReceipt,
    DeadLetter,
    DeliveryAttempt,
    InboxEvent,
    Investigation,
    Journal,
    Membership,
    Operation,
    OutboxEvent,
    Payment,
    User,
)

pytestmark = pytest.mark.slow


def _port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def _http_ready(client: httpx.Client) -> bool:
    try:
        return client.get("/health/ready").status_code == 200
    except httpx.HTTPError:
        return False


def _wait_until(predicate, *, timeout: float = 30, description: str) -> Any:
    deadline = time.monotonic() + timeout
    event = Event()
    while time.monotonic() < deadline:
        result = predicate()
        if result:
            return result
        event.wait(0.05)
    raise AssertionError(f"{description} was not observed before deadline")


def _stop_process(process: subprocess.Popen | None) -> None:
    if process is None or process.poll() is not None:
        return
    try:
        if os.name == "nt" and hasattr(signal, "CTRL_BREAK_EVENT"):
            process.send_signal(signal.CTRL_BREAK_EVENT)
        else:
            process.terminate()
        process.wait(timeout=5)
    except (OSError, subprocess.TimeoutExpired):
        process.kill()
        process.wait(timeout=5)


@dataclass
class LiveProcessor:
    db: dict[str, Any]
    settings: Any
    processor_db: str
    prefix: str
    env: dict[str, str]
    provider: httpx.Client
    processes: list[subprocess.Popen] = field(default_factory=list)
    api_port: int = field(default_factory=_port)
    heartbeat_dirs: list[Path] = field(default_factory=list)

    @property
    def root(self) -> Path:
        return Path(__file__).parents[2]

    @property
    def merchant_id(self) -> str:
        return str(self.db["merchant"])

    @property
    def admin_headers(self) -> dict[str, str]:
        token = self.env.get("PROCESSOR_ADMIN_TOKEN")
        if not token:
            raise AssertionError("the processor admin test token is unavailable")
        return {"Authorization": "Bearer " + token}

    @property
    def api_headers(self) -> dict[str, str]:
        return {"Authorization": "Bearer " + self.db["key"]}

    def start(self, command: list[str], overrides: dict[str, str] | None = None):
        env = self.env.copy()
        env.pop("LEDGERFLOW_CRASH_POINT", None)
        env.pop("OTEL_EXPORTER_OTLP_ENDPOINT", None)
        heartbeat = Path(tempfile.mkdtemp(prefix="lftest-heartbeat-"))
        self.heartbeat_dirs.append(heartbeat)
        env["LEDGERFLOW_HEARTBEAT_DIR"] = str(heartbeat)
        if overrides:
            env.update(overrides)
        flags = getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0) if os.name == "nt" else 0
        process = subprocess.Popen(
            command,
            cwd=self.root,
            env=env,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            creationflags=flags,
        )
        self.processes.append(process)
        return process

    def start_relay(self, **overrides: str):
        return self.start(
            [sys.executable, "-m", "ledgerflow.cli.main", "relay"],
            dict(overrides),
        )

    def start_worker(self, **overrides: str):
        return self.start(
            [sys.executable, "-m", "ledgerflow.cli.main", "worker"],
            dict(overrides),
        )

    def start_api(self, *, wait: bool = True, **overrides: str):
        api_env = {
            "API_HOST": "127.0.0.1",
            "API_PORT": str(self.api_port),
            "LEDGERFLOW_CALLBACK_URL": (
                f"http://127.0.0.1:{self.api_port}/internal/processor/callbacks"
            ),
        }
        api_env.update(overrides)
        process = self.start(
            [sys.executable, "-m", "ledgerflow.cli.main", "api"],
            api_env,
        )
        if not wait:
            return process
        health = httpx.Client(base_url=f"http://127.0.0.1:{self.api_port}", timeout=1)
        try:
            _wait_until(
                lambda: _http_ready(health),
                timeout=30,
                description="application API readiness",
            )
        finally:
            health.close()
        return process

    def set_fault(self, name: str, *, count: int = 1, params: dict[str, Any] | None = None):
        response = self.provider.post(
            "/admin/faults",
            headers=self.admin_headers,
            json={
                "merchant_id": self.merchant_id,
                "fault": name,
                "count": count,
                "params": params or {},
                "expires_in_seconds": 600,
            },
        )
        assert response.status_code == 201, response.text

    def inspect(self) -> list[dict[str, Any]]:
        response = self.provider.get(
            "/inspector/operations",
            headers={
                "Authorization": ("Bearer " + self.settings.processor_api_token.get_secret_value())
            },
            params={"merchant_id": self.merchant_id},
        )
        assert response.status_code == 200
        return response.json()["items"]

    def provider_counts(self, reference: str) -> dict[str, int]:
        with psycopg.connect(
            host=self.settings.db_host,
            port=self.settings.db_port,
            user="processor_app",
            password=self.settings.processor_db_app_password.get_secret_value(),
            dbname=self.processor_db,
        ) as connection:
            operation = connection.execute(
                "SELECT id FROM operations WHERE reference = %s", (reference,)
            ).fetchone()
            operation_id = operation[0] if operation else None
            attempts = connection.execute(
                "SELECT count(*) FROM operation_attempts WHERE reference = %s", (reference,)
            ).fetchone()[0]
            callbacks = 0
            deliveries = 0
            if operation_id:
                callbacks = connection.execute(
                    "SELECT count(*) FROM callback_events WHERE operation_id = %s", (operation_id,)
                ).fetchone()[0]
                deliveries = connection.execute(
                    "SELECT count(*) FROM callback_deliveries d "
                    "JOIN callback_events e ON e.id = d.event_id WHERE e.operation_id = %s",
                    (operation_id,),
                ).fetchone()[0]
        return {
            "operations": int(operation_id is not None),
            "attempts": int(attempts),
            "callbacks": int(callbacks),
            "deliveries": int(deliveries),
        }

    def cleanup(self) -> None:
        for process in reversed(self.processes):
            _stop_process(process)
        self.provider.close()
        broker = None
        try:
            broker = broker_connection(self.settings)
            channel = broker.channel()
            for queue in (
                work_queue(self.settings),
                activity_queue(self.settings),
                *(retry_queue(level, self.settings) for level in RETRY_LEVELS),
                resource_name("ledgerflow.dead.v1", self.settings),
            ):
                channel.queue_delete(queue)
            for exchange in (
                events_exchange(self.settings),
                retry_exchange(self.settings),
                dead_exchange(self.settings),
            ):
                channel.exchange_delete(exchange)
            channel.close()
        finally:
            if broker is not None and broker.is_open:
                broker.close()
        if not self.processor_db.startswith("lftest_"):
            raise RuntimeError("refusing to drop a non-test processor database")
        with psycopg.connect(
            host=self.settings.db_host,
            port=self.settings.db_port,
            user="postgres",
            password=self.settings.postgres_password.get_secret_value(),
            dbname="postgres",
            autocommit=True,
        ) as connection:
            connection.execute(
                "SELECT pg_terminate_backend(pid) FROM pg_stat_activity WHERE datname = %s",
                (self.processor_db,),
            )
            connection.execute(f'DROP DATABASE "{self.processor_db}"')
        for path in self.heartbeat_dirs:
            shutil.rmtree(path, ignore_errors=True)


@pytest.fixture
def live_processor(db, monkeypatch):
    processor_db = "lftest_" + uuid4().hex[:12]
    prefix = f"lftest_{uuid4().hex[:8]}."
    api_port = _port()
    processor_port = _port()
    with psycopg.connect(
        host=db["settings"].db_host,
        port=db["settings"].db_port,
        user="postgres",
        password=db["settings"].postgres_password.get_secret_value(),
        dbname="postgres",
        autocommit=True,
    ) as connection:
        connection.execute(f'CREATE DATABASE "{processor_db}" OWNER processor_owner')
    env = os.environ.copy()
    env.pop("OTEL_EXPORTER_OTLP_ENDPOINT", None)
    processor_admin_token = Settings().processor_admin_token
    if processor_admin_token is None or not processor_admin_token.get_secret_value():
        raise AssertionError("the processor admin test token is unavailable")
    env.update(
        {
            "PROCESSOR_DB_NAME": processor_db,
            "PROCESSOR_ADMIN_TOKEN": processor_admin_token.get_secret_value(),
            "PROCESSOR_ADMIN_ENABLED": "true",
            "PROCESSOR_HOST": "127.0.0.1",
            "PROCESSOR_PORT": str(processor_port),
            "PROCESSOR_BASE_URL": f"http://127.0.0.1:{processor_port}",
            "LEDGERFLOW_DB_NAME": db["database"],
            "LEDGERFLOW_QUEUE_PREFIX": prefix,
            "RABBITMQ_QUEUE_PREFIX": prefix,
            "LEDGERFLOW_TEST_MODE": "true",
            "LEDGERFLOW_TEST_FAST_RETRY": "true",
            "LEDGERFLOW_CALLBACK_URL": (
                f"http://127.0.0.1:{api_port}/internal/processor/callbacks"
            ),
        }
    )
    monkeypatch.setenv("PROCESSOR_DB_NAME", processor_db)
    monkeypatch.setenv("PROCESSOR_PORT", str(processor_port))
    monkeypatch.setenv("PROCESSOR_BASE_URL", f"http://127.0.0.1:{processor_port}")
    monkeypatch.setenv("LEDGERFLOW_DB_NAME", db["database"])
    monkeypatch.setenv(
        "LEDGERFLOW_CALLBACK_URL",
        f"http://127.0.0.1:{api_port}/internal/processor/callbacks",
    )
    monkeypatch.setenv("LEDGERFLOW_QUEUE_PREFIX", prefix)
    monkeypatch.setenv("RABBITMQ_QUEUE_PREFIX", prefix)
    get_settings.cache_clear()
    settings = get_settings()
    root = Path(__file__).parents[2]
    subprocess.run(
        ["uv", "run", "processor-sim", "migrate"],
        cwd=root,
        env=env,
        check=True,
        capture_output=True,
        timeout=60,
    )
    provider_heartbeat = Path(tempfile.mkdtemp(prefix="lftest-heartbeat-provider-"))
    env["LEDGERFLOW_HEARTBEAT_DIR"] = str(provider_heartbeat)
    provider_process = subprocess.Popen(
        [
            sys.executable,
            "-m",
            "processor_sim.main",
            "serve",
            "--host",
            "127.0.0.1",
            "--port",
            str(processor_port),
        ],
        cwd=root,
        env=env,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        creationflags=getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0) if os.name == "nt" else 0,
    )
    provider = httpx.Client(base_url=f"http://127.0.0.1:{processor_port}", timeout=4)
    live = LiveProcessor(
        db,
        settings,
        processor_db,
        prefix,
        env,
        provider,
        [provider_process],
        api_port,
        [provider_heartbeat],
    )
    try:
        _wait_until(
            lambda: _http_ready(provider),
            timeout=30,
            description="processor readiness",
        )
        yield live
    finally:
        live.cleanup()
        get_settings.cache_clear()


def _submit(live: LiveProcessor, reference: str, method: str = "sim_success") -> str:
    with live.db["factory"].begin() as session:
        _, result = submit_payment(
            session,
            merchant_id=live.merchant_id,
            idempotency_key=f"failure-lab-{reference.lower()}",
            order_reference=reference,
            amount_minor=12500,
            currency="GBP",
            payment_method=method,
            correlation_id="cor_failure_lab",
        )
    return str(result["operation_id"])


def _operation(live: LiveProcessor, operation_id: str) -> Operation | None:
    with live.db["factory"]() as session:
        return session.get(Operation, operation_id)


def _send_callback(
    live: LiveProcessor,
    provider_response: dict[str, Any],
    event_id: str,
    delivery_id: str,
) -> httpx.Response:
    timestamp = str(int(time.time()))
    body = {
        "schema_version": 1,
        "event_id": event_id,
        "type": "operation.succeeded",
        "merchant_id": provider_response["merchant_id"],
        "operation_reference": provider_response["reference"],
        "kind": provider_response["kind"],
        "amount_minor": provider_response["amount_minor"],
        "currency": provider_response["currency"],
        "provider_operation_id": provider_response["provider_operation_id"],
        "failure_code": provider_response["failure_code"],
        "effective_at": provider_response["effective_at"],
        "occurred_at": provider_response["recorded_at"],
    }
    raw = json.dumps(body, separators=(",", ":")).encode()
    digest = hmac.new(
        live.settings.callback_signing_secret.get_secret_value().encode(),
        timestamp.encode() + b"." + raw,
        hashlib.sha256,
    ).hexdigest()
    with httpx.Client(base_url=f"http://127.0.0.1:{live.api_port}", timeout=5) as client:
        return client.post(
            "/internal/processor/callbacks",
            content=raw,
            headers={
                "Content-Type": "application/json",
                "X-Sim-Timestamp": timestamp,
                "X-Sim-Delivery-Id": delivery_id,
                "X-Sim-Signature": f"v1={digest}",
            },
        )


def _wait_status(live: LiveProcessor, operation_id: str, status: str, timeout: float = 40):
    return _wait_until(
        lambda: (
            current
            if (current := _operation(live, operation_id)) is not None and current.status == status
            else None
        ),
        timeout=timeout,
        description=f"operation {status}",
    )


def _counts(live: LiveProcessor, operation_id: str) -> dict[str, int]:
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
            "inbox": int(
                session.scalar(
                    select(func.count())
                    .select_from(InboxEvent)
                    .where(
                        InboxEvent.event_id.in_(
                            select(OutboxEvent.event_id).where(
                                OutboxEvent.operation_id == operation_id
                            )
                        )
                    )
                )
                or 0
            ),
            "provider_attempts": int(
                session.scalar(
                    select(func.count())
                    .select_from(DeliveryAttempt)
                    .where(
                        DeliveryAttempt.operation_id == operation_id,
                        DeliveryAttempt.channel == "provider_http",
                    )
                )
                or 0
            ),
            "callback_receipts": int(
                session.scalar(
                    select(func.count())
                    .select_from(CallbackReceipt)
                    .where(CallbackReceipt.operation_id == operation_id)
                )
                or 0
            ),
            "terminal_events": int(
                session.scalar(
                    select(func.count())
                    .select_from(OutboxEvent)
                    .where(
                        OutboxEvent.operation_id == operation_id,
                        OutboxEvent.event_type.in_(("operation.succeeded", "operation.failed")),
                    )
                )
                or 0
            ),
        }


def test_a_worker_crash_after_provider_acceptance_recovers_one_capture_and_journal(live_processor):
    live_processor.set_fault("hold_callbacks")
    live_processor.start_relay()
    operation_id = _submit(live_processor, "FAIL-A")
    crashed = live_processor.start_worker(
        LEDGERFLOW_CRASH_POINT="after_provider_acceptance_before_local_commit"
    )
    assert crashed.wait(timeout=30) == 91
    with live_processor.db["factory"]() as session:
        assert session.get(Operation, operation_id).status == "processing"
        assert session.scalar(select(func.count()).select_from(Journal)) == 0
    live_processor.start_worker()
    _wait_status(live_processor, operation_id, "succeeded")
    current = _operation(live_processor, operation_id)
    assert current is not None
    counts = live_processor.provider_counts(current.provider_reference)
    assert counts == {"operations": 1, "attempts": 1, "callbacks": 1, "deliveries": 0}
    app_counts = _counts(live_processor, operation_id)
    assert app_counts == {
        "journals": 1,
        "inbox": 1,
        "provider_attempts": 2,
        "callback_receipts": 0,
        "terminal_events": 1,
    }
    with live_processor.db["factory"]() as session:
        inbox = session.scalar(
            select(InboxEvent)
            .join(OutboxEvent, InboxEvent.event_id == OutboxEvent.event_id)
            .where(OutboxEvent.operation_id == operation_id)
        )
        assert inbox is not None and inbox.attempt_count == 2 and inbox.state == "complete"


def test_b_relay_crash_after_publish_redelivers_one_logical_message(live_processor):
    live_processor.set_fault("hold_callbacks")
    operation_id = _submit(live_processor, "FAIL-B")
    crashed = live_processor.start_relay(LEDGERFLOW_CRASH_POINT="after_outbox_publish_before_mark")
    assert crashed.wait(timeout=30) == 91
    with live_processor.db["factory"].begin() as session:
        row = session.scalar(
            select(OutboxEvent).where(
                OutboxEvent.operation_id == operation_id,
                OutboxEvent.event_type == "payment.capture.requested",
            )
        )
        assert row is not None and row.published_at is None
        row.lease_until = datetime.now(UTC) - timedelta(seconds=1)
    relay = live_processor.start_relay()
    _wait_until(
        lambda: _published(live_processor, operation_id),
        timeout=15,
        description="republished outbox row",
    )
    live_processor.start_worker()
    _wait_status(live_processor, operation_id, "succeeded")
    current = _operation(live_processor, operation_id)
    assert current is not None
    assert live_processor.provider_counts(current.provider_reference) == {
        "operations": 1,
        "attempts": 1,
        "callbacks": 1,
        "deliveries": 0,
    }
    app_counts = _counts(live_processor, operation_id)
    assert app_counts == {
        "journals": 1,
        "inbox": 1,
        "provider_attempts": 1,
        "callback_receipts": 0,
        "terminal_events": 1,
    }
    with live_processor.db["factory"]() as session:
        inbox = session.scalar(
            select(InboxEvent)
            .join(OutboxEvent, InboxEvent.event_id == OutboxEvent.event_id)
            .where(OutboxEvent.operation_id == operation_id)
        )
        assert inbox is not None and inbox.attempt_count == 2
        assert relay.poll() is None


def _published(live_processor: LiveProcessor, operation_id: str) -> bool:
    with live_processor.db["factory"]() as session:
        row = session.scalar(
            select(OutboxEvent).where(
                OutboxEvent.operation_id == operation_id,
                OutboxEvent.event_type == "payment.capture.requested",
            )
        )
        return bool(row and row.published_at is not None)


def _relay_once(live_processor: LiveProcessor, batch_size: int = 25) -> int:
    broker = broker_connection(live_processor.settings)
    try:
        channel = broker.channel()
        declare(channel, live_processor.settings)
        channel.confirm_delivery()
        return relay_once(
            live_processor.db["factory"],
            channel,
            batch_size=batch_size,
            settings=live_processor.settings,
        )
    finally:
        if broker.is_open:
            broker.close()


def test_c_broker_outage_keeps_api_accepted_command_in_outbox_then_publishes(live_processor):
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        unreachable_port = int(sock.getsockname()[1])
    sock.close()
    unavailable_relay = live_processor.start_relay(RABBITMQ_PORT=str(unreachable_port))
    with TestClient(create_app(live_processor.settings, live_processor.db["factory"])) as client:
        response = client.post(
            f"/v1/merchants/{live_processor.merchant_id}/payments",
            headers={
                **live_processor.api_headers,
                "Idempotency-Key": "failure-lab-broker-down",
            },
            json={
                "order_reference": "FAIL-C",
                "amount_minor": 12500,
                "currency": "GBP",
                "payment_method": "sim_success",
            },
        )
    assert response.status_code == 202
    operation_id = response.json()["operation_id"]
    with live_processor.db["factory"]() as session:
        row = session.scalar(select(OutboxEvent).where(OutboxEvent.operation_id == operation_id))
        assert row is not None and row.published_at is None
        assert row.attempt_count == 0
    _stop_process(unavailable_relay)
    live_processor.processes.remove(unavailable_relay)
    recovered_relay = live_processor.start_relay()
    assert _wait_until(
        lambda: _published(live_processor, operation_id),
        timeout=15,
        description="outbox publication after broker recovery",
    )
    with live_processor.db["factory"]() as session:
        row = session.scalar(select(OutboxEvent).where(OutboxEvent.operation_id == operation_id))
        assert row is not None and row.attempt_count == 1
        assert session.scalar(select(func.count()).select_from(Journal)) == 0
    assert recovered_relay.poll() is None


def test_d_lost_callback_converges_by_provider_lookup(live_processor):
    live_processor.set_fault("lose_callback")
    live_processor.set_fault("accept_then_drop_response")
    live_processor.start_relay()
    live_processor.start_worker()
    operation_id = _submit(live_processor, "FAIL-D")
    _wait_status(live_processor, operation_id, "unknown")
    _wait_status(live_processor, operation_id, "succeeded", timeout=45)
    current = _operation(live_processor, operation_id)
    assert current is not None
    assert live_processor.provider_counts(current.provider_reference) == {
        "operations": 1,
        "attempts": 1,
        "callbacks": 1,
        "deliveries": 0,
    }
    counts = _counts(live_processor, operation_id)
    assert counts == {
        "journals": 1,
        "inbox": 1,
        "provider_attempts": 2,
        "callback_receipts": 0,
        "terminal_events": 1,
    }
    with live_processor.db["factory"]() as session:
        attempts = session.scalars(
            select(DeliveryAttempt).where(
                DeliveryAttempt.operation_id == operation_id,
                DeliveryAttempt.channel == "provider_http",
            )
        ).all()
        assert [row.details["method"] for row in attempts] == ["POST", "GET"]


def test_e_duplicate_success_callback_records_both_deliveries_once(live_processor):
    live_processor.set_fault("hold_callbacks")
    live_processor.start_api()
    live_processor.start_worker()
    operation_id = _submit(live_processor, "FAIL-E")
    assert _relay_once(live_processor) == 1
    _wait_status(live_processor, operation_id, "succeeded")
    current = _operation(live_processor, operation_id)
    assert current is not None
    provider_response = live_processor.provider.get(
        f"/operations/{current.provider_reference}",
        headers={
            "Authorization": (
                "Bearer " + live_processor.settings.processor_api_token.get_secret_value()
            )
        },
    )
    provider_response.raise_for_status()
    event = live_processor.inspect()[0]["callbacks"][0]
    assert event["state"] == "held"
    _send_callback(live_processor, provider_response.json(), event["event_id"], "manual_e_1")
    _send_callback(live_processor, provider_response.json(), event["event_id"], "manual_e_2")
    _wait_status(live_processor, operation_id, "succeeded")
    _wait_until(
        lambda: _count_receipts(live_processor, operation_id) == 2,
        timeout=10,
        description="two duplicated semantic callbacks",
    )
    details = _callback_receipt_details(live_processor, operation_id)
    assert len(details) == 2
    assert len({event_id for event_id, _, _ in details}) == 1
    assert {result for _, _, result in details} == {"duplicate"}
    assert live_processor.provider_counts(current.provider_reference) == {
        "operations": 1,
        "attempts": 1,
        "callbacks": 1,
        "deliveries": 0,
    }
    assert _counts(live_processor, operation_id) == {
        "journals": 1,
        "inbox": 1,
        "provider_attempts": 1,
        "callback_receipts": 2,
        "terminal_events": 1,
    }


def test_f_stale_processing_callback_after_success_does_not_regress(live_processor):
    live_processor.set_fault("stale_processing_after_final")
    live_processor.start_api()
    live_processor.start_worker()
    operation_id = _submit(live_processor, "FAIL-F")
    assert _relay_once(live_processor) == 1
    _wait_status(live_processor, operation_id, "succeeded")
    _wait_until(
        lambda: _count_receipts(live_processor, operation_id) == 2,
        timeout=30,
        description="final and stale callback receipts",
    )
    with live_processor.db["factory"]() as session:
        receipts = session.scalars(
            select(CallbackReceipt)
            .where(CallbackReceipt.operation_id == operation_id)
            .order_by(CallbackReceipt.created_at)
        ).all()
        assert len(receipts) == 2
        assert "stale" in {row.result for row in receipts}
        assert session.get(Operation, operation_id).status == "succeeded"
        assert (
            session.scalar(
                select(func.count())
                .select_from(Journal)
                .where(Journal.operation_id == operation_id)
            )
            == 1
        )
    current = _operation(live_processor, operation_id)
    assert current is not None
    assert live_processor.provider_counts(current.provider_reference) == {
        "operations": 1,
        "attempts": 1,
        "callbacks": 2,
        "deliveries": 2,
    }


def test_g_bad_signature_is_recorded_then_valid_callback_applies(live_processor):
    live_processor.set_fault("callback_bad_signature")
    live_processor.start_api()
    live_processor.start_worker()
    operation_id = _submit(live_processor, "FAIL-G")
    assert _relay_once(live_processor) == 1
    _wait_status(live_processor, operation_id, "succeeded")
    _wait_until(
        lambda: _provider_delivery_count(live_processor, operation_id) == 2,
        timeout=30,
        description="bad signature and valid callback deliveries",
    )
    current = _operation(live_processor, operation_id)
    assert current is not None
    assert live_processor.provider_counts(current.provider_reference) == {
        "operations": 1,
        "attempts": 1,
        "callbacks": 1,
        "deliveries": 2,
    }
    with live_processor.db["factory"]() as session:
        known_receipts = session.scalars(
            select(CallbackReceipt).where(CallbackReceipt.operation_id == operation_id)
        ).all()
        rejected = session.scalars(
            select(CallbackReceipt).where(CallbackReceipt.result == "rejected")
        ).all()
        assert len(known_receipts) == 1
        assert len(rejected) == 1
        assert session.get(Operation, operation_id).status == "succeeded"
        assert (
            session.scalar(
                select(func.count())
                .select_from(Journal)
                .where(Journal.operation_id == operation_id)
            )
            == 1
        )


def test_h_callback_amount_mismatch_investigates_without_posting(live_processor):
    live_processor.set_fault("callback_amount_mismatch", params={"amount_delta_minor": 1})
    live_processor.start_api()
    operation_id = _submit(live_processor, "FAIL-H")
    current = _operation(live_processor, operation_id)
    assert current is not None
    result = live_processor.provider.post(
        "/captures",
        headers={
            "Authorization": "Bearer "
            + live_processor.settings.processor_api_token.get_secret_value()
        },
        json={
            "reference": current.provider_reference,
            "merchant_id": current.merchant_id,
            "amount_minor": current.amount_minor,
            "currency": current.currency,
            "payment_method": "sim_success",
            "original_reference": None,
            "correlation_id": "cor_failure_lab_h",
        },
    )
    assert result.status_code == 200
    _wait_until(
        lambda: _count_investigations(live_processor, operation_id) == 1,
        timeout=30,
        description="amount mismatch investigation",
    )
    with live_processor.db["factory"]() as session:
        assert session.get(Operation, operation_id).status == "accepted"
        assert (
            session.scalar(
                select(func.count())
                .select_from(Journal)
                .where(Journal.operation_id == operation_id)
            )
            == 0
        )
        receipt = session.scalar(
            select(CallbackReceipt).where(CallbackReceipt.operation_id == operation_id)
        )
        assert receipt is not None and receipt.result == "identity_mismatch"
    assert live_processor.provider_counts(current.provider_reference) == {
        "operations": 1,
        "attempts": 1,
        "callbacks": 1,
        "deliveries": 1,
    }


def test_i_sim_decline_is_terminal_failed_without_journal(live_processor):
    live_processor.set_fault("hold_callbacks")
    live_processor.start_relay()
    live_processor.start_worker()
    operation_id = _submit(live_processor, "FAIL-I", "sim_decline")
    _wait_status(live_processor, operation_id, "failed")
    current = _operation(live_processor, operation_id)
    assert current is not None
    assert live_processor.provider_counts(current.provider_reference) == {
        "operations": 1,
        "attempts": 1,
        "callbacks": 1,
        "deliveries": 0,
    }
    assert _counts(live_processor, operation_id) == {
        "journals": 0,
        "inbox": 1,
        "provider_attempts": 1,
        "callback_receipts": 0,
        "terminal_events": 1,
    }
    with live_processor.db["factory"]() as session:
        payment = session.get(Payment, current.payment_id)
        assert payment is not None and payment.status == "failed"


def test_k_response_callback_scheduler_race_converges_twenty_operations(live_processor):
    live_processor.set_fault("delay_response", count=20, params={"delay_ms": 100})
    live_processor.start_api()
    live_processor.start_worker()
    operation_ids = [_submit(live_processor, f"FAIL-K-{number:02d}") for number in range(20)]
    with live_processor.db["factory"].begin() as session:
        for operation_id in operation_ids:
            apply_provider_fact(
                session,
                operation_id=operation_id,
                status="unknown",
                correlation_id="cor_failure_lab_k",
            )
            operation = session.get(Operation, operation_id)
            assert operation is not None
            operation.next_check_at = datetime.now(UTC) - timedelta(seconds=1)
    from ledgerflow.workers.scheduler import scheduler_once

    start = Barrier(2)
    scheduler_result: list[int] = []

    def run_scheduler() -> None:
        start.wait(timeout=10)
        with httpx.Client(timeout=10) as client:
            scheduler_result.append(
                scheduler_once(
                    live_processor.db["factory"],
                    client,
                    live_processor.settings,
                    now=datetime.now(UTC),
                )
            )

    scheduler_thread = Thread(target=run_scheduler)
    scheduler_thread.start()
    start.wait(timeout=10)
    assert _relay_once(live_processor, batch_size=20) == 20
    scheduler_thread.join(timeout=60)
    assert not scheduler_thread.is_alive()
    assert len(scheduler_result) == 1
    _wait_until(
        lambda: all(
            (operation := _operation(live_processor, operation_id)) is not None
            and operation.status == "succeeded"
            for operation_id in operation_ids
        ),
        timeout=60,
        description="twenty race operations to settle",
    )
    with live_processor.db["factory"]() as session:
        for operation_id in operation_ids:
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
                    .select_from(OutboxEvent)
                    .where(
                        OutboxEvent.operation_id == operation_id,
                        OutboxEvent.event_type == "operation.succeeded",
                    )
                )
                == 1
            )
            assert (
                session.scalar(
                    select(func.count())
                    .select_from(InboxEvent)
                    .join(OutboxEvent, InboxEvent.event_id == OutboxEvent.event_id)
                    .where(OutboxEvent.operation_id == operation_id)
                )
                == 1
            )
    provider_items = live_processor.inspect()
    assert len(provider_items) == 20
    # Worker and scheduler each resolve once; interleaving can lead to one idempotent replay.
    assert all(1 <= item["attempt_count"] <= 2 for item in provider_items)
    assert sum(len(item["callbacks"]) for item in provider_items) == 20


def test_l_poison_retries_are_bounded_dead_letter_is_sanitised_and_redrive_is_noop(live_processor):
    live_processor.set_fault("unavailable", count=2)
    live_processor.start_relay()
    worker = live_processor.start_worker(
        LEDGERFLOW_TEST_MODE="true",
        LEDGERFLOW_TEST_MAX_ATTEMPTS="2",
        LEDGERFLOW_TEST_FAST_RETRY="true",
    )
    operation_id = _submit(live_processor, "FAIL-L")
    _wait_status(live_processor, operation_id, "unknown", timeout=30)

    def dead_letter_ready() -> bool:
        if worker.poll() is not None:
            raise AssertionError(f"worker exited with {worker.returncode}")
        with live_processor.db["factory"]() as session:
            state = session.scalar(
                select(InboxEvent.state)
                .join(OutboxEvent, InboxEvent.event_id == OutboxEvent.event_id)
                .where(OutboxEvent.operation_id == operation_id)
            )
        # The worker stores the dead letter first and completes the message afterwards.
        return state == "complete" and _count_deadletters(live_processor, operation_id) == 1

    try:
        _wait_until(
            dead_letter_ready,
            timeout=35,
            description="bounded retry dead letter",
        )
    except AssertionError as exc:
        with live_processor.db["factory"]() as session:
            operation = session.get(Operation, operation_id)
            inbox = session.scalar(
                select(InboxEvent)
                .join(OutboxEvent, InboxEvent.event_id == OutboxEvent.event_id)
                .where(OutboxEvent.operation_id == operation_id)
            )
            dead_count = session.scalar(
                select(func.count())
                .select_from(DeadLetter)
                .where(DeadLetter.operation_id == operation_id)
            )
            attempts = session.scalars(
                select(DeliveryAttempt)
                .where(DeliveryAttempt.operation_id == operation_id)
                .order_by(DeliveryAttempt.attempt_no)
            ).all()
            diagnostics = {
                "operation_status": operation.status if operation else None,
                "needs_attention": operation.needs_attention if operation else None,
                "inbox_state": inbox.state if inbox else None,
                "inbox_attempt_count": inbox.attempt_count if inbox else None,
                "dead_letter_count": dead_count,
                "delivery_attempts": [
                    (row.channel, row.attempt_no, row.outcome, row.http_status) for row in attempts
                ],
            }
        raise AssertionError(f"{exc}; worker state: {diagnostics}") from exc
    with live_processor.db["factory"]() as session:
        operation = session.get(Operation, operation_id)
        assert operation is not None and operation.status == "unknown" and operation.needs_attention
        inbox = session.scalar(
            select(InboxEvent)
            .join(OutboxEvent, InboxEvent.event_id == OutboxEvent.event_id)
            .where(OutboxEvent.operation_id == operation_id)
        )
        assert inbox is not None and inbox.state == "complete" and inbox.attempt_count == 2
        dead = session.scalar(select(DeadLetter).where(DeadLetter.operation_id == operation_id))
        assert dead is not None and "Authorization" not in str(dead.envelope)
        assert (
            session.scalar(
                select(func.count())
                .select_from(Journal)
                .where(Journal.operation_id == operation_id)
            )
            == 0
        )
        dead_letter_id = dead.id
    broker = broker_connection(live_processor.settings)
    try:
        channel = broker.channel()
        method, properties, body = channel.basic_get(
            resource_name("ledgerflow.dead.v1", live_processor.settings), auto_ack=False
        )
        assert method is not None and properties is not None
        dead_message = json.loads(body)
        assert set(dead_message) == {"reason", "envelope"}
        assert set(dead_message["envelope"]) <= {
            "event_id",
            "type",
            "schema_version",
            "merchant_id",
            "operation_id",
            "correlation_id",
            "causation_id",
            "occurred_at",
            "payload",
            "trace_context",
        }
        assert "Authorization" not in body.decode()
        assert properties.delivery_mode == 2
        channel.basic_ack(method.delivery_tag)
        channel.close()
    finally:
        broker.close()
    current = _operation(live_processor, operation_id)
    assert current is not None
    assert live_processor.provider_counts(current.provider_reference) == {
        "operations": 0,
        "attempts": 2,
        "callbacks": 0,
        "deliveries": 0,
    }
    with live_processor.db["factory"].begin() as session:
        operator = User(
            id="usr_fail_lab_operator",
            username="fail-lab-operator",
            password_hash=password_hash("test-password-2"),
        )
        session.add(operator)
        session.flush()
        session.add(
            Membership(
                id="mem_fail_lab_operator",
                user_id=operator.id,
                merchant_id=live_processor.merchant_id,
                organisation_id=live_processor.db["org"],
                role="operator",
            )
        )
    with TestClient(create_app(live_processor.settings, live_processor.db["factory"])) as client:
        login = client.post(
            "/v1/auth/login",
            json={"username": "fail-lab-operator", "password": "test-password-2"},
        )
        assert login.status_code == 200
        headers = {"X-CSRF-Token": login.json()["csrf_token"]}
        first = client.post(
            f"/v1/merchants/{live_processor.merchant_id}/dead-letters/{dead_letter_id}/redrive",
            headers=headers,
            json={"reason": "Inspected the sanitized poison message."},
        )
        again = client.post(
            f"/v1/merchants/{live_processor.merchant_id}/dead-letters/{dead_letter_id}/redrive",
            headers=headers,
            json={"reason": "Confirmed the existing redrive record."},
        )
    assert first.status_code == 200 and first.json()["status"] == "queued"
    assert again.status_code == 200 and again.json()["status"] == "noop"
    with live_processor.db["factory"]() as session:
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


def _count_receipts(live_processor: LiveProcessor, operation_id: str) -> int:
    with live_processor.db["factory"]() as session:
        return int(
            session.scalar(
                select(func.count())
                .select_from(CallbackReceipt)
                .where(CallbackReceipt.operation_id == operation_id)
            )
            or 0
        )


def _callback_receipt_details(live_processor: LiveProcessor, operation_id: str):
    with live_processor.db["factory"]() as session:
        return [
            (row.event_id, row.delivery_id, row.result)
            for row in session.scalars(
                select(CallbackReceipt).where(CallbackReceipt.operation_id == operation_id)
            )
        ]


def _count_investigations(live_processor: LiveProcessor, operation_id: str) -> int:
    with live_processor.db["factory"]() as session:
        return int(
            session.scalar(
                select(func.count())
                .select_from(Investigation)
                .where(Investigation.operation_id == operation_id)
            )
            or 0
        )


def _count_deadletters(live_processor: LiveProcessor, operation_id: str) -> int:
    with live_processor.db["factory"]() as session:
        return int(
            session.scalar(
                select(func.count())
                .select_from(DeadLetter)
                .where(DeadLetter.operation_id == operation_id)
            )
            or 0
        )


def _provider_delivery_count(live_processor: LiveProcessor, operation_id: str) -> int:
    operation = _operation(live_processor, operation_id)
    if operation is None:
        return 0
    return live_processor.provider_counts(operation.provider_reference)["deliveries"]
