from __future__ import annotations

import json
import os
import re
import subprocess
import sys
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace

from opentelemetry.sdk.trace.export import SimpleSpanProcessor
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter

from ledgerflow.observability import tracing
from ledgerflow.observability.heartbeat import heartbeat_path, record_heartbeat
from ledgerflow.observability.logging import JsonFormatter, register_settings_secrets

ROOT = Path(__file__).parents[2]


def test_retry_links_to_originating_operation(monkeypatch):
    from ledgerflow.config import Settings
    from ledgerflow.workers import processor
    from ledgerflow.workers.processor import Envelope

    provider = tracing.configure_tracing("ledgerflow-test")
    exporter = InMemorySpanExporter()
    provider.add_span_processor(SimpleSpanProcessor(exporter))
    monkeypatch.setattr(processor, "process_envelope", lambda *args, **kwargs: True)
    with tracing.start_span("originating-operation"):
        origin = tracing.current_trace_context()
        original_trace_id = tracing.span_trace_id()
    envelope = Envelope(
        event_id="evt_retry_link_test",
        type="payment.capture.requested",
        schema_version=1,
        merchant_id="mer_retry_link_test",
        operation_id="op_retry_link_test",
        correlation_id="cor_retry_link_test",
        trace_context=origin,
        occurred_at=datetime.now(UTC),
        payload={},
    )
    assert processor._process_delivery(
        object(),
        None,
        envelope,
        SimpleNamespace(headers={"lf_retry": True}),
        False,
        None,
        Settings(),
    )
    retry = next(span for span in exporter.get_finished_spans() if span.name == "worker.retry")
    retry_trace_id = f"{retry.context.trace_id:032x}"
    assert original_trace_id is not None
    assert retry_trace_id is not None and retry_trace_id != original_trace_id
    assert len(retry.links) == 1
    assert f"{retry.links[0].context.trace_id:032x}" == original_trace_id


def test_logs_never_contain_secrets_or_request_bodies():
    from ledgerflow.config import Settings

    secret = "LedgerFlow-real-test-secret-4129"
    settings = Settings(callback_signing_secret=secret)
    register_settings_secrets(settings)
    record = __import__("logging").LogRecord(
        "ledgerflow.test",
        __import__("logging").INFO,
        __file__,
        1,
        "request rejected Authorization: Bearer %s",
        (secret,),
        None,
    )
    record.request_body = "synthetic-body-that-must-not-be-logged"
    record.component = "api"
    record.correlation_id = "cor_redaction_test"
    rendered = JsonFormatter().format(record)
    payload = json.loads(rendered)
    assert secret not in rendered
    assert "synthetic-body-that-must-not-be-logged" not in rendered
    assert payload["component"] == "api"
    assert payload["correlation_id"] == "cor_redaction_test"
    assert payload["trace_id"] is None
    assert "[REDACTED]" in payload["message"]


def _stale_health_result(component: str, heartbeat_dir: Path) -> subprocess.CompletedProcess[str]:
    env = os.environ.copy()
    env["LEDGERFLOW_HEARTBEAT_DIR"] = str(heartbeat_dir)
    record_heartbeat(component)
    heartbeat = heartbeat_path(component)
    content = json.loads(heartbeat.read_text(encoding="utf-8"))
    content["completed_epoch"] -= 120
    heartbeat.write_text(json.dumps(content), encoding="utf-8")
    return subprocess.run(
        [
            sys.executable,
            "-c",
            "from ledgerflow.cli.main import main; main()",
            "health",
            component,
            "--max-age",
            "1",
        ],
        cwd=ROOT,
        env=env,
        text=True,
        encoding="utf-8",
        capture_output=True,
        check=False,
        timeout=10,
    )


def test_health_command_fails_when_relay_loop_stalls(tmp_path, monkeypatch):
    monkeypatch.setenv("LEDGERFLOW_HEARTBEAT_DIR", str(tmp_path))
    result = _stale_health_result("relay", tmp_path)
    assert result.returncode == 1
    assert json.loads(result.stdout)["state"] == "running"
    assert json.loads(result.stdout)["healthy"] is False


