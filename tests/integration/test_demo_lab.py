"""Real database, broker, simulator, API, and CLI checks for the demo lab."""

from __future__ import annotations

import io
import json
import os
import secrets
import subprocess
import sys
import tempfile
import threading
from contextlib import redirect_stdout
from pathlib import Path
from typing import Any
from uuid import uuid4

import httpx
import psycopg
import pytest
import uvicorn
from sqlalchemy import func, select
from sqlalchemy.orm import sessionmaker
from tests.conftest import _create_disposable, _drop_disposable
from tests.integration.test_milestone_two_failure_lab import LiveProcessor, _port, _wait_until

from ledgerflow.api.app import create_app
from ledgerflow.auth.users import password_hash
from ledgerflow.cli.main import main as cli_main
from ledgerflow.config import get_settings
from ledgerflow.ids import new_id
from ledgerflow.persistence.models import (
    Account,
    AuditEvent,
    CallbackReceipt,
    DemoRun,
    Journal,
    Membership,
    Merchant,
    Operation,
    Organisation,
    ReconciliationRun,
    StatementVersion,
    User,
    UserSession,
)
from ledgerflow.workers.scheduler import scheduler_once


@pytest.fixture(scope="module")
def demo_stack(migrated_template):
    template, base_settings = migrated_template
    app_database = _create_disposable(base_settings, template)
    processor_database = "lftest_" + uuid4().hex[:12]
    api_port = _port()
    processor_port = _port()
    queue_prefix = f"lftest_demo_{uuid4().hex[:8]}."
    secrets_directory = tempfile.TemporaryDirectory(prefix="ledgerflow-demo-test-")
    settings_keys = (
        "LEDGERFLOW_DB_NAME",
        "PROCESSOR_DB_NAME",
        "API_PORT",
        "PROCESSOR_PORT",
        "PROCESSOR_HOST",
        "PROCESSOR_BASE_URL",
        "LEDGERFLOW_CALLBACK_URL",
        "LEDGERFLOW_QUEUE_PREFIX",
        "RABBITMQ_QUEUE_PREFIX",
        "LEDGERFLOW_TEST_MODE",
        "LEDGERFLOW_TEST_FAST_RETRY",
        "LEDGERFLOW_DEMO_ENABLED",
        "LEDGERFLOW_SECRETS_DIR",
        "PROCESSOR_ADMIN_TOKEN",
        "PROCESSOR_ADMIN_ENABLED",
    )
    prior_env = {key: os.environ.get(key) for key in settings_keys}
    processor_admin_token = secrets.token_urlsafe(24)
    os.environ.update(
        {
            "LEDGERFLOW_DB_NAME": app_database,
            "PROCESSOR_DB_NAME": processor_database,
            "API_PORT": str(api_port),
            "PROCESSOR_PORT": str(processor_port),
            "PROCESSOR_HOST": "127.0.0.1",
            "PROCESSOR_BASE_URL": f"http://127.0.0.1:{processor_port}",
            "LEDGERFLOW_CALLBACK_URL": f"http://127.0.0.1:{api_port}/internal/processor/callbacks",
            "LEDGERFLOW_QUEUE_PREFIX": queue_prefix,
            "RABBITMQ_QUEUE_PREFIX": queue_prefix,
            "LEDGERFLOW_TEST_MODE": "true",
            "LEDGERFLOW_TEST_FAST_RETRY": "true",
            "LEDGERFLOW_DEMO_ENABLED": "true",
            "LEDGERFLOW_SECRETS_DIR": secrets_directory.name,
            "PROCESSOR_ADMIN_TOKEN": processor_admin_token,
            "PROCESSOR_ADMIN_ENABLED": "true",
        }
    )
    get_settings.cache_clear()
    settings = get_settings("api")
    app_engine = __import__("sqlalchemy").create_engine(
        settings.database_url("app", app_database), pool_pre_ping=True
    )
    factory = sessionmaker(app_engine, expire_on_commit=False)
    operator_password = secrets.token_urlsafe(20)
    reviewer_password = secrets.token_urlsafe(20)
    with factory.begin() as session:
        organisation = Organisation(id=new_id("org"), name="Demo test source")
        session.add(organisation)
        session.flush()
        merchant = Merchant(
            id=new_id("mer"), organisation_id=organisation.id, name="Source merchant"
        )
        operator = User(
            id=new_id("usr"),
            username="willow-operator",
            password_hash=password_hash(operator_password),
        )
        reviewer = User(
            id=new_id("usr"),
            username="willow-reviewer",
            password_hash=password_hash(reviewer_password),
        )
        session.add_all([merchant, operator, reviewer])
        session.flush()
        session.add_all(
            [
                Membership(
                    id=new_id("mem"),
                    user_id=operator.id,
                    merchant_id=merchant.id,
                    organisation_id=organisation.id,
                    role="operator",
                ),
                Membership(
                    id=new_id("mem"),
                    user_id=reviewer.id,
                    merchant_id=merchant.id,
                    organisation_id=organisation.id,
                    role="reviewer",
                ),
                Account(
                    id=new_id("acct"),
                    organisation_id=organisation.id,
                    merchant_id=merchant.id,
                    currency="GBP",
                    code="provider_clearing",
                    account_type="asset",
                ),
                Account(
                    id=new_id("acct"),
                    organisation_id=organisation.id,
                    merchant_id=merchant.id,
                    currency="GBP",
                    code="merchant_payable",
                    account_type="liability",
                ),
                Account(
                    id=new_id("acct"),
                    organisation_id=organisation.id,
                    merchant_id=merchant.id,
                    currency="GBP",
                    code="platform_fee_revenue",
                    account_type="revenue",
                ),
            ]
        )
    credential_file = Path(secrets_directory.name) / "willow-demo-credentials.json"
    credential_file.write_text(
        json.dumps(
            {
                "users": {
                    "willow-operator": {"password": operator_password},
                    "willow-reviewer": {"password": reviewer_password},
                }
            }
        ),
        encoding="utf-8",
    )

    with psycopg.connect(
        host=settings.db_host,
        port=settings.db_port,
        user="postgres",
        password=settings.postgres_password.get_secret_value(),
        dbname="postgres",
        autocommit=True,
    ) as connection:
        connection.execute(f'CREATE DATABASE "{processor_database}" OWNER processor_owner')
    env = os.environ.copy()
    env.pop("OTEL_EXPORTER_OTLP_ENDPOINT", None)
    provider_heartbeat = Path(tempfile.mkdtemp(prefix="lftest-heartbeat-provider-"))
    env["LEDGERFLOW_HEARTBEAT_DIR"] = str(provider_heartbeat)
    root = Path(__file__).parents[2]
    subprocess.run(
        [sys.executable, "-m", "processor_sim.main", "migrate"],
        cwd=root,
        env=env,
        check=True,
        timeout=60,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    process_flags = getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0) if os.name == "nt" else 0
    provider_log_path = provider_heartbeat / "processor.log"
    provider_log = provider_log_path.open("w", encoding="utf-8")
    provider_process = subprocess.Popen(
        [
            sys.executable,
            "-m",
            "processor_sim.main",
            "serve",
            "--host",
            "127.0.0.1",
            "--port",
            str(processor_port),
        ],
        cwd=root,
        env=env,
        stdout=provider_log,
        stderr=subprocess.STDOUT,
        creationflags=process_flags,
    )
    provider_log.close()
    provider = httpx.Client(base_url=f"http://127.0.0.1:{processor_port}", timeout=4)
    live = LiveProcessor(
        {
            "settings": settings,
            "merchant": merchant.id,
            "factory": factory,
            "database": app_database,
            "engine": app_engine,
        },
        settings,
        processor_database,
        queue_prefix,
        env,
        provider,
        [provider_process],
        api_port,
        [provider_heartbeat],
    )
    try:

        def provider_ready() -> bool:
            if provider_process.poll() is not None:
                diagnostic = provider_log_path.read_text(encoding="utf-8")[-4000:]
                raise AssertionError(
                    f"processor exited with {provider_process.returncode}: {diagnostic}"
                )
            try:
                return provider.get("/health/ready").status_code == 200
            except httpx.HTTPError:
                return False

        _wait_until(
            provider_ready,
            timeout=30,
            description="processor readiness",
        )
        relay = live.start_relay()
        worker = live.start_worker()
        server_settings = settings.model_copy(
            update={
                "api_host": "127.0.0.1",
                "api_port": api_port,
                "ledgerflow_callback_url": f"http://127.0.0.1:{api_port}/internal/processor/callbacks",
            }
        )
        application = create_app(server_settings, factory)
        server = uvicorn.Server(
            uvicorn.Config(
                application, host="127.0.0.1", port=api_port, log_config=None, lifespan="on"
            )
        )
        api_thread = threading.Thread(target=server.run, name="ledgerflow-test-api", daemon=True)
        api_thread.start()
        base_url = f"http://127.0.0.1:{api_port}"
        health = httpx.Client(base_url=base_url, timeout=2)
        _wait_until(
            lambda: _health_ready(health), timeout=30, description="application API readiness"
        )
        health.close()
        scheduler_stop = threading.Event()

        def scheduler_loop() -> None:
            with httpx.Client(timeout=3) as client:
                while not scheduler_stop.is_set():
                    scheduler_once(factory, client, server_settings)
                    scheduler_stop.wait(0.25)

        scheduler_thread = threading.Thread(
            target=scheduler_loop, name="ledgerflow-test-scheduler", daemon=True
        )
        scheduler_thread.start()
        operator_client = httpx.Client(base_url=base_url, timeout=10)
        reviewer_client = httpx.Client(base_url=base_url, timeout=10)
        operator_login = operator_client.post(
            "/v1/auth/login", json={"username": "willow-operator", "password": operator_password}
        )
        reviewer_login = reviewer_client.post(
            "/v1/auth/login", json={"username": "willow-reviewer", "password": reviewer_password}
        )
        assert operator_login.status_code == reviewer_login.status_code == 200
        yield {
            "settings": server_settings,
            "factory": factory,
            "engine": app_engine,
            "app": application,
            "base_url": base_url,
            "operator": operator_client,
            "reviewer": reviewer_client,
            "operator_csrf": operator_login.json()["csrf_token"],
            "reviewer_csrf": reviewer_login.json()["csrf_token"],
            "operator_password": operator_password,
            "reviewer_password": reviewer_password,
            "credential_file": str(credential_file),
            "provider": provider,
            "api_server": server,
            "api_thread": api_thread,
            "scheduler_stop": scheduler_stop,
            "scheduler_thread": scheduler_thread,
            "live": live,
            "merchant_id": merchant.id,
            "operator_id": operator.id,
            "reviewer_id": reviewer.id,
            "run": None,
            "report": None,
            "cli_output": None,
        }
    finally:
        if "scheduler_stop" in locals():
            scheduler_stop.set()
            scheduler_thread.join(timeout=5)
        if "server" in locals():
            server.should_exit = True
            api_thread.join(timeout=8)
        if "operator_client" in locals():
            operator_client.close()
            reviewer_client.close()
        live.cleanup()
        app_engine.dispose()
        _drop_disposable(app_database, settings)
        secrets_directory.cleanup()
        for key, value in prior_env.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value
        get_settings.cache_clear()


