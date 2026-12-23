"""Optional OTLP tracing and explicit W3C context propagation."""

from __future__ import annotations

import logging
import os
from collections.abc import Mapping
from contextlib import AbstractContextManager
from typing import Any

from opentelemetry import context as otel_context
from opentelemetry import trace
from opentelemetry.context import Context
from opentelemetry.exporter.otlp.proto.http.trace_exporter import OTLPSpanExporter
from opentelemetry.sdk.resources import Resource
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import BatchSpanProcessor
from opentelemetry.trace import Link, SpanContext, SpanKind
from opentelemetry.trace.propagation.tracecontext import TraceContextTextMapPropagator

_provider: TracerProvider | None = None
_service_name = "ledgerflow"
_propagator = TraceContextTextMapPropagator()


def configure_tracing(service_name: str) -> TracerProvider:
    """Set up one process-local provider; export is asynchronous and opt-in."""
    global _provider, _service_name
    _service_name = service_name
    if _provider is not None:
        return _provider
    provider = TracerProvider(resource=Resource.create({"service.name": service_name}))
    endpoint = os.getenv("OTEL_EXPORTER_OTLP_ENDPOINT", "").strip()
    if endpoint:
        endpoint = endpoint.rstrip("/")
        if not endpoint.endswith("/v1/traces"):
            endpoint += "/v1/traces"
        # The batch processor has its own thread, so a missing collector costs requests nothing.
        # The collector belongs to an optional Compose profile: its absence is not worth a log line.
        logging.getLogger("opentelemetry.exporter").setLevel(logging.CRITICAL)
        exporter = OTLPSpanExporter(endpoint=endpoint, timeout=2)
        provider.add_span_processor(
            BatchSpanProcessor(
                exporter,
                schedule_delay_millis=500,
                max_queue_size=512,
                max_export_batch_size=64,
                export_timeout_millis=2500,
            )
        )
    _provider = provider
    return provider


def tracer(name: str | None = None):
    if _provider is None:
        configure_tracing(_service_name)
    assert _provider is not None
    return _provider.get_tracer(name or _service_name)


def extract_trace_context(carrier: Mapping[str, Any] | None) -> Context:
    normalized = {str(key).lower(): str(value) for key, value in (carrier or {}).items()}
    return _propagator.extract(normalized)


def current_trace_context() -> dict[str, str]:
    carrier: dict[str, str] = {}
    _propagator.inject(carrier)
    return {key: value for key, value in carrier.items() if key in {"traceparent", "tracestate"}}


def context_from_current() -> Context:
    return extract_trace_context(current_trace_context())


def span_context_from_carrier(carrier: Mapping[str, Any] | None) -> SpanContext | None:
    span_context = trace.get_current_span(extract_trace_context(carrier)).get_span_context()
    return span_context if span_context.is_valid else None


def linked_context(carrier: Mapping[str, Any] | None) -> list[Link]:
    span_context = span_context_from_carrier(carrier)
    return [Link(span_context)] if span_context is not None else []


def span_trace_id(span: trace.Span | None = None) -> str | None:
    selected = span or trace.get_current_span()
    context = selected.get_span_context()
    return f"{context.trace_id:032x}" if context.is_valid else None


def start_span(
    name: str,
    *,
    parent: Context | None = None,
    links: list[Link] | None = None,
    kind: SpanKind = SpanKind.INTERNAL,
    attributes: dict[str, str | int | bool] | None = None,
) -> AbstractContextManager[trace.Span]:
    selected_parent = parent if parent is not None else otel_context.get_current()
    return tracer().start_as_current_span(
        name,
        context=selected_parent,
        links=links or [],
        kind=kind,
        attributes=attributes,
        record_exception=False,
        set_status_on_exception=False,
    )


def make_linked_span(
    name: str,
    origin: Mapping[str, Any] | None,
    *,
    attributes: dict[str, str | int | bool] | None = None,
) -> AbstractContextManager[trace.Span]:
    """Start a new trace and link it to the operation that caused a retry/redrive."""
    return start_span(name, parent=Context(), links=linked_context(origin), attributes=attributes)


def inject_current(carrier: dict[str, Any]) -> dict[str, Any]:
    _propagator.inject(carrier)
    return carrier
