import argparse
import json
import os
import sys
import tempfile
from datetime import UTC, datetime
from pathlib import Path

import httpx
from alembic import command
from alembic.config import Config
from sqlalchemy import select

from ledgerflow.auth.keys import issue_key
from ledgerflow.auth.users import password_hash, verify_password
from ledgerflow.config import Settings, get_settings
from ledgerflow.ids import new_id
from ledgerflow.observability.heartbeat import (
    COMPONENTS,
    DEFAULT_MAX_AGE_SECONDS,
    inspect_heartbeat,
)
from ledgerflow.observability.logging import configure_logging
from ledgerflow.persistence.db import make_engine, make_session_factory
from ledgerflow.persistence.models import Account, ApiKey, Membership, Merchant, Organisation, User


def _migrate() -> None:
    settings = get_settings("migrate")
    url = settings.database_url("owner")
    os.environ["LEDGERFLOW_MIGRATION_URL"] = url
    config = Config(str(Path(__file__).parents[3] / "migrations" / "application" / "alembic.ini"))
    command.upgrade(config, "head")


def _verify(args: argparse.Namespace) -> int:
    """Check ledger invariants in one repeatable-read, read-only snapshot."""
    from sqlalchemy.exc import SQLAlchemyError

    from ledgerflow.persistence.models import Merchant
    from ledgerflow.verification import add_demo_checks, build_report

    try:
        engine = make_engine(get_settings("bootstrap"))
        try:
            with make_session_factory(engine)() as session:
                session.connection().exec_driver_sql(
                    "SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY"
                )
                if args.merchant and session.get(Merchant, args.merchant) is None:
                    print("Unknown merchant", file=sys.stderr)
                    return 2
                report = build_report(session, args.merchant)
                if args.demo:
                    add_demo_checks(session, report, get_settings("bootstrap"))
        finally:
            engine.dispose()
    except (SQLAlchemyError, OSError, ValueError) as exc:
        print(f"Database unavailable: {type(exc).__name__}", file=sys.stderr)
        return 2
    if args.json:
        print(json.dumps(report, separators=(",", ":")))
    else:
        for check in report["checks"]:
            result = "PASS" if check["ok"] else "FAIL"
            print(f"{check['name']:<27}  {result}  {check['violations']}")
        print(f"Overall: {'PASS' if report['ok'] else 'FAIL'}")
    return 0 if report["ok"] else 1


def _bootstrap(args: argparse.Namespace) -> int:
    if getattr(args, "demo", False):
        return _bootstrap_demo(args)
    settings = get_settings("bootstrap")
    factory = make_session_factory(make_engine(settings))
    raw, digest = issue_key()
    with factory.begin() as session:
        org = session.scalar(select(Organisation).where(Organisation.name == args.org))
        if org is None:
            org = Organisation(id=new_id("org"), name=args.org)
            session.add(org)
            session.flush()
        merchant = session.scalar(
            select(Merchant).where(
                Merchant.organisation_id == org.id, Merchant.name == args.merchant
            )
        )
        if merchant is None:
            merchant = Merchant(id=new_id("mer"), organisation_id=org.id, name=args.merchant)
            session.add(merchant)
            session.flush()
            for code, kind in (
                ("provider_clearing", "asset"),
                ("merchant_payable", "liability"),
                ("platform_fee_revenue", "revenue"),
            ):
                session.add(
                    Account(
                        id=new_id("acct"),
                        organisation_id=org.id,
                        merchant_id=merchant.id,
                        currency="GBP",
                        code=code,
                        account_type=kind,
                    )
                )
        creator_id = session.scalar(
            select(Membership.user_id)
            .where(Membership.merchant_id == merchant.id, Membership.revoked_at.is_(None))
            .order_by(Membership.id)
            .limit(1)
        )
        session.add(
            ApiKey(
                id=new_id("key"),
                organisation_id=org.id,
                merchant_id=merchant.id,
                key_digest=digest,
                created_by_user_id=creator_id,
                scopes=[
                    "payments:write",
                    "payments:read",
                    "refunds:write",
                    "payouts:write",
                    "ledger:read",
                ],
            )
        )
    print(
        json.dumps(
            {"organisation_id": org.id, "merchant_id": merchant.id, "api_key": raw},
            separators=(",", ":"),
        )
        if args.json
        else (
            f"Organisation: {org.name} ({org.id})\n"
            f"Merchant: {merchant.name} ({merchant.id})\nAPI key (shown once): {raw}"
        )
    )
    return 0