def _health_ready(client: httpx.Client) -> bool:
    try:
        return client.get("/health/ready").status_code == 200
    except httpx.HTTPError:
        return False


@pytest.fixture(scope="module")
def demo_run(demo_stack):
    old_argv = sys.argv
    output = io.StringIO()
    try:
        sys.argv = ["ledgerflow", "demo", "run", "--scenario", "lost-response", "--json"]
        with redirect_stdout(output):
            try:
                cli_main()
            except SystemExit as exc:
                exit_code = int(exc.code or 0)
    finally:
        sys.argv = old_argv
    report = json.loads(output.getvalue())
    demo_stack["run"] = report
    demo_stack["report"] = report
    demo_stack["cli_output"] = output.getvalue()
    demo_stack["cli_exit_code"] = exit_code
    return demo_stack


def _run_detail(context, run_id: str):
    response = context["operator"].get(f"/v1/demo/runs/{run_id}")
    assert response.status_code == 200, response.text
    return response.json()


def test_verify_demo_requires_finished_run(demo_stack):
    old_argv = sys.argv
    output = io.StringIO()
    try:
        sys.argv = ["ledgerflow", "verify", "--demo", "--json"]
        with redirect_stdout(output):
            try:
                cli_main()
            except SystemExit as exc:
                exit_code = int(exc.code or 0)
    finally:
        sys.argv = old_argv
    report = json.loads(output.getvalue())
    assert exit_code != 0
    assert report["demo"]["status"] == "none"
    assert report["demo"]["checks"][0] == {
        "name": "demo.latest_run_status",
        "expected": "passed",
        "actual": "none",
        "ok": False,
        "violations": 1,
        "examples": ["expected passed; got none"],
    }


