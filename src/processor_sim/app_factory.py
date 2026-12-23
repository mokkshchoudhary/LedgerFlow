"""Application factory and callback worker lifecycle."""

from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
from threading import Event

from fastapi import FastAPI, Request
from opentelemetry.trace import SpanKind

from processor_sim.callbacks import callback_worker
from processor_sim.models import new_id
from processor_sim.observability import (
    configure_tracing,
    extract,
    reset_correlation,
    set_correlation,
    tracer,
)


@asynccontextmanager
async def lifespan(_: FastAPI):
    stop = Event()
    task = asyncio.create_task(asyncio.to_thread(asyncio.run, callback_worker(stop)))
    try:
        yield
    finally:
        stop.set()
        await task


def create_app() -> FastAPI:
    configure_tracing()
    app = FastAPI(title="Independent Processor Simulator", version="1.0", lifespan=lifespan)

    @app.middleware("http")
    async def trace_request(request: Request, call_next):
        correlation = request.headers.get("x-correlation-id") or new_id("cor")
        token = set_correlation(correlation)
        parent = extract(request.headers)
        try:
            with tracer().start_as_current_span(
                f"HTTP {request.method}",
                context=parent,
                kind=SpanKind.SERVER,
                attributes={"http.request.method": request.method},
                record_exception=False,
                set_status_on_exception=False,
            ) as span:
                response = await call_next(request)
                route = getattr(request.scope.get("route"), "path", None) or "unmatched"
                span.set_attribute("http.route", route)
                span.set_attribute("http.response.status_code", response.status_code)
                response.headers["X-Correlation-Id"] = correlation
                return response
        finally:
            reset_correlation(token)

    return app
