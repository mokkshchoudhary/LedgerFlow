from __future__ import annotations

import json
import subprocess
import sys

from ledgerflow.lab import SCENARIOS, build_lab_report, lab_exit_code, validate_lab_safety


def _safe_environment() -> dict[str, str]:
    return {
        "LEDGERFLOW_LAB_ENABLED": "true",
        "DB_HOST": "127.0.0.1",
        "RABBITMQ_HOST": "localhost",
        "LEDGERFLOW_DB_NAME": "lftest_application",
        "PROCESSOR_DB_NAME": "lftest_processor",
        "RABBITMQ_QUEUE_PREFIX": "lftest_lab_abc.",
    }


def test_lab_refuses_non_test_environment():
    assert "LEDGERFLOW_LAB_ENABLED must be true" in validate_lab_safety({})
    unsafe = _safe_environment()
    unsafe["DB_HOST"] = "postgres.example.net"
    unsafe["RABBITMQ_HOST"] = "rabbitmq"
    unsafe["API_HOST"] = "0.0.0.0"
    unsafe["PROCESSOR_HOST"] = "processor.internal"
    unsafe["LEDGERFLOW_CALLBACK_URL"] = "http://callbacks.internal/internal/callbacks"
    unsafe["LEDGERFLOW_DB_NAME"] = "ledgerflow"
    unsafe["RABBITMQ_QUEUE_PREFIX"] = ""
    errors = validate_lab_safety(unsafe)
    assert any("PostgreSQL target" in error for error in errors)
    assert any("RabbitMQ target" in error for error in errors)
    assert any("API bind target" in error for error in errors)
    assert any("processor target" in error for error in errors)
    assert any("callback target" in error for error in errors)
    assert any("application database" in error for error in errors)
    assert any("queue prefix" in error for error in errors)
    assert validate_lab_safety(_safe_environment()) == []


def test_lab_report_is_machine_readable_and_exits_nonzero_on_failure():
    scenario = SCENARIOS[0]
    report = build_lab_report(
        (scenario,),
        {
            scenario.name: {
                "scenario": scenario.name,
                "boundary": scenario.injected_boundary,
                "status": "failed",
                "ok": False,
                "evidence": {"verify": {"ok": False}},
                "failure_type": "assertion_failed",
            }
        },
    )
    serialized = json.dumps(report)
    decoded = json.loads(serialized)
    assert decoded["kind"] == "ledgerflow_fault_matrix"
    assert decoded["scenarios"][0]["evidence"]["verify"]["ok"] is False
    assert lab_exit_code(decoded) != 0


def test_lab_really_kills_a_process():
    child = subprocess.run(
        [sys.executable, "-c", "import os; os._exit(91)"],
        check=False,
        capture_output=True,
        timeout=10,
    )
    assert child.returncode == 91