def _create_run(context) -> dict[str, Any]:
    response = context["operator"].post(
        "/v1/demo/runs",
        json={"scenario": "lost-response"},
        headers={"X-CSRF-Token": context["operator_csrf"]},
    )
    assert response.status_code == 201, response.text
    return response.json()


def test_cli_demo_run_passes_end_to_end_with_real_processes(demo_run):
    assert demo_run["cli_exit_code"] == 0
    assert demo_run["run"]["status"] == "passed"
    assert demo_run["run"]["ok"] is True
    assert all(step["status"] == "passed" for step in demo_run["run"]["steps"])


def test_cli_demo_json_has_no_secrets(demo_run):
    serialized = demo_run["cli_output"]
    assert demo_run["operator_password"] not in serialized
    assert demo_run["reviewer_password"] not in serialized
    for forbidden in ("processor_admin_token", "csrf_token", "api_key", "session_token"):
        assert forbidden not in serialized.lower()


def test_second_demo_run_leaves_first_untouched(demo_run):
    context = demo_run
    original_id = context["run"]["run_id"]

    def evidence() -> dict[str, Any]:
        return context["operator"].get(f"/v1/demo/runs/{original_id}/evidence").json()

    # The first run's own last callback can still be on its way when that run has passed.
    _wait_until(
        lambda: all(
            callback["state"] != "queued"
            for operation in evidence()["processor_inspector"]
            for callback in operation["callbacks"]
        ),
        description="delivery of the first run's callbacks",
    )
    before = _run_detail(context, original_id)
    before_evidence = evidence()

    old_argv = sys.argv
    output = io.StringIO()
    try:
        sys.argv = ["ledgerflow", "demo", "run", "--scenario", "lost-response", "--json"]
        with redirect_stdout(output):
            try:
                cli_main()
            except SystemExit as exc:
                exit_code = int(exc.code or 0)
    finally:
        sys.argv = old_argv

    second = json.loads(output.getvalue())
    assert exit_code == 0
    assert second["status"] == "passed"
    assert second["run_id"] != original_id
    assert second["merchant_id"] != context["run"]["merchant_id"]
    assert _run_detail(context, original_id) == before
    assert evidence() == before_evidence


