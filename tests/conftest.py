import os
from collections.abc import Iterator
from pathlib import Path
from uuid import uuid4

import psycopg
import pytest
from alembic import command
from alembic.config import Config
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from ledgerflow.auth.keys import issue_key
from ledgerflow.config import get_settings
from ledgerflow.ids import new_id
from ledgerflow.persistence.models import ApiKey, Merchant, Organisation


def pytest_configure(config: pytest.Config) -> None:
    config.addinivalue_line("markers", "slow: starts real processes or exercises recovery timing")


def pytest_report_header(config: pytest.Config) -> str | None:
    if any("property" in argument for argument in config.args):
        return (
            "LedgerFlow saved Hypothesis failure seeds: "
            "history_model=1042 cross_merchant=2250 concurrent_history=6107 fee_rounding=756"
        )
    return None


def _superuser(settings) -> psycopg.Connection:
    return psycopg.connect(
        host=settings.db_host,
        port=settings.db_port,
        user="postgres",
        password=settings.postgres_password.get_secret_value(),
        dbname="postgres",
        autocommit=True,
    )


def _create_disposable(settings, template: str | None = None) -> str:
    name = "lftest_" + uuid4().hex[:12]
    clone = f' TEMPLATE "{template}"' if template else ""
    with _superuser(settings) as connection:
        connection.execute(f'CREATE DATABASE "{name}" OWNER ledgerflow_owner{clone}')
        # Database-level grants are not copied from a template.
        connection.execute(f'GRANT CONNECT ON DATABASE "{name}" TO ledgerflow_app')
    return name


def _drop_disposable(name: str, settings) -> None:
    if not name.startswith("lftest_"):
        raise RuntimeError("Refusing to drop a non-test database")
    with _superuser(settings) as connection:
        connection.execute(f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)')


@pytest.fixture(scope="session")
def migrated_template() -> Iterator[tuple[str, object]]:
    """One database with the real migrations applied. Tests only ever clone it."""
    settings = get_settings()
    name = _create_disposable(settings)
    try:
        os.environ["LEDGERFLOW_MIGRATION_URL"] = settings.database_url("owner", name)
        root = Path(__file__).parents[1]
        command.upgrade(Config(str(root / "migrations" / "application" / "alembic.ini")), "head")
        yield name, settings
    finally:
        _drop_disposable(name, settings)


@pytest.fixture
def disposable_database(migrated_template) -> Iterator[tuple[str, object]]:
    """A private database per test, so row counts and background processes never mix."""
    template, settings = migrated_template
    name = _create_disposable(settings, template)
    try:
        yield name, settings
    finally:
        _drop_disposable(name, settings)


@pytest.fixture
def db(disposable_database):
    name, settings = disposable_database
    engine = create_engine(settings.database_url("app", name), pool_pre_ping=True)
    factory = sessionmaker(engine, expire_on_commit=False)
    with factory.begin() as session:
        org = Organisation(id=new_id("org"), name="Test org")
        session.add(org)
        session.flush()
        merchant = Merchant(id=new_id("mer"), organisation_id=org.id, name="Test merchant")
        raw, digest = issue_key()
        session.add(merchant)
        session.flush()
        session.add(
            ApiKey(
                id=new_id("key"),
                organisation_id=org.id,
                merchant_id=merchant.id,
                key_digest=digest,
                scopes=["payments:write", "payments:read", "ledger:read"],
            )
        )
    yield {
        "engine": engine,
        "factory": factory,
        "org": org.id,
        "merchant": merchant.id,
        "key": raw,
        "settings": settings,
        "database": name,
    }
    engine.dispose()
