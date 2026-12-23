"""Command line entry point for processor-sim."""

from __future__ import annotations

import argparse

from alembic import command
from alembic.config import Config
from sqlalchemy import create_engine, text

from processor_sim.config import MigrationSettings, get_settings


def main() -> None:
    parser = argparse.ArgumentParser(prog="processor-sim")
    sub = parser.add_subparsers(dest="command", required=True)
    serve = sub.add_parser("serve", help="run the local processor HTTP service")
    serve.add_argument("--host")
    serve.add_argument("--port", type=int)
    migrate = sub.add_parser("migrate", help="apply processor database migrations")
    migrate.add_argument("--revision", default="head")
    args = parser.parse_args()
    if args.command == "serve":
        import uvicorn

        config = get_settings()
        from processor_sim.observability import configure_logging

        configure_logging(config)
        uvicorn.run(
            "processor_sim.app:app",
            host=args.host or config.processor_host,
            port=args.port or config.processor_port,
            log_level="info",
            http="processor_sim.protocol:ProcessorH11Protocol",
            log_config=None,
        )
    elif args.command == "migrate":
        alembic = Config("migrations/processor/alembic.ini")
        command.upgrade(alembic, args.revision)
        if args.revision == "head":
            owner_engine = create_engine(MigrationSettings().database_url())  # type: ignore[call-arg]
            with owner_engine.begin() as connection:
                connection.execute(text("GRANT SELECT ON alembic_version TO processor_app"))
            owner_engine.dispose()


if __name__ == "__main__":
    main()