def test_demo_uses_two_signed_in_people(demo_run):
    run_id = demo_run["run"]["run_id"]
    with demo_run["factory"]() as session:
        run = session.get(DemoRun, run_id)
        payout = session.scalar(
            select(__import__("ledgerflow.persistence.models", fromlist=["Payout"]).Payout).where(
                __import__("ledgerflow.persistence.models", fromlist=["Payout"]).Payout.merchant_id
                == run.merchant_id
            )
        )
        sessions = session.scalars(
            select(UserSession).where(
                UserSession.user_id.in_([run.operator_user_id, run.reviewer_user_id])
            )
        ).all()
    assert run.operator_user_id != run.reviewer_user_id
    assert payout.requested_by_user_id == run.operator_user_id
    assert payout.approved_by_user_id == run.reviewer_user_id
    assert {row.user_id for row in sessions} == {run.operator_user_id, run.reviewer_user_id}


def test_demo_charge_step_shows_unknown_before_callbacks(demo_run):
    charge = demo_run["run"]["steps"][0]
    assert any(
        check["name"] == "payment status after lost reply" and check["actual"] == "unknown"
        for check in charge["checks"]
    )
    with demo_run["factory"]() as session:
        run = session.get(DemoRun, demo_run["run"]["run_id"])
        operation = session.get(Operation, run.references["capture_operation_id"])
        unknown_event = session.scalar(
            select(AuditEvent).where(
                AuditEvent.object_type == "operation",
                AuditEvent.object_id == operation.id,
                AuditEvent.action == "operation.unknown",
            )
        )
        callback_receipts = session.scalars(
            select(CallbackReceipt).where(CallbackReceipt.operation_id == operation.id)
        ).all()
    assert unknown_event is not None
    assert len(callback_receipts) == 3
    assert all(item.created_at > unknown_event.created_at for item in callback_receipts)


