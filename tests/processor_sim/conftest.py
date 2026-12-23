"""Disposable PostgreSQL database created and removed by the session fixture."""

from __future__ import annotations

import os
import secrets
import subprocess
from collections.abc import Iterator
from pathlib import Path

import psycopg
import pytest
from dotenv import dotenv_values
from fastapi import FastAPI
from fastapi.testclient import TestClient

ROOT = Path(__file__).resolve().parents[2]
DB_NAME = f"lftest_{secrets.token_hex(5)}"
_old_env: dict[str, str | None] = {}
_dotenv = dotenv_values(ROOT / ".env")


def _admin_db() -> str:
    host = os.environ.get("DB_HOST", _dotenv.get("DB_HOST", "127.0.0.1"))
    port = os.environ.get("DB_PORT", _dotenv.get("DB_PORT", "5544"))
    password = os.environ.get("POSTGRES_PASSWORD", _dotenv["POSTGRES_PASSWORD"])
    return f"postgresql://postgres:{password}@{host}:{port}/postgres"


@pytest.fixture(scope="session", autouse=True)
def disposable_database() -> Iterator[None]:
    for key, value in _dotenv.items():
        if value is not None:
            _old_env.setdefault(key, os.environ.get(key))
            os.environ.setdefault(key, value)
    for key, value in {"PROCESSOR_DB_NAME": DB_NAME, "PROCESSOR_ADMIN_ENABLED": "true"}.items():
        _old_env.setdefault(key, os.environ.get(key))
        os.environ[key] = value
    try:
        with psycopg.connect(_admin_db(), autocommit=True) as connection:
            connection.execute(f'CREATE DATABASE "{DB_NAME}" OWNER processor_owner')
        subprocess.run(
            ["uv", "run", "processor-sim", "migrate"], cwd=ROOT, env=os.environ.copy(), check=True
        )
        yield
    finally:
        if not DB_NAME.startswith("lftest_"):
            raise RuntimeError("refusing to drop a database without the lftest_ prefix")
        try:
            from processor_sim.db import engine

            engine.dispose()
        except ImportError:
            pass
        with psycopg.connect(_admin_db(), autocommit=True) as connection:
            connection.execute(
                "SELECT pg_terminate_backend(pid) FROM pg_stat_activity WHERE datname = %s",
                (DB_NAME,),
            )
            connection.execute(f'DROP DATABASE IF EXISTS "{DB_NAME}"')
        for key, value in _old_env.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value


@pytest.fixture
def processor_app() -> FastAPI:
    from processor_sim.app import app

    return app


@pytest.fixture
def client(processor_app: FastAPI) -> Iterator[TestClient]:
    from processor_sim.config import get_settings

    settings = get_settings()
    settings.callback_connect_timeout = 0.1
    settings.callback_read_timeout = 0.1
    with TestClient(processor_app) as test_client:
        yield test_client


@pytest.fixture
def api_headers() -> dict[str, str]:
    from processor_sim.config import get_settings

    return {"Authorization": f"Bearer {get_settings().processor_api_token.get_secret_value()}"}


@pytest.fixture
def admin_headers() -> dict[str, str]:
    from processor_sim.config import get_settings

    return {"Authorization": f"Bearer {get_settings().processor_admin_token.get_secret_value()}"}
