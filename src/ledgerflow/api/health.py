from pathlib import Path

# ruff: noqa: B008
from alembic.config import Config
from alembic.script import ScriptDirectory
from fastapi import APIRouter, Depends
from fastapi.responses import JSONResponse
from sqlalchemy import text
from sqlalchemy.orm import Session

from ledgerflow.api.deps import session_dep
from ledgerflow.api.schemas import Health
from ledgerflow.persistence.db import database_ready

router = APIRouter(tags=["health"])


@router.get(
    "/health/live",
    response_model=Health,
    operation_id="healthLive",
    responses={503: {"model": Health, "description": "Service unavailable"}},
    openapi_extra={"examples": {"live": {"value": {"status": "live"}}}},
)
async def live():  # Runs on the event loop, so busy request threads cannot delay it.
    return {"status": "live"}


def migration_head() -> str:
    config = Config(str(Path(__file__).parents[3] / "migrations" / "application" / "alembic.ini"))
    head = ScriptDirectory.from_config(config).get_current_head()
    if head is None:
        raise RuntimeError("Application migrations have no head")
    return head


@router.get(
    "/health/ready",
    response_model=Health,
    operation_id="healthReady",
    responses={503: {"model": Health, "description": "Database or migrations not ready"}},
    openapi_extra={"examples": {"ready": {"value": {"status": "ready"}}}},
)
def ready(session: Session = Depends(session_dep)):
    try:
        database_ready(session)
        revision = session.execute(
            text("SELECT version_num FROM alembic_version")
        ).scalar_one_or_none()
        if revision != migration_head():
            return JSONResponse(
                {"status": "not_ready", "reason": "migration_head_mismatch"}, status_code=503
            )
    except Exception:
        return JSONResponse({"status": "not_ready"}, status_code=503)
    return {"status": "ready"}