def test_demo_retry_step_one_provider_operation_and_one_journal(demo_run):
    retry = demo_run["run"]["steps"][1]
    checks = {check["name"]: check for check in retry["checks"]}
    assert (
        checks["independent provider capture count"]["expected"]
        == checks["independent provider capture count"]["actual"]
        == 1
    )
    assert checks["capture journal count"]["actual"] == 1
    assert checks["duplicate success callback deliveries"]["expected"] == 2
    assert checks["duplicate success callback deliveries"]["actual"] == 2
    assert checks["stale processing callback deliveries"]["actual"] == 1
    with demo_run["factory"]() as session:
        run = session.get(DemoRun, demo_run["run"]["run_id"])
        operations = session.scalar(
            select(func.count())
            .select_from(Operation)
            .where(Operation.merchant_id == run.merchant_id, Operation.kind == "capture")
        )
        capture_journals = session.scalar(
            select(func.count())
            .select_from(Journal)
            .where(Journal.operation_id == run.references["capture_operation_id"])
        )
        journals = session.scalar(
            select(func.count()).select_from(Journal).where(Journal.merchant_id == run.merchant_id)
        )
    assert operations == capture_journals == 1
    assert journals == 3


def test_demo_reconcile_step_plus_100_then_clean(demo_run):
    reconcile = demo_run["run"]["steps"][3]
    checks = {check["name"]: check for check in reconcile["checks"]}
    assert checks["incorrect statement difference in pence"]["expected"] == 100
    assert checks["incorrect statement difference in pence"]["actual"] == 100
    assert checks["corrected statement difference in pence"]["actual"] == 0
    with demo_run["factory"]() as session:
        run = session.get(DemoRun, demo_run["run"]["run_id"])
        versions = session.scalars(
            select(StatementVersion)
            .where(StatementVersion.merchant_id == run.merchant_id)
            .order_by(StatementVersion.revision)
        ).all()
        old_run = session.get(ReconciliationRun, run.references["wrong_reconciliation_run_id"])
        new_run = session.get(ReconciliationRun, run.references["corrected_reconciliation_run_id"])
    assert [item.revision for item in versions] == [1, 2, 3]
    assert old_run.difference_minor == 100
    assert new_run.status == "clean" and new_run.difference_minor == 0


def test_demo_final_numbers_match_agents_md(demo_run):
    prove = demo_run["run"]["steps"][5]
    checks = {check["name"]: check for check in prove["checks"]}
    expected_actual = {
        "capture_count": 1,
        "refund_count": 1,
        "payout_count": 1,
        "journal_count": 3,
        "posting_count": 7,
        "debit_turnover_minor": 24750,
        "credit_turnover_minor": 24750,
        "provider_clearing_minor": 250,
        "platform_fee_revenue_minor": 250,
        "merchant_payable_minor": 0,
        "active_reservations": 0,
        "final_statement_difference_minor": 0,
        "unbalanced_journals": 0,
    }
    for name, amount in expected_actual.items():
        assert checks[name]["expected"] == checks[name]["actual"] == amount


def test_demo_api_advance_needs_the_right_person(demo_run):
    context = demo_run
    started = _create_run(context)
    denied = context["reviewer"].post(
        f"/v1/demo/runs/{started['id']}/advance",
        headers={"X-CSRF-Token": context["reviewer_csrf"]},
    )
    assert denied.status_code == 403
    assert denied.json()["error"]["code"] == "wrong_role"
    state = _run_detail(context, started["id"])
    assert state["steps"][0]["status"] == "ready"


def test_demo_api_is_404_when_disabled(demo_run):
    app = create_app(
        demo_run["settings"].model_copy(update={"ledgerflow_demo_enabled": False}),
        demo_run["factory"],
    )
    from fastapi.testclient import TestClient

    client = TestClient(app)
    assert client.get("/v1/demo/runs").status_code == 404
    assert client.post("/v1/demo/runs", json={"scenario": "lost-response"}).status_code == 404


def test_demo_waits_have_deadlines_and_no_sleep():
    from ledgerflow.domain import demo

    source = Path(demo.__file__).read_text(encoding="utf-8")
    assert "time.sleep(" not in source
    assert "connection.notifies(timeout=remaining" in source
    assert "timeout_seconds" in source


