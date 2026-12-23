from __future__ import annotations

import json
import re
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path
from uuid import uuid4

import httpx
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, select, text
from sqlalchemy.engine import Engine

from ledgerflow.api.app import create_app
from ledgerflow.ids import new_id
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
from ledgerflow.observability.tracing import (
    configure_tracing,
)
from ledgerflow.persistence.models import (
    AuditEvent,
    DeadLetter,
    Journal,
    Operation,
    OutboxEvent,
)
from ledgerflow.workers.processor import Envelope, _process_delivery

ROOT = Path(__file__).parents[2]


def _observe_settings(settings):
    prefix = f"lftest_obs_{uuid4().hex[:8]}."
    return settings.model_copy(update={"rabbitmq_queue_prefix": prefix})


@contextmanager
def _broker_resources(settings):
    broker = broker_connection(settings)
    channel = broker.channel()
    try:
        declare(channel, settings)
        channel.confirm_delivery()
        yield channel
    finally:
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
        broker.close()


def _submit(client: TestClient, db, order: str, correlation: str):
    return client.post(
        f"/v1/merchants/{db['merchant']}/payments",
        headers={
            "Authorization": f"Bearer {db['key']}",
            "Idempotency-Key": f"observability-{order}",
            "X-Correlation-Id": correlation,
        },
        json={
            "order_reference": order,
            "amount_minor": 12500,
            "currency": "GBP",
            "payment_method": "sim_success",
        },
    )


def _samples(body: str) -> dict[str, float]:
    values: dict[str, float] = {}
    for line in body.splitlines():
        if not line or line.startswith("#"):
            continue
        name, raw = line.split(None, 1)
        values[name] = float(raw)
    return values


def test_trace_context_travels_from_http_to_worker_and_provider(live_processor):
    from opentelemetry.sdk.trace.export import SimpleSpanProcessor
    from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter

    provider = configure_tracing("ledgerflow-api")
    exporter = InMemorySpanExporter()
    provider.add_span_processor(SimpleSpanProcessor(exporter))
    expected_trace_id = "ab" * 16
    inbound = f"00-{expected_trace_id}-cdcdcdcdcdcdcdcd-01"
    app = create_app(live_processor.settings, live_processor.db["factory"])
    with TestClient(app) as client:
        response = client.post(
            f"/v1/merchants/{live_processor.merchant_id}/payments",
            headers={
                **live_processor.api_headers,
                "Idempotency-Key": "trace-context-e2e",
                "X-Correlation-Id": "cor_trace_external",
                "traceparent": inbound,
            },
            json={
                "order_reference": "TRACE-EXTERNAL-1042",
                "amount_minor": 12600,
                "currency": "GBP",
                "payment_method": "sim_success",
            },
        )
        assert response.status_code == 202, response.text
        operation_id = response.json()["operation_id"]

    with live_processor.db["factory"]() as session:
        outbox = session.scalar(
            select(OutboxEvent).where(
                OutboxEvent.operation_id == operation_id,
                OutboxEvent.event_type == "payment.capture.requested",
            )
        )
        assert outbox is not None
        assert outbox.payload["trace_context"]["traceparent"].split("-")[1] == expected_trace_id

    with _broker_resources(live_processor.settings) as channel:
        assert (
            relay_once(live_processor.db["factory"], channel, settings=live_processor.settings) == 1
        )
        message, properties, body = channel.basic_get(work_queue(live_processor.settings))
        assert message is not None and properties is not None
        assert properties.headers["traceparent"].split("-")[1] == expected_trace_id
        assert properties.headers["correlation_id"] == "cor_trace_external"
        envelope = Envelope.model_validate_json(body)
        with httpx.Client(timeout=5) as provider_client:
            done = _process_delivery(
                live_processor.db["factory"],
                provider_client,
                envelope,
                properties,
                False,
                channel,
                live_processor.settings,
            )
        assert done is True
        channel.basic_ack(message.delivery_tag)

    observed = [
        span
        for span in exporter.get_finished_spans()
        if span.name in {"HTTP POST", "outbox.publish", "worker.consume", "provider.http"}
    ]
    names = {span.name for span in observed}
    assert {"HTTP POST", "outbox.publish", "worker.consume", "provider.http"} <= names
    assert all(f"{span.context.trace_id:032x}" == expected_trace_id for span in observed)
    assert live_processor.provider_counts(envelope.payload["provider_reference"])["operations"] == 1


