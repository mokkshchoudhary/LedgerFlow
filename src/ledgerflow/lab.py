"""Safe CLI entry points and report shaping for the local failure laboratory."""

from __future__ import annotations

import contextlib
import io
import ipaddress
import json
import os
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import urlsplit
from uuid import uuid4

from ledgerflow.config import Settings


@dataclass(frozen=True)
class LabScenario:
    name: str
    test_name: str
    injected_boundary: str
    evidence: tuple[str, ...]


SCENARIOS: tuple[LabScenario, ...] = (
    LabScenario(
        "api_disconnect_after_commit",
        "test_lab_api_disconnect_after_commit_returns_original_operation",
        "API process exits after PostgreSQL commit and before HTTP response",
        ("retry_response", "command_count", "outbox_count", "verify"),
    ),
    LabScenario(
        "broker_down_during_submission",
        "test_lab_broker_down_during_submission_publishes_after_recovery",
        "private loopback TCP proxy rejects RabbitMQ connections then forwards them",
        ("accepted_command", "outbox_before_recovery", "outbox_after_recovery", "verify"),
    ),
    LabScenario(
        "relay_killed_after_confirm",
        "test_lab_relay_killed_after_confirm_yields_one_operation",
        "relay process exits after publisher confirm and before outbox mark",
        ("process_exit_code", "provider_operations", "journals", "verify"),
    ),
    LabScenario(
        "worker_killed_after_capture",
        "test_lab_worker_killed_after_capture_converges_to_one_journal",
        "worker process exits after provider acceptance and before local commit",
        ("process_exit_code", "provider_operations", "journals", "verify"),
    ),
    LabScenario(
        "delayed_duplicate_callbacks",
        "test_lab_delayed_and_duplicate_callbacks_never_regress",
        "delayed terminal callback plus duplicate and stale progress deliveries",
        ("operation_status", "callback_deliveries", "journal_count", "verify"),
    ),
    LabScenario(
        "refunds_compete_with_payout",
        "test_lab_two_refunds_and_payout_never_overspend",
        "concurrent refund and payout reservations contend for one payable balance",
        ("accepted_reservations", "available_minor", "overspend_count", "verify"),
    ),
    LabScenario(
        "poison_message_redrive",
        "test_lab_poison_message_then_redrive_posts_nothing_twice",
        "provider outage exhausts bounded attempts before audited redrive",
        ("attempt_count", "dead_letter_count", "redrive_audits", "journals", "verify"),
    ),
    LabScenario(
        "corrupted_statement_correction",
        "test_lab_corrupted_statement_then_correction_keeps_journals",
        "wrong provider amount is preserved beside a corrected later revision",
        ("statement_revisions", "exception_difference_minor", "journal_delta", "verify"),
    ),
)
SCENARIO_BY_NAME = {scenario.name: scenario for scenario in SCENARIOS}


def _is_loopback(host: str) -> bool:
    if host.lower() == "localhost":
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def validate_lab_safety(environ: dict[str, str] | None = None) -> list[str]:
    """Refuse to run unless opt-in, all service hosts are loopback, and targets use lftest names."""
    values = os.environ if environ is None else environ
    errors: list[str] = []
    if values.get("LEDGERFLOW_LAB_ENABLED", "").lower() != "true":
        errors.append("LEDGERFLOW_LAB_ENABLED must be true")
    settings = Settings()
    db_host = values.get("DB_HOST", settings.db_host)
    rabbit_host = values.get("RABBITMQ_HOST", settings.rabbitmq_host)
    api_host = values.get("API_HOST", settings.api_host)
    processor_base = values.get("PROCESSOR_BASE_URL", settings.processor_base_url)
    processor_host = values.get("PROCESSOR_HOST", urlsplit(processor_base).hostname or "")
    callback_url = values.get("LEDGERFLOW_CALLBACK_URL", settings.ledgerflow_callback_url)
    callback_host = urlsplit(callback_url).hostname or ""
    app_database = values.get("LEDGERFLOW_DB_NAME", settings.ledgerflow_db_name)
    processor_database = values.get("PROCESSOR_DB_NAME", settings.processor_db_name)
    if not _is_loopback(db_host):
        errors.append("PostgreSQL target must resolve to a literal loopback address or localhost")
    if not _is_loopback(rabbit_host):
        errors.append("RabbitMQ target must be loopback")
    if not _is_loopback(api_host):
        errors.append("API bind target must be loopback")
    if not _is_loopback(processor_host):
        errors.append("processor target must be loopback")
    if not _is_loopback(callback_host):
        errors.append("callback target must be loopback")
    if not app_database.startswith("lftest_"):
        # The runtime creates fresh databases with this prefix; rejecting the configured base
        # prevents accidental reuse if a future runner regresses to the configured database.
        errors.append("configured application database must use the lftest_ prefix")
    if not processor_database.startswith("lftest_"):
        errors.append("configured processor database must use the lftest_ prefix")
    prefix = values.get("RABBITMQ_QUEUE_PREFIX", "")
    if not prefix.startswith("lftest_"):
        errors.append("RabbitMQ queue prefix must use the lftest_ prefix")
    return errors


