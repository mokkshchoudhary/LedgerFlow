"""Pure report and safety helpers shared by benchmark code and tests."""

from __future__ import annotations

import ipaddress
from typing import Any


def _loopback(host: str) -> bool:
    if host.lower() == "localhost":
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def validate_benchmark_safety(
    *,
    database_host: str,
    broker_host: str,
    application_database: str,
    processor_database: str,
    queue_prefix: str,
) -> None:
    """Raise before side effects unless every benchmark resource is local and test-prefixed."""
    errors = []
    if not _loopback(database_host):
        errors.append("PostgreSQL host must be loopback")
    if not _loopback(broker_host):
        errors.append("RabbitMQ host must be loopback")
    if not application_database.startswith("lftest_"):
        errors.append("application database must use the lftest_ prefix")
    if not processor_database.startswith("lftest_"):
        errors.append("processor database must use the lftest_ prefix")
    if not queue_prefix.startswith("lftest_"):
        errors.append("RabbitMQ queue prefix must use the lftest_ prefix")
    if errors:
        raise ValueError("; ".join(errors))


def percentile(values: list[float], percentile_value: float) -> float | None:
    if not values:
        return None
    ordered = sorted(values)
    rank = max(1, min(len(ordered), int((percentile_value / 100) * len(ordered) + 0.999999)))
    return round(ordered[rank - 1], 3)


def latency_summary(values: list[float]) -> dict[str, float | None]:
    return {
        "p50_ms": percentile(values, 50),
        "p95_ms": percentile(values, 95),
        "p99_ms": percentile(values, 99),
    }


def build_load_report(
    *,
    requested_orders: int,
    attempts: int,
    acceptance_latencies_ms: list[float],
    accepted_orders: int,
    unique_operations: int,
    provider_operations: int,
    provider_successes: int,
    journals: int,
    failures: int,
    duplicate_http_attempts: int,
    duplicate_callback_deliveries: int,
    duplicate_message_deliveries: int,
    backlog: int,
    unresolved: int,
    terminal_latencies_ms: list[float],
    duration_seconds: float,
    drain_seconds: float,
    stopped_reason: str | None,
    metadata: dict[str, Any],
) -> dict[str, Any]:
    """Report only measured records and make integrity failures dominate performance."""
    terminal_orders = provider_successes + failures
    duplicate_total = (
        duplicate_http_attempts + duplicate_callback_deliveries + duplicate_message_deliveries
    )
    lost_operations = max(accepted_orders - unique_operations, 0)
    unaccounted_accepted = accepted_orders - terminal_orders - unresolved
    checks = {
        "accepted_orders_have_one_operation": unique_operations == accepted_orders,
        "every_operation_reached_provider": provider_operations == accepted_orders,
        "requested_workload_reached": accepted_orders == requested_orders,
        "every_accepted_order_accounted": unaccounted_accepted == 0,
        "no_duplicate_economic_effects": journals == provider_successes,
        "no_backlog_after_drain": backlog == 0,
        "no_unresolved_outcomes": unresolved == 0,
        "no_lost_operations": lost_operations == 0,
    }
    elapsed = max(duration_seconds, 0.001)
    return {
        "kind": "ledgerflow_load_result",
        "version": 1,
        "ok": all(checks.values()),
        "requested_orders": requested_orders,
        "orders_reached": accepted_orders,
        "attempts": attempts,
        "unique_operations": unique_operations,
        "provider_operations": provider_operations,
        "provider_successes": provider_successes,
        "journals": journals,
        "failures": failures,
        "duplicates": duplicate_total,
        "duplicate_breakdown": {
            "matching_retry_attempts": duplicate_http_attempts,
            "callback_deliveries": duplicate_callback_deliveries,
            "message_deliveries": duplicate_message_deliveries,
        },
        "backlog": backlog,
        "drain_seconds": round(max(drain_seconds, 0.0), 3),
        "unresolved": unresolved,
        "terminal_orders": terminal_orders,
        "throughput_orders_per_second": round(terminal_orders / elapsed, 3),
        "acceptance_latency_ms": latency_summary(acceptance_latencies_ms),
        "time_to_terminal_ms": latency_summary(terminal_latencies_ms),
        "duration_seconds": round(max(duration_seconds, 0.0), 3),
        "stopped_reason": stopped_reason,
        "extrapolated": False,
        "integrity_checks": checks,
        "integrity": {
            "lost_operations": lost_operations,
            "unaccounted_accepted": unaccounted_accepted,
            "duplicate_economic_effects": max(journals - provider_successes, 0),
            "successes_without_journal": max(provider_successes - journals, 0),
        },
        "metadata": metadata,
    }


def markdown_report(report: dict[str, Any]) -> str:
    """Render a compact handoff table from measured JSON values."""
    acceptance = report["acceptance_latency_ms"]
    terminal = report["time_to_terminal_ms"]
    acceptance_values = " / ".join(str(acceptance[key]) for key in ("p50_ms", "p95_ms", "p99_ms"))
    terminal_values = " / ".join(str(terminal[key]) for key in ("p50_ms", "p95_ms", "p99_ms"))
    lines = [
        "# LedgerFlow load result",
        "",
        "| Measure | Observed |",
        "| --- | ---: |",
        f"| Attempts | {report['attempts']} |",
        f"| Unique operations | {report['unique_operations']} |",
        f"| Provider successes | {report['provider_successes']} |",
        f"| Journals | {report['journals']} |",
        f"| Failures | {report['failures']} |",
        f"| Duplicates | {report['duplicates']} |",
        f"| Backlog | {report['backlog']} |",
        f"| Drain time | {report['drain_seconds']} s |",
        f"| Unresolved | {report['unresolved']} |",
        f"| Throughput | {report['throughput_orders_per_second']} orders/s |",
        f"| Acceptance p50 / p95 / p99 | {acceptance_values} ms |",
        f"| Time to terminal p50 / p95 / p99 | {terminal_values} ms |",
        "",
        f"Reached {report['orders_reached']} of {report['requested_orders']} requested orders; "
        "extrapolated: no.",
        f"Result: {'PASS' if report['ok'] else 'FAIL'}.",
        "",
    ]
    return "\n".join(lines)