def test_health_command_fails_when_worker_loop_stalls(tmp_path, monkeypatch):
    monkeypatch.setenv("LEDGERFLOW_HEARTBEAT_DIR", str(tmp_path))
    result = _stale_health_result("worker", tmp_path)
    assert result.returncode == 1
    assert json.loads(result.stdout)["healthy"] is False


def test_health_command_fails_when_scheduler_loop_stalls(tmp_path, monkeypatch):
    monkeypatch.setenv("LEDGERFLOW_HEARTBEAT_DIR", str(tmp_path))
    result = _stale_health_result("scheduler", tmp_path)
    assert result.returncode == 1
    assert json.loads(result.stdout)["healthy"] is False


def test_a_heartbeat_that_cannot_be_written_does_not_stop_the_loop(tmp_path, monkeypatch):
    blocked = tmp_path / "file-instead-of-a-directory"
    blocked.write_text("", encoding="utf-8")
    monkeypatch.setenv("LEDGERFLOW_HEARTBEAT_DIR", str(blocked))
    record_heartbeat("worker")
    code = subprocess.run(
        [sys.executable, "-m", "ledgerflow.observability.heartbeat", "worker"],
        cwd=ROOT,
        env={**os.environ, "PYTHONPATH": str(ROOT / "src")},
        check=False,
        timeout=10,
    ).returncode
    assert code == 1
    monkeypatch.setenv("LEDGERFLOW_HEARTBEAT_DIR", str(tmp_path))
    record_heartbeat("worker")
    code = subprocess.run(
        [sys.executable, "-m", "ledgerflow.observability.heartbeat", "worker"],
        cwd=ROOT,
        env={**os.environ, "PYTHONPATH": str(ROOT / "src")},
        check=False,
        timeout=10,
    ).returncode
    assert code == 0


def test_every_alert_has_a_runbook():
    rules = (ROOT / "infrastructure" / "prometheus" / "alerts.yml").read_text(encoding="utf-8")
    runbook_paths = re.findall(r"runbook:\s*(docs/runbooks/[A-Za-z0-9_.-]+)", rules)
    alert_names = re.findall(r"^\s*- alert:\s*(\w+)", rules, re.MULTILINE)
    assert len(alert_names) == 6
    assert len(runbook_paths) == len(alert_names)
    for relative in runbook_paths:
        runbook = ROOT / relative
        content = runbook.read_text(encoding="utf-8")
        assert "## Meaning" in content
        assert "## First checks" in content
        assert "## Safe recovery" in content
        assert "## Never" in content
        assert "## Confirm recovery" in content
        assert "BEGIN TRANSACTION READ ONLY" in content
    assert "ledgerflow_invariant_violations > 0" in rules
    assert "absent(ledgerflow_outbox_pending)" in rules


def test_tracing_is_off_and_harmless_without_a_collector():
    code = "\n".join(
        (
            "import time",
            "import os",
            "from ledgerflow.observability.tracing import "
            "configure_tracing, start_span, span_trace_id",
            "provider = configure_tracing('collector-availability-test')",
            "processors = provider._active_span_processor._span_processors",
            "expected = 0 if not os.environ.get('OTEL_EXPORTER_OTLP_ENDPOINT') else 1",
            "assert len(processors) == expected",
            "started = time.monotonic()",
            "with start_span('quick') as span:",
            "    assert span_trace_id(span) is not None",
            "assert time.monotonic() - started < 0.1",
        )
    )
    for endpoint in (None, "http://127.0.0.1:1"):
        env = os.environ.copy()
        env["PYTHONPATH"] = str(ROOT / "src")
        if endpoint is None:
            env.pop("OTEL_EXPORTER_OTLP_ENDPOINT", None)
        else:
            env["OTEL_EXPORTER_OTLP_ENDPOINT"] = endpoint
        result = subprocess.run(
            [sys.executable, "-c", code],
            cwd=ROOT,
            env=env,
            capture_output=True,
            text=True,
            check=False,
            timeout=10,
        )
        assert result.returncode == 0, result.stderr