def test_correlation_id_is_in_logs_messages_and_audit(db):
    from ledgerflow.observability.logging import (
        JsonFormatter,
        reset_correlation_id,
        set_correlation_id,
    )

    settings = _observe_settings(db["settings"])
    correlation_id = "cor_observe_link"
    app = create_app(settings, db["factory"])
    with _broker_resources(settings) as channel:
        with TestClient(app) as client:
            response = _submit(client, db, "CORRELATION-WB-1", correlation_id)
        assert response.status_code == 202, response.text
        operation_id = response.json()["operation_id"]
        with db["factory"]() as session:
            outbox = session.scalar(
                select(OutboxEvent).where(OutboxEvent.operation_id == operation_id)
            )
            audit = session.scalar(
                select(AuditEvent).where(
                    AuditEvent.object_id == response.json()["payment_id"],
                    AuditEvent.action == "payment.accepted",
                )
            )
            assert outbox is not None and outbox.payload["correlation_id"] == correlation_id
            assert audit is not None and audit.correlation_id == correlation_id
        assert relay_once(db["factory"], channel, settings=settings) == 1
        message, properties, _ = channel.basic_get(work_queue(settings))
        assert message is not None and properties is not None
        assert properties.headers["correlation_id"] == correlation_id

    token = set_correlation_id(correlation_id)
    try:
        record = __import__("logging").LogRecord(
            "ledgerflow.worker", 20, __file__, 1, "loop completed", (), None
        )
        rendered = JsonFormatter().format(record)
    finally:
        reset_correlation_id(token)
    fields = json.loads(rendered)
    assert fields["correlation_id"] == correlation_id
    assert fields["component"] == "ledgerflow"
    assert fields["trace_id"] is None


def test_metric_names_match_prometheus_rules_and_dashboards(db):
    import json as json_module

    settings = _observe_settings(db["settings"])
    app = create_app(settings, db["factory"])
    with _broker_resources(settings), TestClient(app) as client:
        assert client.get("/health/live").status_code == 200
        output = client.get("/metrics").text

    expected = set(
        re.findall(
            r"`(ledgerflow_[a-z0-9_]+)`",
            (ROOT / "infrastructure" / "prometheus" / "README.md").read_text(encoding="utf-8"),
        )
    )
    actual = {
        line.split()[2] for line in output.splitlines() if line.startswith("# TYPE ledgerflow_")
    }
    assert actual == expected
    metric_values = _samples(output)
    assert metric_values['ledgerflow_duplicates_suppressed_total{source="callback"}'] == 0
    assert metric_values['ledgerflow_duplicates_suppressed_total{source="message"}'] == 0
    dashboard = json_module.loads(
        (
            ROOT / "infrastructure" / "grafana" / "provisioning" / "dashboards" / "ledgerflow.json"
        ).read_text(encoding="utf-8")
    )
    assert len(dashboard["panels"]) == 10
    for panel in dashboard["panels"]:
        assert panel["datasource"]["uid"] == "ledgerflow-prometheus"
        for target in panel["targets"]:
            assert target["datasource"]["uid"] == "ledgerflow-prometheus"
    expressions = [target["expr"] for panel in dashboard["panels"] for target in panel["targets"]]
    alerts = (ROOT / "infrastructure" / "prometheus" / "alerts.yml").read_text(encoding="utf-8")
    expressions.extend(re.findall(r"^\s+expr:\s*(.+)$", alerts, re.MULTILINE))
    referenced = {
        name.removesuffix("_bucket").removesuffix("_sum").removesuffix("_count")
        for expression in expressions
        for name in re.findall(r"ledgerflow_[a-z0-9_]+", expression)
    }
    assert referenced <= expected


def test_metric_labels_have_no_identifiers(db):
    settings = _observe_settings(db["settings"])
    app = create_app(settings, db["factory"])
    with _broker_resources(settings), TestClient(app) as client:
        response = _submit(client, db, "SENSITIVE-ORDER-REFERENCE", "cor_metrics_private")
        assert response.status_code == 202
        output = client.get("/metrics").text
    for sensitive in (
        db["merchant"],
        response.json()["payment_id"],
        db["key"],
        "SENSITIVE-ORDER-REFERENCE",
    ):
        assert sensitive not in output
    assert 'route="/v1/merchants/{merchant_id}/payments"' in output
    label_sets = re.findall(r"\{([^}]*)\}", output)
    label_names = {
        label_name
        for label_set in label_sets
        for label_name in re.findall(r"(?:^|,)\s*([A-Za-z_][A-Za-z0-9_]*)=", label_set)
    }
    assert label_names <= {
        "route",
        "method",
        "status_class",
        "kind",
        "outcome",
        "queue",
        "source",
        "reason",
        "result",
        "le",
    }


def test_metrics_oldest_unpublished_event_grows_when_relay_stops(db):
    settings = _observe_settings(db["settings"])
    app = create_app(settings, db["factory"])
    with _broker_resources(settings), TestClient(app) as client:
        response = _submit(client, db, "OUTBOX-AGE-1", "cor_outbox_age")
        assert response.status_code == 202
        app.state.metrics.invalidate()
        first = _samples(client.get("/metrics").text)
        owner_engine = create_engine(db["settings"].database_url("owner", db["database"]))
        try:
            with owner_engine.begin() as connection:
                connection.execute(
                    text(
                        "UPDATE outbox_events SET created_at = now() - interval '8 minutes' "
                        "WHERE operation_id = :operation_id"
                    ),
                    {"operation_id": response.json()["operation_id"]},
                )
        finally:
            owner_engine.dispose()
        app.state.metrics.invalidate()
        second = _samples(client.get("/metrics").text)
    assert second["ledgerflow_outbox_pending"] >= 1
    assert (
        second["ledgerflow_outbox_oldest_unpublished_seconds"]
        > first["ledgerflow_outbox_oldest_unpublished_seconds"] + 300
    )