def test_verify_demo_checks_canonical_numbers(demo_run):
    old_argv = sys.argv
    output = io.StringIO()
    try:
        sys.argv = ["ledgerflow", "verify", "--demo", "--json"]
        with redirect_stdout(output):
            try:
                cli_main()
            except SystemExit as exc:
                exit_code = int(exc.code or 0)
    finally:
        sys.argv = old_argv
    report = json.loads(output.getvalue())
    assert exit_code == 0, [item for item in report["checks"] if not item["ok"]]
    assert report["demo"]["status"] == "passed"
    assert all(item["ok"] for item in report["demo"]["checks"])


def test_evidence_connects_order_requests_events_journals_statements(demo_run):
    run_id = demo_run["run"]["run_id"]
    response = demo_run["operator"].get(f"/v1/demo/runs/{run_id}/evidence")
    assert response.status_code == 200
    bundle = response.json()
    assert response.headers["content-disposition"].startswith("attachment;")
    payment = bundle["order"][0]
    capture = next(item for item in bundle["operations"] if item["kind"] == "capture")
    assert payment["payment_id"] == capture["payment_id"]
    assert any(
        request["response"].get("payment_id") == payment["payment_id"]
        for request in bundle["requests"]
    )
    assert any(
        event["operation_id"] == capture["operation_id"] for event in bundle["events"]["outbox"]
    )
    assert any(journal["operation_id"] == capture["operation_id"] for journal in bundle["journals"])
    assert [statement["revision"] for statement in bundle["statements"]] == [1, 2, 3]
    assert all("checksum" in statement and statement["lines"] for statement in bundle["statements"])


def test_evidence_contains_no_secrets(demo_run):
    response = demo_run["operator"].get(f"/v1/demo/runs/{demo_run['run']['run_id']}/evidence")
    assert response.status_code == 200
    assert demo_run["operator_password"] not in response.text
    assert demo_run["reviewer_password"] not in response.text
    assert demo_run["settings"].processor_admin_token.get_secret_value() not in response.text
    assert demo_run["settings"].processor_api_token.get_secret_value() not in response.text
    sanitization = response.json()["sanitization"]
    assert all(value is False for value in sanitization.values())


def test_showcase_session_is_refused_every_mutation(demo_run):
    client = httpx.Client(base_url=demo_run["base_url"], timeout=5)
    response = client.post("/v1/auth/showcase")
    assert response.status_code == 200
    data = response.json()
    assert data["session_kind"] == "showcase"
    csrf = data["csrf_token"]
    run_id = demo_run["run"]["run_id"]
    merchant_id = demo_run["run"]["merchant_id"]
    write_headers = {"X-CSRF-Token": csrf, "Idempotency-Key": "showcase-must-not-write"}
    base = f"/v1/merchants/{merchant_id}"
    mutations = [
        ("POST", "/v1/demo/runs", {"scenario": "lost-response"}),
        ("POST", f"/v1/demo/runs/{run_id}/advance", None),
        ("POST", "/v1/auth/showcase", None),
        (
            "POST",
            f"{base}/payments",
            {
                "order_reference": "SHOWCASE",
                "amount_minor": 100,
                "currency": "GBP",
                "payment_method": "sim_success",
            },
        ),
        ("POST", f"{base}/payments/pay_fake/refunds", {"amount_minor": 50}),
        ("POST", f"{base}/payouts", {"amount_minor": 100}),
        ("POST", f"{base}/payouts/pay_fake/approve", None),
        ("POST", f"{base}/payouts/pay_fake/reject", {"reason": "Showcase test"}),
        ("POST", f"{base}/dead-letters/dead_fake/redrive", {"reason": "Showcase test"}),
        ("POST", f"{base}/members", {"username": "showcase-write", "role": "viewer"}),
        ("PATCH", f"{base}/members/usr_fake", {"role": "viewer"}),
        ("DELETE", f"{base}/members/usr_fake", None),
        ("POST", f"{base}/api-keys", {"label": "showcase-write", "scopes": ["read"]}),
        ("POST", f"{base}/api-keys/key_fake/rotate", None),
        ("POST", f"{base}/api-keys/key_fake/revoke", None),
        (
            "POST",
            f"{base}/statements/import",
            {
                "source": "simulator",
                "period_start": "2026-01-15T00:00:00Z",
                "period_end": "2026-01-16T00:00:00Z",
            },
        ),
        (
            "POST",
            f"{base}/reconciliation-runs",
            {"statement_id": "stmt_fake"},
        ),
        (
            "POST",
            f"{base}/exceptions/exc_fake/assign",
            {"user_id": "usr_fake"},
        ),
        (
            "POST",
            f"{base}/exceptions/exc_fake/notes",
            {"text": "Showcase cannot investigate."},
        ),
        (
            "POST",
            f"{base}/exceptions/exc_fake/resolve",
            {"reason": "Showcase cannot resolve.", "evidence_run_id": "run_fake"},
        ),
        ("POST", "/v1/auth/logout", None),
    ]
    for method, path, body in mutations:
        options = {"headers": write_headers}
        if body is not None:
            options["json"] = body
        response = client.request(method, path, **options)
        assert response.status_code == 403, f"{method} {path} returned {response.status_code}"
    client.close()


