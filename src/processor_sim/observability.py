"""Processor-local tracing and redacted JSON logging."""

from __future__ import annotations

import json
import logging
import os
import re
from collections.abc import Mapping
from contextvars import ContextVar, Token
from datetime import UTC, datetime

from opentelemetry import trace
from opentelemetry.context import Context
from opentelemetry.exporter.otlp.proto.http.trace_exporter import OTLPSpanExporter
from opentelemetry.sdk.resources import Resource
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import BatchSpanProcessor
from opentelemetry.trace import Link
from opentelemetry.trace.propagation.tracecontext import TraceContextTextMapPropagator

_provider: TracerProvider | None = None
_propagator = TraceContextTextMapPropagator()
_correlation: ContextVar[str | None] = ContextVar("processor_correlation_id", default=None)
_secrets: set[str] = set()
_secret_pattern = re.compile(
    r"(?i)\b(authorization|cookie|password|api[-_ ]?key)\b\s*[:=]\s*[^\r\n,;]+"
)


def configure_tracing() -> TracerProvider:
    global _provider
    if _provider is not None:
        return _provider
    provider = TracerProvider(resource=Resource.create({"service.name": "processor-sim"}))
    endpoint = os.getenv("OTEL_EXPORTER_OTLP_ENDPOINT", "").strip()
    if endpoint:
        endpoint = endpoint.rstrip("/")
        if not endpoint.endswith("/v1/traces"):
            endpoint += "/v1/traces"
        # The collector belongs to an optional Compose profile: its absence is not worth a log line.
        logging.getLogger("opentelemetry.exporter").setLevel(logging.CRITICAL)
        provider.add_span_processor(
            BatchSpanProcessor(
                OTLPSpanExporter(endpoint=endpoint, timeout=2),
                schedule_delay_millis=500,
                max_queue_size=512,
                max_export_batch_size=64,
                export_timeout_millis=2500,
            )
        )
    _provider = provider
    return provider


def tracer():
    return configure_tracing().get_tracer("processor-sim")


def extract(carrier: Mapping[str, object] | None) -> Context:
    normalized = {str(key).lower(): str(value) for key, value in (carrier or {}).items()}
    return _propagator.extract(normalized)


def inject(carrier: dict[str, object]) -> dict[str, object]:
    _propagator.inject(carrier)
    return carrier


def current_context() -> dict[str, str]:
    carrier: dict[str, str] = {}
    _propagator.inject(carrier)
    return {key: value for key, value in carrier.items() if key in {"traceparent", "tracestate"}}


def link(carrier: Mapping[str, object] | None) -> list[Link]:
    context = trace.get_current_span(extract(carrier)).get_span_context()
    return [Link(context)] if context.is_valid else []


def set_correlation(value: str) -> Token[str | None]:
    return _correlation.set(value)


def reset_correlation(token: Token[str | None]) -> None:
    _correlation.reset(token)


def register_secrets(settings: object) -> None:
    for name in getattr(type(settings), "model_fields", {}):
        value = getattr(settings, name, None)
        getter = getattr(value, "get_secret_value", None)
        if callable(getter) and getter():
            _secrets.add(getter())


class JsonFormatter(logging.Formatter):
    def format(self, record: logging.LogRecord) -> str:
        text = _secret_pattern.sub("[REDACTED]", record.getMessage())
        for secret in sorted(_secrets, key=len, reverse=True):
            text = text.replace(secret, "[REDACTED]")
        span_context = trace.get_current_span().get_span_context()
        data = {
            "timestamp": datetime.now(UTC).isoformat().replace("+00:00", "Z"),
            "level": record.levelname.lower(),
            "component": getattr(record, "component", "processor-sim"),
            "logger": record.name,
            "message": text,
            "trace_id": f"{span_context.trace_id:032x}" if span_context.is_valid else None,
            "correlation_id": getattr(record, "correlation_id", None) or _correlation.get(),
        }
        exception_type = getattr(record, "exception_type", None)
        if exception_type:
            data["exception_type"] = exception_type
        return json.dumps(data, separators=(",", ":"))


def configure_logging(settings: object) -> None:
    register_secrets(settings)
    root = logging.getLogger()
    root.handlers.clear()
    handler = logging.StreamHandler()
    handler.setFormatter(JsonFormatter())
    root.addHandler(handler)
    root.setLevel(logging.INFO)
    logging.getLogger("httpx").setLevel(logging.WARNING)
