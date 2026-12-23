from __future__ import annotations

import subprocess
import sys
import time

import pytest
from benchmarks.report import build_load_report, validate_benchmark_safety
from benchmarks.run import ProcessUsage


def _report(**overrides):
    values = {
        "requested_orders": 200,
        "attempts": 240,
        "acceptance_latencies_ms": [10.0, 20.0, 30.0, 40.0],
        "accepted_orders": 200,
        "unique_operations": 200,
        "provider_operations": 200,
        "provider_successes": 190,
        "journals": 190,
        "failures": 10,
        "duplicate_http_attempts": 40,
        "duplicate_callback_deliveries": 0,
        "duplicate_message_deliveries": 0,
        "backlog": 0,
        "unresolved": 0,
        "terminal_latencies_ms": [100.0, 200.0, 300.0, 400.0],
        "duration_seconds": 4.0,
        "drain_seconds": 0.5,
        "stopped_reason": None,
        "metadata": {"seed": 1042},
    }
    values.update(overrides)
    return build_load_report(**values)


def test_load_report_never_extrapolates():
    result = _report(requested_orders=10_000, accepted_orders=200, duration_seconds=4.0)
    assert result["extrapolated"] is False
    assert result["orders_reached"] == 200
    assert result["requested_orders"] == 10_000
    assert result["throughput_orders_per_second"] == 50.0
    assert result["integrity_checks"]["requested_workload_reached"] is False
    assert result["ok"] is False


def test_load_report_counts_every_accepted_order():
    result = _report(
        requested_orders=5,
        attempts=6,
        accepted_orders=5,
        unique_operations=5,
        provider_operations=5,
        provider_successes=3,
        journals=3,
        failures=1,
        unresolved=1,
    )
    assert result["orders_reached"] == 5
    assert result["terminal_orders"] == 4
    assert result["unresolved"] == 1
    assert result["integrity_checks"]["every_accepted_order_accounted"] is True
    assert result["integrity_checks"]["no_unresolved_outcomes"] is False


def test_load_refuses_non_loopback_target():
    with pytest.raises(ValueError, match="PostgreSQL host must be loopback"):
        validate_benchmark_safety(
            database_host="db.example.net",
            broker_host="127.0.0.1",
            application_database="lftest_application",
            processor_database="lftest_processor",
            queue_prefix="lftest_bench.",
        )


def test_load_process_usage_includes_python_launcher_children():
    child_code = "import time; payload = bytearray(24 * 1024 * 1024); time.sleep(0.8)"
    process = subprocess.Popen(
        [sys.executable, "-c", child_code],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    usage = ProcessUsage(name="resource-test", pid=process.pid)
    deadline = time.monotonic() + 5
    try:
        while process.poll() is None and time.monotonic() < deadline:
            usage.sample()
            time.sleep(0.05)
        process.wait(timeout=2)
        usage.sample()
    finally:
        if process.poll() is None:
            process.terminate()
            process.wait(timeout=2)
    assert usage.peak_rss_bytes >= 20 * 1024 * 1024