def test_showcase_sees_only_showcase_merchants(demo_run):
    context = demo_run
    second = _create_run(context)
    with context["factory"]() as session:
        passed_merchants = session.scalars(
            select(DemoRun.merchant_id).where(DemoRun.status == "passed")
        ).all()
        passed_runs = session.scalars(select(DemoRun.id).where(DemoRun.status == "passed")).all()
    client = httpx.Client(base_url=context["base_url"], timeout=5)
    response = client.post("/v1/auth/showcase")
    assert response.status_code == 200
    session_view = response.json()
    assert all(item["is_demo_run"] for item in session_view["memberships"])
    assert {item["merchant_id"] for item in session_view["memberships"]} == set(passed_merchants)
    assert second["merchant_id"] not in passed_merchants
    visible = client.get("/v1/demo/runs").json()["items"]
    assert {item["id"] for item in visible} == set(passed_runs)
    assert second["id"] not in {item["id"] for item in visible}
    assert client.get(f"/v1/demo/runs/{second['id']}").status_code == 404
    client.close()


def test_every_merchant_route_is_in_role_matrix(demo_run):
    from ledgerflow.auth.authorization import ROUTE_PERMISSIONS

    schema = demo_run["app"].openapi()
    operations = {
        operation["operationId"]
        for path, item in schema["paths"].items()
        if path.startswith("/v1/merchants/{merchant_id}")
        for method, operation in item.items()
        if method in {"get", "post", "patch", "delete"}
    }
    assert operations == set(ROUTE_PERMISSIONS)


def test_cli_demo_run_exits_nonzero_on_mismatch(demo_run, monkeypatch):
    from ledgerflow.domain import demo

    monkeypatch.setitem(
        demo.DEMO_EXPECTED, "capture_minor", demo.DEMO_EXPECTED["capture_minor"] + 1
    )
    old_argv = sys.argv
    output = io.StringIO()
    try:
        sys.argv = ["ledgerflow", "demo", "run", "--scenario", "lost-response", "--json"]
        with redirect_stdout(output):
            try:
                cli_main()
            except SystemExit as exc:
                exit_code = int(exc.code or 0)
    finally:
        sys.argv = old_argv
    report = json.loads(output.getvalue())
    assert exit_code != 0
    assert report["status"] == "failed"
    assert any(not item["ok"] for item in report["checks"])
    sys.argv = ["ledgerflow", "verify", "--demo", "--json"]
    verification_output = io.StringIO()
    try:
        with redirect_stdout(verification_output):
            try:
                cli_main()
            except SystemExit as exc:
                verify_exit_code = int(exc.code or 0)
    finally:
        sys.argv = old_argv
    verification = json.loads(verification_output.getvalue())
    assert verify_exit_code != 0
    failed_demo_checks = {item["name"]: item for item in verification["demo"]["checks"]}
    assert verification["demo"]["status"] == "failed"
    assert failed_demo_checks["demo.capture_count"]["expected"] == 1
    assert "actual" in failed_demo_checks["demo.capture_count"]
    assert failed_demo_checks["demo.journal_count"]["expected"] == 3
    assert "actual" in failed_demo_checks["demo.journal_count"]
