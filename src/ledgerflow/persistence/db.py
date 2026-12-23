from collections.abc import Iterator

from sqlalchemy import create_engine, text
from sqlalchemy.engine import Engine
from sqlalchemy.orm import Session, sessionmaker

from ledgerflow.config import Settings, get_settings


def make_engine(settings: Settings | None = None, *, role: str = "app") -> Engine:
    selected = settings or get_settings()
    return create_engine(
        selected.database_url(role),
        pool_pre_ping=True,
        pool_size=selected.database_pool_size,
        max_overflow=selected.database_pool_overflow,
        pool_timeout=5,
        connect_args={
            "connect_timeout": 5,
            # Only the application waits for business rows; migrations may need longer.
            **(
                {"options": f"-c lock_timeout={selected.database_lock_timeout_ms}"}
                if role == "app"
                else {}
            ),
        },
    )


def make_session_factory(engine: Engine | None = None) -> sessionmaker[Session]:
    return sessionmaker(bind=engine or make_engine(), expire_on_commit=False)


def get_session() -> Iterator[Session]:
    session = make_session_factory()()
    try:
        yield session
    finally:
        session.close()


def database_ready(session: Session) -> bool:
    session.execute(text("SELECT 1"))
    return True