def test_metrics_unknown_age_and_dead_letters(db):
    settings = _observe_settings(db["settings"])
    app = create_app(settings, db["factory"])
    with db["factory"].begin() as session:
        with TestClient(app) as client:
            response = _submit(client, db, "UNKNOWN-AGE-1", "cor_unknown_age")
        operation = session.get(Operation, response.json()["operation_id"])
        assert operation is not None
        operation.status = "unknown"
        operation.updated_at = datetime.now(UTC) - timedelta(minutes=12)
        session.add(
            DeadLetter(
                id=new_id("dl"),
                event_id=new_id("evt"),
                operation_id=operation.id,
                merchant_id=operation.merchant_id,
                organisation_id=operation.organisation_id,
                reason="test_open_dead_letter",
                envelope={"correlation_id": "cor_unknown_age"},
            )
        )
    app.state.metrics.invalidate()
    with TestClient(app) as client:
        values = _samples(client.get("/metrics").text)
    assert values["ledgerflow_operations_unknown"] == 1
    assert values["ledgerflow_operations_unknown_oldest_seconds"] > 600
    assert values["ledgerflow_dead_letters_open"] == 1


def test_metrics_reconciliation_difference_and_invariants(db):
    from tests.integration.test_reconciliation_required import (
        END,
        _import_statement,
        _line,
        _queue_and_run,
        _settle_capture,
    )

    operation = _settle_capture(db, "OBS-RECON-1")
    statement_id, _ = _import_statement(
        db,
        "OBS-RECON-STATEMENT",
        1,
        [_line(operation.provider_reference, "capture", 12400)],
    )
    run = _queue_and_run(db, statement_id, END + timedelta(seconds=10))
    assert run.difference_minor == -100
    with db["factory"]() as session:
        journal_id = session.scalar(select(Journal.id).where(Journal.operation_id == operation.id))
        assert journal_id is not None
    owner_url = db["settings"].database_url("owner", db["database"])
    owner_engine: Engine
    owner_engine = create_engine(owner_url)
    try:
        with owner_engine.begin() as connection:
            connection.exec_driver_sql("ALTER TABLE postings DISABLE TRIGGER USER")
            connection.execute(
                text(
                    "DELETE FROM postings WHERE id = "
                    "(SELECT id FROM postings WHERE journal_id = :journal LIMIT 1)"
                ),
                {"journal": journal_id},
            )
            connection.exec_driver_sql("ALTER TABLE postings ENABLE TRIGGER USER")
    finally:
        owner_engine.dispose()

    settings = _observe_settings(db["settings"])
    app = create_app(settings, db["factory"])
    app.state.metrics.invalidate()
    with _broker_resources(settings), TestClient(app) as client:
        values = _samples(client.get("/metrics").text)
    assert values["ledgerflow_reconciliation_difference_minor"] == -100
    exception_total = sum(
        value
        for name, value in values.items()
        if name.startswith("ledgerflow_reconciliation_open_exceptions{")
    )
    assert exception_total >= 1
    assert values["ledgerflow_invariant_violations"] == 1


def test_an_open_event_stream_does_not_count_as_a_slow_request():
    import asyncio

    from ledgerflow.api.errors import RequestContextAndLimit

    observed = []

    class Metrics:
        def observe_http(self, route, method, status, duration):
            observed.append((route, method, status, duration))

    async def stream(_scope, _receive, send):
        await send({"type": "http.response.start", "status": 200, "headers": []})
        await asyncio.sleep(0.4)
        await send({"type": "http.response.body", "body": b"", "more_body": False})

    async def receive():
        return {"type": "http.request", "body": b"", "more_body": False}

    async def send(_message):
        return None

    scope = {"type": "http", "method": "GET", "path": "/events", "headers": []}
    asyncio.run(RequestContextAndLimit(stream, metrics=Metrics())(scope, receive, send))
    assert len(observed) == 1 and observed[0][2] == 200
    assert observed[0][3] < 0.2


def test_metrics_omit_only_the_families_with_a_failed_dependency(db):
    from sqlalchemy.orm import sessionmaker

    settings = _observe_settings(db["settings"])
    broker_settings = settings.model_copy(update={"rabbitmq_port": 1})
    broker_app = create_app(broker_settings, db["factory"])
    with TestClient(broker_app) as client:
        broker_failed = client.get("/metrics").text
    assert "# TYPE ledgerflow_outbox_pending gauge" in broker_failed
    assert "# TYPE ledgerflow_queue_messages gauge" not in broker_failed

    database_settings = settings.model_copy(update={"db_port": 1})
    failed_engine = create_engine(database_settings.database_url("app", db["database"]))
    try:
        failed_factory = sessionmaker(failed_engine, expire_on_commit=False)
        database_app = create_app(database_settings, failed_factory)
        with _broker_resources(settings), TestClient(database_app) as client:
            database_failed = client.get("/metrics").text
        assert "# TYPE ledgerflow_queue_messages gauge" in database_failed
        assert "# TYPE ledgerflow_outbox_pending gauge" not in database_failed
    finally:
        failed_engine.dispose()
