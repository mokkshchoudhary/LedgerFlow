from concurrent.futures import ThreadPoolExecutor
from threading import BoundedSemaphore

import anyio
from fastapi import FastAPI
from fastapi.responses import JSONResponse
from starlette.exceptions import HTTPException as StarletteHTTPException

from ledgerflow.api.activity import router as activity_router
from ledgerflow.api.auth import router as auth_router
from ledgerflow.api.callbacks import router as callbacks_router
from ledgerflow.api.dashboard import router as dashboard_router
from ledgerflow.api.demo import router as demo_router
from ledgerflow.api.errors import RequestContextAndLimit, error_payload, install_error_handlers
from ledgerflow.api.events import router as events_router
from ledgerflow.api.financial import router as financial_router
from ledgerflow.api.health import router as health_router
from ledgerflow.api.ledger import router as ledger_router
from ledgerflow.api.metrics import router as metrics_router
from ledgerflow.api.operations import router as operations_router
from ledgerflow.api.payments import router as payments_router
from ledgerflow.api.reconciliation import router as reconciliation_router
from ledgerflow.api.settings import router as settings_router
from ledgerflow.config import Settings, get_settings
from ledgerflow.observability.logging import register_settings_secrets
from ledgerflow.observability.metrics import ApiMetrics
from ledgerflow.observability.tracing import configure_tracing
from ledgerflow.persistence.db import make_engine, make_session_factory


def create_app(settings: Settings | None = None, session_factory=None) -> FastAPI:
    selected = settings or get_settings()
    if not selected.ledgerflow_demo_enabled:
        selected = selected.model_copy(update={"processor_admin_token": None})
    factory = session_factory or make_session_factory(make_engine(selected))
    configure_tracing("ledgerflow-api")
    register_settings_secrets(selected)
    app = FastAPI(title="LedgerFlow API", version="1.0.0")
    app.state.settings = selected
    app.state.session_factory = factory
    app.state.metrics = ApiMetrics(factory, selected)
    app.state.event_stream_gate = BoundedSemaphore(selected.event_stream_capacity)
    app.include_router(demo_router)
    if selected.ledgerflow_demo_enabled:
        app.state.demo_executor = ThreadPoolExecutor(
            max_workers=3, thread_name_prefix="ledgerflow-demo"
        )

        @app.on_event("shutdown")
        def stop_demo_executor() -> None:
            app.state.demo_executor.shutdown(wait=True, cancel_futures=False)

    install_error_handlers(app)

    @app.on_event("startup")
    async def configure_sync_workers() -> None:
        limiter = anyio.to_thread.current_default_thread_limiter()
        limiter.total_tokens = selected.sync_threadpool_tokens
        app.state.sync_worker_limiter = limiter

    @app.exception_handler(StarletteHTTPException)
    def starlette_http_error(request, exc):
        return JSONResponse(
            error_payload(
                request,
                "not_found"
                if exc.status_code == 404
                else "method_not_allowed"
                if exc.status_code == 405
                else "request_failed",
                "Resource was not found."
                if exc.status_code == 404
                else "Method is not allowed for this route."
                if exc.status_code == 405
                else "Request could not be completed.",
            ),
            status_code=exc.status_code,
            headers=exc.headers,
        )

    app.add_middleware(RequestContextAndLimit, metrics=app.state.metrics)
    app.include_router(metrics_router)
    app.include_router(health_router)
    app.include_router(callbacks_router)
    app.include_router(dashboard_router)
    app.include_router(payments_router)
    app.include_router(operations_router)
    app.include_router(ledger_router)
    app.include_router(financial_router)
    app.include_router(reconciliation_router)
    app.include_router(activity_router)
    app.include_router(settings_router)
    app.include_router(events_router)
    app.include_router(auth_router)
    return app
