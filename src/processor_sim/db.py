"""Database engine and session lifecycle."""

from collections.abc import Iterator

from sqlalchemy import create_engine
from sqlalchemy.orm import Session, sessionmaker

from processor_sim.config import get_settings


def make_engine(url: str | None = None):
    return create_engine(url or get_settings().database_url(), pool_pre_ping=True)


engine = make_engine()
SessionLocal = sessionmaker(bind=engine, expire_on_commit=False, autoflush=False)


def session_scope() -> Iterator[Session]:
    with SessionLocal() as session:
        try:
            yield session
        finally:
            session.close()