def _bootstrap_demo(args: argparse.Namespace) -> int:
    import secrets

    settings = get_settings("bootstrap")
    factory = make_session_factory(make_engine(settings))
    identities = {role: f"willow-{role}" for role in ("owner", "operator", "reviewer", "viewer")}
    secrets_path = Path(settings.ledgerflow_secrets_dir)
    if not secrets_path.is_absolute():
        secrets_path = Path(__file__).parents[3] / secrets_path
    output = secrets_path / "willow-demo-credentials.json"
    try:
        saved = json.loads(output.read_text(encoding="utf-8"))
    except FileNotFoundError:
        saved = {}
    except (OSError, json.JSONDecodeError):
        saved = {}
    saved_users = saved.get("users") if isinstance(saved.get("users"), dict) else {}
    credential_users = dict(saved_users)
    with factory.begin() as session:
        org = session.scalar(select(Organisation).where(Organisation.name == "Willow Books Demo"))
        if org is None:
            org = Organisation(id=new_id("org"), name="Willow Books Demo")
            session.add(org)
            session.flush()
        merchant = session.scalar(
            select(Merchant).where(
                Merchant.organisation_id == org.id, Merchant.name == "Willow Books"
            )
        )
        if merchant is None:
            merchant = Merchant(id=new_id("mer"), organisation_id=org.id, name="Willow Books")
            session.add(merchant)
            session.flush()
            for code, kind in (
                ("provider_clearing", "asset"),
                ("merchant_payable", "liability"),
                ("platform_fee_revenue", "revenue"),
            ):
                session.add(
                    Account(
                        id=new_id("acct"),
                        organisation_id=org.id,
                        merchant_id=merchant.id,
                        currency="GBP",
                        code=code,
                        account_type=kind,
                    )
                )
        operator_id = ""
        for role, username in identities.items():
            user = session.scalar(select(User).where(User.username == username))
            previous = credential_users.get(username)
            password = previous.get("password") if isinstance(previous, dict) else None
            if not isinstance(password, str) or not password:
                password = secrets.token_urlsafe(24)
            credential_users[username] = {"password": password}
            if user is None:
                user = User(
                    id=new_id("usr"),
                    username=username,
                    password_hash=password_hash(password),
                )
                session.add(user)
                session.flush()
                session.add(
                    Membership(
                        id=new_id("mem"),
                        user_id=user.id,
                        merchant_id=merchant.id,
                        organisation_id=org.id,
                        role=role,
                    )
                )
            else:
                # The application role may not change a password, so this needs a person.
                if not verify_password(user.password_hash, password):
                    print(
                        f"{username} exists with a different password. The credentials file is "
                        "lost or belongs to another installation. "
                        "See docs/runbooks/backup-and-restore.md.",
                        file=sys.stderr,
                    )
                    return 1
                membership = session.scalar(
                    select(Membership).where(
                        Membership.user_id == user.id,
                        Membership.merchant_id == merchant.id,
                    )
                )
                if membership is None:
                    session.add(
                        Membership(
                            id=new_id("mem"),
                            user_id=user.id,
                            merchant_id=merchant.id,
                            organisation_id=org.id,
                            role=role,
                        )
                    )
            if role == "operator":
                operator_id = user.id
        session.flush()
        raw_key = saved.get("api_key") if isinstance(saved.get("api_key"), str) else None
        existing_key = None
        if raw_key:
            import hashlib

            existing_key = session.scalar(
                select(ApiKey).where(ApiKey.key_digest == hashlib.sha256(raw_key.encode()).digest())
            )
        if existing_key is None:
            raw_key, digest = issue_key()
            session.add(
                ApiKey(
                    id=new_id("key"),
                    organisation_id=org.id,
                    merchant_id=merchant.id,
                    key_digest=digest,
                    created_by_user_id=operator_id,
                    scopes=[
                        "payments:write",
                        "payments:read",
                        "refunds:write",
                        "payouts:write",
                        "ledger:read",
                    ],
                )
            )
        credential_data = {
            "organisation_id": org.id,
            "merchant_id": merchant.id,
            "users": credential_users,
            "api_key": raw_key,
        }
        output.parent.mkdir(parents=True, exist_ok=True)
        with tempfile.NamedTemporaryFile(
            mode="w", encoding="utf-8", dir=output.parent, delete=False, suffix=".tmp"
        ) as temporary:
            temp_path = Path(temporary.name)
            temporary.write(json.dumps(credential_data, indent=2) + "\n")
            temporary.flush()
            os.fsync(temporary.fileno())
        os.chmod(temp_path, 0o600)
        os.replace(temp_path, output)
    if args.json:
        print(json.dumps({"credentials_file": str(output)}, separators=(",", ":")))
    else:
        print(output)
    return 0