@dataclass
class _PytestResultCollector:
    expected: dict[str, LabScenario]
    results: dict[str, dict[str, Any]] = field(default_factory=dict)

    def pytest_runtest_logreport(self, report) -> None:
        if report.when != "call":
            return
        test_name = report.nodeid.rsplit("::", 1)[-1]
        scenario = next(
            (item for item in self.expected.values() if item.test_name == test_name), None
        )
        if scenario is None:
            return
        evidence: dict[str, Any] = {}
        for key, value in report.user_properties:
            if key == "lab_evidence":
                try:
                    parsed = json.loads(str(value))
                    if isinstance(parsed, dict):
                        evidence = parsed
                except (TypeError, ValueError):
                    evidence = {"evidence_error": "invalid_structured_evidence"}
        self.results[scenario.name] = {
            "scenario": scenario.name,
            "boundary": scenario.injected_boundary,
            "status": "passed" if report.passed else "failed",
            "ok": bool(report.passed),
            "evidence": evidence,
            **({"failure_type": "assertion_failed"} if report.failed else {}),
        }


def build_lab_report(
    selected: tuple[LabScenario, ...],
    results: dict[str, dict[str, Any]],
    *,
    safety_errors: list[str] | None = None,
) -> dict[str, Any]:
    """Create a stable machine-readable matrix; missing tests count as failures."""
    errors = safety_errors or []
    rows = []
    for scenario in selected:
        result = results.get(scenario.name)
        if result is None:
            result = {
                "scenario": scenario.name,
                "boundary": scenario.injected_boundary,
                "status": "failed",
                "ok": False,
                "evidence": {},
                "failure_type": "scenario_not_observed",
            }
        rows.append(result)
    return {
        "kind": "ledgerflow_fault_matrix",
        "version": 1,
        "ok": not errors and all(item["ok"] for item in rows),
        "safety_errors": errors,
        "scenarios": rows,
    }


def lab_exit_code(report: dict[str, Any]) -> int:
    return 0 if report.get("ok") is True else 1


def run_lab(selected: tuple[LabScenario, ...]) -> tuple[dict[str, Any], int]:
    """Run the same integration scenarios that pytest runs, one isolated test at a time."""
    suffix = uuid4().hex[:10]
    os.environ["LEDGERFLOW_DB_NAME"] = f"lftest_labapp_{suffix}"
    os.environ["PROCESSOR_DB_NAME"] = f"lftest_labproc_{suffix}"
    os.environ["RABBITMQ_QUEUE_PREFIX"] = f"lftest_lab_{suffix}."
    os.environ.pop("OTEL_EXPORTER_OTLP_ENDPOINT", None)
    safety_errors = validate_lab_safety()
    if safety_errors:
        report = build_lab_report(selected, {}, safety_errors=safety_errors)
        return report, 2

    os.environ["LEDGERFLOW_TEST_MODE"] = "true"
    expression = " or ".join(item.test_name for item in selected)
    collector = _PytestResultCollector({item.name: item for item in selected})
    output = io.StringIO()
    with contextlib.redirect_stdout(output), contextlib.redirect_stderr(output):
        import pytest

        status = pytest.main(
            ["-q", "tests/integration/test_milestone_six_lab.py", "-k", expression],
            plugins=[collector],
        )
    report = build_lab_report(selected, collector.results)
    if int(status) != 0:
        report["pytest_exit_code"] = int(status)
    return report, lab_exit_code(report)