def _demo_credentials() -> int:
    settings = get_settings("bootstrap")
    path = Path(settings.ledgerflow_secrets_dir)
    if not path.is_absolute():
        path = Path(__file__).parents[3] / path
    credentials = path / "willow-demo-credentials.json"
    try:
        print(credentials.read_text(encoding="utf-8"), end="")
    except FileNotFoundError:
        print(f"Demo credentials not found: {credentials}", file=sys.stderr)
        return 1
    return 0


def main() -> None:
    parser = argparse.ArgumentParser(prog="ledgerflow")
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("api")
    sub.add_parser("relay")
    sub.add_parser("worker")
    sub.add_parser("scheduler")
    sub.add_parser("migrate")
    bootstrap = sub.add_parser("bootstrap")
    bootstrap.add_argument("--org")
    bootstrap.add_argument("--merchant")
    bootstrap.add_argument("--demo", action="store_true")
    bootstrap.add_argument("--json", action="store_true")
    demo = sub.add_parser("demo")
    demo_sub = demo.add_subparsers(dest="demo_action", required=True)
    demo_sub.add_parser("credentials")
    demo_run = demo_sub.add_parser("run", help="run the lost-response walkthrough through the API")
    demo_run.add_argument("--scenario", choices=("lost-response",), required=True)
    demo_run.add_argument("--json", action="store_true")
    keys = sub.add_parser("keys")
    key_sub = keys.add_subparsers(dest="key_action", required=True)
    revoke = key_sub.add_parser("revoke")
    revoke.add_argument("key_id")
    openapi = sub.add_parser("openapi")
    openapi.add_argument("--write", action="store_true")
    dlq = sub.add_parser("dead-letters")
    dlq_sub = dlq.add_subparsers(dest="dead_action", required=True)
    dlq_sub.add_parser("list")
    redrive = dlq_sub.add_parser("redrive")
    redrive.add_argument("dead_letter_id")
    verify = sub.add_parser("verify", help="read-only ledger integrity check")
    verify.add_argument("--merchant")
    verify.add_argument("--demo", action="store_true")
    verify.add_argument("--json", action="store_true")
    health = sub.add_parser("health", help="check background process loop progress")
    health.add_argument("component", choices=sorted(COMPONENTS))
    health.add_argument("--max-age", type=float, default=DEFAULT_MAX_AGE_SECONDS)
    lab = sub.add_parser("lab", help="run isolated local failure-laboratory scenarios")
    lab_sub = lab.add_subparsers(dest="lab_action", required=True)
    lab_run = lab_sub.add_parser("run")
    from ledgerflow.lab import SCENARIO_BY_NAME

    lab_run.add_argument("--scenario", choices=(*SCENARIO_BY_NAME, "all"), default="all")
    lab_run.add_argument("--json", action="store_true")
    args = parser.parse_args()
    configure_logging(args.command)
    if args.command == "api":
        import uvicorn

        from ledgerflow.api.app import create_app

        settings = get_settings("api")
        uvicorn.run(
            create_app(settings), host=settings.api_host, port=settings.api_port, log_config=None
        )
    elif args.command == "migrate":
        _migrate()
    elif args.command == "verify":
        raise SystemExit(_verify(args))
    elif args.command == "health":
        report = inspect_heartbeat(args.component, max_age_seconds=args.max_age)
        print(json.dumps(report, separators=(",", ":")))
        raise SystemExit(0 if report["healthy"] else 1)
    elif args.command == "lab" and args.lab_action == "run":
        from ledgerflow.lab import SCENARIO_BY_NAME, SCENARIOS, run_lab

        selected = SCENARIOS if args.scenario == "all" else (SCENARIO_BY_NAME[args.scenario],)
        report, exit_code = run_lab(selected)
        if args.json:
            print(json.dumps(report, separators=(",", ":")))
        else:
            for scenario in report["scenarios"]:
                print(f"{scenario['scenario']}: {scenario['status']}")
            print(f"Failure laboratory: {'PASS' if report['ok'] else 'FAIL'}")
            for error in report["safety_errors"]:
                print(f"Refused: {error}", file=sys.stderr)
        raise SystemExit(exit_code)
    elif args.command == "bootstrap":
        raise SystemExit(_bootstrap(args))
    elif args.command == "demo" and args.demo_action == "credentials":
        raise SystemExit(_demo_credentials())
    elif args.command == "demo" and args.demo_action == "run":
        from ledgerflow.domain.demo import run_demo_via_api

        settings = get_settings("bootstrap")
        credentials_path = Path(settings.ledgerflow_secrets_dir)
        if not credentials_path.is_absolute():
            credentials_path = Path(__file__).parents[3] / credentials_path
        try:
            report = run_demo_via_api(
                settings, str(credentials_path / "willow-demo-credentials.json")
            )
        except httpx.TransportError:
            report = {
                "scenario": args.scenario,
                "status": "failed",
                "ok": False,
                "error": f"The API does not answer on port {settings.api_port}.",
            }
        if args.json:
            print(json.dumps(report, separators=(",", ":")))
        else:
            print(f"Demo {report.get('status', 'failed')}: {report.get('run_id', '')}")
            if report.get("error"):
                print(report["error"])
        raise SystemExit(0 if report.get("ok") else 1)
    elif args.command == "keys":
        settings = get_settings("bootstrap")
        factory = make_session_factory(make_engine(settings))
        with factory.begin() as session:
            key = session.get(ApiKey, args.key_id)
            if key is None:
                print("Key not found", file=sys.stderr)
                raise SystemExit(1)
            key.revoked_at = datetime.now(UTC)
        print("Key revoked")
    elif args.command == "openapi":
        from ledgerflow.api.app import create_app

        schema = json.dumps(create_app(Settings()).openapi(), indent=2) + "\n"
        contract = Path(__file__).parents[3] / "contracts" / "openapi.json"
        if args.write:
            contract.write_text(schema, encoding="utf-8", newline="\n")
        else:
            print(schema, end="")
    elif args.command == "relay":
        from ledgerflow.messaging.relay import run_relay

        run_relay()
    elif args.command == "worker":
        from ledgerflow.workers.processor import run_worker

        run_worker()
    elif args.command == "scheduler":
        from ledgerflow.workers.scheduler import run_scheduler

        run_scheduler()
    elif args.command == "dead-letters":
        from ledgerflow.persistence.models import DeadLetter
        from ledgerflow.services.redrive import redrive_dead_letter

        settings = get_settings("bootstrap")
        factory = make_session_factory(make_engine(settings))
        with factory.begin() as session:
            if args.dead_action == "list":
                for deadrow in session.scalars(select(DeadLetter).order_by(DeadLetter.created_at)):
                    print(
                        json.dumps(
                            {
                                "id": deadrow.id,
                                "reason": deadrow.reason,
                                "operation_id": deadrow.operation_id,
                                "redriven": deadrow.redriven_at is not None,
                            }
                        )
                    )
            else:
                try:
                    result = redrive_dead_letter(
                        session,
                        dead_letter_id=args.dead_letter_id,
                        actor_id="cli_admin",
                        correlation_id=new_id("cor"),
                    )
                except LookupError:
                    raise SystemExit("Dead letter not found") from None
                except ValueError:
                    raise SystemExit("Operation payment not found") from None
                print(f"Redrive {result['status']}")


if __name__ == "__main__":
    main()
