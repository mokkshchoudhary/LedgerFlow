"""Run a bounded Locust benchmark against a fresh, local LedgerFlow stack."""

from __future__ import annotations

import argparse
import json
import os
import platform
import random
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import time
from dataclasses import dataclass, field
from datetime import UTC, datetime
from importlib.metadata import PackageNotFoundError, version
from pathlib import Path
from threading import Event
from typing import Any
from uuid import uuid4

import httpx
import psutil
import psycopg
from psycopg import sql
from sqlalchemy import func, select, text

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "src"))

from benchmarks.report import build_load_report, markdown_report, validate_benchmark_safety  # noqa: E402
from ledgerflow.auth.keys import issue_key  # noqa: E402
from ledgerflow.config import Settings  # noqa: E402
from ledgerflow.ids import new_id  # noqa: E402
from ledgerflow.messaging.broker import (  # noqa: E402
    RETRY_LEVELS,
    activity_queue,
    dead_exchange,
    declare,
    events_exchange,
    resource_name,
    retry_exchange,
    retry_queue,
    work_queue,
)
from ledgerflow.messaging.broker import connection as broker_connection  # noqa: E402
from ledgerflow.persistence.db import make_engine, make_session_factory  # noqa: E402
from ledgerflow.persistence.models import (  # noqa: E402
    Account,
    ApiKey,
    CallbackReceipt,
    InboxEvent,
    Journal,
    Merchant,
    Operation,
    Organisation,
    OutboxEvent,
    Payment,
)

PROFILE_DEFAULTS = {
    "smoke": {"orders": 200, "clients": 10, "max_seconds": 180, "drain_seconds": 120},
    "scale": {"orders": 10_000, "clients": 100, "max_seconds": 1200, "drain_seconds": 600},
}
MIN_FREE_MEMORY_BYTES = 400 * 1024 * 1024
MIN_FREE_DISK_BYTES = 512 * 1024 * 1024
MAX_TEST_DATABASE_BYTES = 2 * 1024 * 1024 * 1024


def free_port() -> int:
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        return int(listener.getsockname()[1])


def wait_until(predicate, *, deadline: float, description: str) -> Any:
    signal_event = Event()
    while time.monotonic() < deadline:
        result = predicate()
        if result:
            return result
        signal_event.wait(0.2)
    raise TimeoutError(f"{description} was not observed before its deadline")


def _first_value(cursor: Any) -> Any:
    row = cursor.fetchone()
    if row is None:
        raise RuntimeError("database query returned no row")
    return row[0]


def _stop_process(process: subprocess.Popen[Any] | None, *, grace_seconds: float = 5) -> None:
    if process is None or process.poll() is not None:
        return
    try:
        if os.name == "nt" and hasattr(signal, "CTRL_BREAK_EVENT"):
            process.send_signal(signal.CTRL_BREAK_EVENT)
        else:
            process.send_signal(signal.SIGINT)
        process.wait(timeout=grace_seconds)
    except (OSError, subprocess.TimeoutExpired):
        process.terminate()
        try:
            process.wait(timeout=grace_seconds)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait(timeout=grace_seconds)


@dataclass
class ProcessUsage:
    name: str
    pid: int
    cpu_seconds: float = 0.0
    peak_rss_bytes: int = 0
    process: psutil.Process | None = None
    cpu_by_process: dict[tuple[int, float], float] = field(default_factory=dict)

    def sample(self) -> None:
        try:
            if self.process is None:
                self.process = psutil.Process(self.pid)
            process_tree = [self.process, *self.process.children(recursive=True)]
        except (psutil.NoSuchProcess, psutil.AccessDenied):
            return
        tree_rss_bytes = 0
        for process in process_tree:
            try:
                identity = (process.pid, float(process.create_time()))
                cpu = float(sum(process.cpu_times()[:2]))
                self.cpu_by_process[identity] = max(self.cpu_by_process.get(identity, 0.0), cpu)
                tree_rss_bytes += int(process.memory_info().rss)
            except (psutil.NoSuchProcess, psutil.AccessDenied):
                continue
        self.cpu_seconds = sum(self.cpu_by_process.values())
        self.peak_rss_bytes = max(self.peak_rss_bytes, tree_rss_bytes)

    def json(self) -> dict[str, Any]:
        self.sample()
        return {
            "pid": self.pid,
            "cpu_seconds": round(self.cpu_seconds, 3),
            "peak_memory_mib": round(self.peak_rss_bytes / (1024 * 1024), 2),
        }


@dataclass
class LocalStack:
    base: Settings
    worker_count: int
    temporary_directory: Path
    token: str = field(default_factory=lambda: uuid4().hex[:10])
    app_database: str = field(init=False)
    processor_database: str = field(init=False)
    queue_prefix: str = field(init=False)
    api_port: int = field(default_factory=free_port)
    processor_port: int = field(default_factory=free_port)
    app_engine: Any = None
    processes: list[subprocess.Popen[Any]] = field(default_factory=list)
    process_usage: dict[str, ProcessUsage] = field(default_factory=dict)
    heartbeat_directories: list[Path] = field(default_factory=list)
    app_settings: Settings = field(init=False)
    env: dict[str, str] = field(init=False)

    def __post_init__(self) -> None:
        self.app_database = f"lftest_app_{self.token}"
        self.processor_database = f"lftest_proc_{self.token}"
        self.queue_prefix = f"lftest_{self.token}."
        validate_benchmark_safety(
            database_host=self.base.db_host,
            broker_host=self.base.rabbitmq_host,
            application_database=self.app_database,
            processor_database=self.processor_database,
            queue_prefix=self.queue_prefix,
        )
        self.app_settings = self.base.model_copy(
            update={
                "ledgerflow_db_name": self.app_database,
                "processor_db_name": self.processor_database,
                "api_port": self.api_port,
                "processor_port": self.processor_port,
                "processor_base_url": f"http://127.0.0.1:{self.processor_port}",
                "ledgerflow_callback_url": (
                    f"http://127.0.0.1:{self.api_port}/internal/processor/callbacks"
                ),
                "rabbitmq_queue_prefix": self.queue_prefix,
            }
        )
        self.env = os.environ.copy()
        self.env.pop("OTEL_EXPORTER_OTLP_ENDPOINT", None)
        self.env.update(
            {
                "LEDGERFLOW_DB_NAME": self.app_database,
                "PROCESSOR_DB_NAME": self.processor_database,
                "RABBITMQ_QUEUE_PREFIX": self.queue_prefix,
                "LEDGERFLOW_QUEUE_PREFIX": self.queue_prefix,
                "API_HOST": "127.0.0.1",
                "API_PORT": str(self.api_port),
                "PROCESSOR_HOST": "127.0.0.1",
                "PROCESSOR_PORT": str(self.processor_port),
                "PROCESSOR_BASE_URL": f"http://127.0.0.1:{self.processor_port}",
                "PROCESSOR_ADMIN_ENABLED": "true",
                "LEDGERFLOW_TEST_MODE": "true",
                "LEDGERFLOW_TEST_FAST_RETRY": "true",
                "LEDGERFLOW_CALLBACK_URL": (
                    f"http://127.0.0.1:{self.api_port}/internal/processor/callbacks"
                ),
            }
        )

    def create_databases(self) -> None:
        password = self.base.secret("postgres_password")
        with psycopg.connect(
            host=self.base.db_host,
            port=self.base.db_port,
            user="postgres",
            password=password,
            dbname="postgres",
            autocommit=True,
        ) as admin:
            for database, owner, app_role in (
                (self.app_database, "ledgerflow_owner", "ledgerflow_app"),
                (self.processor_database, "processor_owner", "processor_app"),
            ):
                if not database.startswith("lftest_"):
                    raise RuntimeError("refusing to create a non-test database")
                admin.execute(
                    sql.SQL("CREATE DATABASE {} OWNER {}").format(
                        sql.Identifier(database), sql.Identifier(owner)
                    )
                )
                admin.execute(
                    sql.SQL("GRANT CONNECT ON DATABASE {} TO {}").format(
                        sql.Identifier(database), sql.Identifier(app_role)
                    )
                )

    def migrate(self) -> None:
        self.create_databases()
        for module in ("ledgerflow.cli.main", "processor_sim.main"):
            result = subprocess.run(
                [sys.executable, "-m", module, "migrate"],
                cwd=ROOT,
                env=self.env,
                check=False,
                capture_output=True,
                text=True,
                timeout=120,
            )
            if result.returncode != 0:
                raise RuntimeError(f"{module} migration failed: {(result.stderr or '')[-1200:]}")
        self.app_engine = make_engine(self.app_settings)

    def start(self, name: str, command: list[str]) -> subprocess.Popen[Any]:
        heartbeat = self.temporary_directory / f"heartbeat-{name}-{uuid4().hex[:8]}"
        heartbeat.mkdir(parents=True, exist_ok=False)
        self.heartbeat_directories.append(heartbeat)
        env = self.env.copy()
        env["LEDGERFLOW_HEARTBEAT_DIR"] = str(heartbeat)
        process = subprocess.Popen(
            command,
            cwd=ROOT,
            env=env,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            creationflags=getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
            if os.name == "nt"
            else 0,
        )
        self.processes.append(process)
        self.process_usage[name] = ProcessUsage(name=name, pid=process.pid)
        return process

    def start_services(self) -> None:
        self.start(
            "processor",
            [
                sys.executable,
                "-m",
                "processor_sim.main",
                "serve",
                "--host",
                "127.0.0.1",
                "--port",
                str(self.processor_port),
            ],
        )
        wait_until(
            lambda: self._http_ready(f"http://127.0.0.1:{self.processor_port}/health/ready"),
            deadline=time.monotonic() + 30,
            description="processor readiness",
        )
        self.start("api", [sys.executable, "-m", "ledgerflow.cli.main", "api"])
        wait_until(
            lambda: self._http_ready(f"http://127.0.0.1:{self.api_port}/health/ready"),
            deadline=time.monotonic() + 30,
            description="application API readiness",
        )
        for index in range(self.worker_count):
            self._start_background(f"worker_{index + 1}", "worker")
        self._start_background("relay", "relay")
        self._start_background("scheduler", "scheduler")

    @staticmethod
    def _http_ready(url: str) -> bool:
        import httpx

        try:
            return httpx.get(url, timeout=0.75).status_code == 200
        except httpx.HTTPError:
            return False

    def _start_background(self, label: str, command: str) -> None:
        self.start(label, [sys.executable, "-m", "ledgerflow.cli.main", command])
        heartbeat = self.heartbeat_directories[-1]
        marker = heartbeat / f"ledgerflow-{command}.heartbeat.json"
        wait_until(
            lambda: marker.exists(),
            deadline=time.monotonic() + 20,
            description=f"{command} heartbeat",
        )
        health_env = self.env.copy()
        health_env["LEDGERFLOW_HEARTBEAT_DIR"] = str(heartbeat)
        result = subprocess.run(
            [sys.executable, "-m", "ledgerflow.cli.main", "health", command],
            cwd=ROOT,
            env=health_env,
            check=False,
            capture_output=True,
            text=True,
            timeout=30,
        )
        if result.returncode != 0:
            raise RuntimeError(f"{command} heartbeat health check failed")

    def seed(
        self, order_count: int, client_count: int, seed_value: int, impairment: str
    ) -> list[dict[str, Any]]:
        merchant_count = min(order_count, max(client_count, client_count * 4))
        merchant_data: list[tuple[str, str]] = []
        with make_session_factory(self.app_engine).begin() as session:
            organisation = Organisation(id=new_id("org"), name=f"Load run {self.token}")
            session.add(organisation)
            session.flush()
            for number in range(merchant_count):
                merchant = Merchant(
                    id=new_id("mer"),
                    organisation_id=organisation.id,
                    name=f"Load merchant {number + 1}",
                )
                raw_key, digest = issue_key()
                session.add(merchant)
                session.flush()
                session.add_all(
                    [
                        Account(
                            id=new_id("acct"),
                            organisation_id=organisation.id,
                            merchant_id=merchant.id,
                            currency="GBP",
                            code=code,
                            account_type=kind,
                        )
                        for code, kind in (
                            ("provider_clearing", "asset"),
                            ("merchant_payable", "liability"),
                            ("platform_fee_revenue", "revenue"),
                        )
                    ]
                )
                session.add(
                    ApiKey(
                        id=new_id("key"),
                        organisation_id=organisation.id,
                        merchant_id=merchant.id,
                        key_digest=digest,
                        scopes=["payments:write", "payments:read", "ledger:read"],
                    )
                )
                merchant_data.append((merchant.id, raw_key))
        randomizer = random.Random(seed_value)
        plan = []
        for index in range(order_count):
            merchant_id, api_key = merchant_data[index % merchant_count]
            timeout = impairment == "faults" and randomizer.random() < 0.04
            duplicate_callback = impairment == "faults" and randomizer.random() < 0.05
            plan.append(
                {
                    "merchant_id": merchant_id,
                    "api_key": api_key,
                    "order_reference": f"load-{seed_value}-{index:06d}",
                    "idempotency_key": f"load-{seed_value}-{index:06d}-capture",
                    "amount_minor": 12500,
                    "payment_method": "sim_decline"
                    if randomizer.random() < 0.05
                    else "sim_success",
                    "retry": randomizer.random() < 0.20,
                    "timeout": timeout,
                    "duplicate_callback": duplicate_callback,
                }
            )
        return plan

    def set_faults(self, plan: list[dict[str, Any]]) -> None:
        by_merchant: dict[str, dict[str, int]] = {}
        for item in plan:
            counts = by_merchant.setdefault(item["merchant_id"], {"timeouts": 0, "duplicates": 0})
            counts["timeouts"] += int(item["timeout"])
            counts["duplicates"] += int(item["duplicate_callback"])
        token = self.base.secret("processor_admin_token")
        with httpx.Client(base_url=f"http://127.0.0.1:{self.processor_port}", timeout=5) as client:
            for merchant_id, counts in by_merchant.items():
                for name, count, params in (
                    ("accept_then_drop_response", counts["timeouts"], {}),
                    ("lose_callback", counts["timeouts"], {}),
                    ("duplicate_callback", counts["duplicates"], {"copies": 2}),
                ):
                    if count == 0:
                        continue
                    remaining = count
                    while remaining:
                        batch = min(remaining, 100)
                        response = client.post(
                            "/admin/faults",
                            headers={"Authorization": f"Bearer {token}"},
                            json={
                                "merchant_id": merchant_id,
                                "fault": name,
                                "count": batch,
                                "params": params,
                                "expires_in_seconds": 3600,
                            },
                        )
                        if response.status_code != 201:
                            raise RuntimeError("local simulator fault setup failed")
                        remaining -= batch

    def sample_processes(self) -> None:
        for usage in self.process_usage.values():
            usage.sample()

    def database_bytes(self) -> int:
        with psycopg.connect(
            host=self.base.db_host,
            port=self.base.db_port,
            user="postgres",
            password=self.base.secret("postgres_password"),
            dbname="postgres",
            autocommit=True,
        ) as connection:
            return int(
                _first_value(
                    connection.execute(
                        "SELECT pg_database_size(%s) + pg_database_size(%s)",
                        (self.app_database, self.processor_database),
                    )
                )
            )

    def backlog(self) -> int:
        with make_session_factory(self.app_engine)() as session:
            pending_outbox = int(
                session.scalar(
                    select(func.count())
                    .select_from(OutboxEvent)
                    .where(OutboxEvent.published_at.is_(None))
                )
                or 0
            )
            pending_inbox = int(
                session.scalar(
                    select(func.count())
                    .select_from(InboxEvent)
                    .where(InboxEvent.state != "complete")
                )
                or 0
            )
        broker_settings = self.app_settings
        broker = broker_connection(broker_settings, connect_timeout=1)
        try:
            channel = broker.channel()
            queue_count = 0
            for name in (
                work_queue(broker_settings),
                resource_name("ledgerflow.dead.v1", broker_settings),
                *(retry_queue(level, broker_settings) for level in RETRY_LEVELS),
            ):
                queue_count += int(
                    channel.queue_declare(name, passive=True).method.message_count or 0
                )
            channel.close()
        finally:
            if broker.is_open:
                broker.close()
        with psycopg.connect(
            host=self.base.db_host,
            port=self.base.db_port,
            user="processor_app",
            password=self.base.secret("processor_db_app_password"),
            dbname=self.processor_database,
        ) as connection:
            pending_callbacks = int(
                _first_value(
                    connection.execute("SELECT count(*) FROM callback_events WHERE state='queued'")
                )
            )
        return pending_outbox + pending_inbox + queue_count + pending_callbacks

    def metrics(self) -> dict[str, Any]:
        with make_session_factory(self.app_engine)() as session:
            accepted = int(session.scalar(select(func.count()).select_from(Payment)) or 0)
            unique_operations = int(
                session.scalar(select(func.count()).select_from(Operation)) or 0
            )
            failures = int(
                session.scalar(
                    select(func.count()).select_from(Operation).where(Operation.status == "failed")
                )
                or 0
            )
            unresolved = int(
                session.scalar(
                    select(func.count())
                    .select_from(Operation)
                    .where(Operation.status.not_in(("succeeded", "failed")))
                )
                or 0
            )
            journals = int(session.scalar(select(func.count()).select_from(Journal)) or 0)
            duplicate_callbacks = int(
                session.scalar(
                    select(func.count())
                    .select_from(CallbackReceipt)
                    .where(CallbackReceipt.result == "duplicate")
                )
                or 0
            )
            duplicate_messages = int(
                session.scalar(
                    select(
                        func.coalesce(func.sum(func.greatest(InboxEvent.attempt_count - 1, 0)), 0)
                    )
                )
                or 0
            )
            terminal_ms = [
                max(0.0, float(value))
                for value in session.scalars(
                    select(
                        func.extract("epoch", Operation.updated_at - Operation.created_at) * 1000
                    ).where(Operation.status.in_(("succeeded", "failed")))
                ).all()
            ]
            table_rows = session.execute(
                text(
                    "SELECT relname, seq_scan, seq_tup_read, idx_scan, n_tup_ins "
                    "FROM pg_stat_user_tables ORDER BY relname"
                )
            ).all()
            table_statistics = [
                {
                    "table": str(row.relname),
                    "seq_scan": int(row.seq_scan),
                    "seq_tup_read": int(row.seq_tup_read),
                    "idx_scan": int(row.idx_scan),
                    "n_tup_ins": int(row.n_tup_ins),
                }
                for row in table_rows
            ]
            slow_statements = self._slow_statements(session)
        with psycopg.connect(
            host=self.base.db_host,
            port=self.base.db_port,
            user="processor_app",
            password=self.base.secret("processor_db_app_password"),
            dbname=self.processor_database,
        ) as connection:
            provider_successes = int(
                _first_value(
                    connection.execute("SELECT count(*) FROM operations WHERE status='succeeded'")
                )
            )
            provider_operations = int(
                _first_value(connection.execute("SELECT count(*) FROM operations"))
            )
        return {
            "accepted_orders": accepted,
            "unique_operations": unique_operations,
            "provider_successes": provider_successes,
            "provider_operations": provider_operations,
            "journals": journals,
            "failures": failures,
            "duplicate_callback_deliveries": duplicate_callbacks,
            "duplicate_message_deliveries": duplicate_messages,
            "unresolved": unresolved,
            "terminal_latencies_ms": terminal_ms,
            "table_statistics": table_statistics,
            "slow_statements": slow_statements,
        }

    @staticmethod
    def _slow_statements(session) -> list[dict[str, Any]]:
        try:
            rows = session.execute(
                text(
                    "SELECT query, calls, total_exec_time, mean_exec_time "
                    "FROM pg_stat_statements ORDER BY total_exec_time DESC LIMIT 10"
                )
            ).all()
        except Exception:
            session.rollback()
            return []
        return [
            {
                "query": str(row.query)[:1000],
                "calls": int(row.calls),
                "total_exec_ms": round(float(row.total_exec_time), 3),
                "mean_exec_ms": round(float(row.mean_exec_time), 3),
            }
            for row in rows
        ]

    def cleanup(self) -> None:
        for process in reversed(self.processes):
            _stop_process(process)
        if self.app_engine is not None:
            self.app_engine.dispose()
        try:
            broker = broker_connection(self.app_settings, connect_timeout=1)
            channel = broker.channel()
            declare(channel, self.app_settings)
            for queue_name in (
                work_queue(self.app_settings),
                activity_queue(self.app_settings),
                *(retry_queue(level, self.app_settings) for level in RETRY_LEVELS),
                resource_name("ledgerflow.dead.v1", self.app_settings),
            ):
                channel.queue_delete(queue_name)
            for exchange_name in (
                events_exchange(self.app_settings),
                retry_exchange(self.app_settings),
                dead_exchange(self.app_settings),
            ):
                channel.exchange_delete(exchange_name)
            channel.close()
            broker.close()
        except Exception:
            pass
        if self.app_database.startswith("lftest_") and self.processor_database.startswith(
            "lftest_"
        ):
            with psycopg.connect(
                host=self.base.db_host,
                port=self.base.db_port,
                user="postgres",
                password=self.base.secret("postgres_password"),
                dbname="postgres",
                autocommit=True,
            ) as admin:
                for database in (self.app_database, self.processor_database):
                    admin.execute(
                        "SELECT pg_terminate_backend(pid) FROM pg_stat_activity "
                        "WHERE datname=%s AND pid<>pg_backend_pid()",
                        (database,),
                    )
                    admin.execute(
                        sql.SQL("DROP DATABASE IF EXISTS {}").format(sql.Identifier(database))
                    )


def _read_observations(path: Path) -> list[dict[str, Any]]:
    if not path.exists():
        return []
    rows: list[dict[str, Any]] = []
    for line in path.read_text(encoding="utf-8").splitlines():
        try:
            row = json.loads(line)
            if isinstance(row, dict):
                rows.append(row)
        except json.JSONDecodeError:
            continue
    return rows


def _versions(settings: Settings) -> dict[str, Any]:
    packages = {}
    for package in ("ledgerflow", "fastapi", "sqlalchemy", "psycopg", "pika", "locust", "pytest"):
        try:
            packages[package] = version(package)
        except PackageNotFoundError:
            packages[package] = "not-installed-as-distribution"
    with psycopg.connect(
        host=settings.db_host,
        port=settings.db_port,
        user="postgres",
        password=settings.secret("postgres_password"),
        dbname="postgres",
    ) as connection:
        postgres = str(_first_value(connection.execute("SELECT version()")))
    return {"python": platform.python_version(), "packages": packages, "postgres": postgres}


def _verify(stack: LocalStack) -> tuple[bool, dict[str, Any]]:
    env = stack.env.copy()
    result = subprocess.run(
        [sys.executable, "-m", "ledgerflow.cli.main", "verify", "--json"],
        cwd=ROOT,
        env=env,
        check=False,
        capture_output=True,
        text=True,
        timeout=120,
    )
    try:
        report = json.loads(result.stdout)
    except json.JSONDecodeError:
        report = {"ok": False, "check_count": 0, "result": "invalid_json"}
    return result.returncode == 0 and report.get("ok") is True, report


def _locust_run(
    stack: LocalStack,
    plan: list[dict[str, Any]],
    *,
    clients: int,
    maximum_seconds: int,
    temp_directory: Path,
) -> tuple[list[dict[str, Any]], str | None]:
    manifest = temp_directory / "load-manifest.json"
    latency_path = temp_directory / "latencies.jsonl"
    manifest.write_text(
        json.dumps({"clients": clients, "orders": plan}, separators=(",", ":")), encoding="utf-8"
    )
    env = stack.env.copy()
    env["LEDGERFLOW_LOAD_MANIFEST"] = str(manifest)
    env["LEDGERFLOW_LOAD_LATENCIES"] = str(latency_path)
    api_url = f"http://127.0.0.1:{stack.api_port}"
    command = [
        sys.executable,
        "-m",
        "locust",
        "-f",
        str(ROOT / "benchmarks" / "locustfile.py"),
        "--headless",
        "--host",
        api_url,
        "--users",
        str(clients),
        "--spawn-rate",
        str(clients),
        "--run-time",
        f"{maximum_seconds}s",
        "--stop-timeout",
        "10",
        "--only-summary",
    ]
    log = (temp_directory / "locust.log").open("w", encoding="utf-8")
    process = subprocess.Popen(
        command,
        cwd=ROOT,
        env=env,
        stdout=log,
        stderr=subprocess.STDOUT,
        creationflags=getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0) if os.name == "nt" else 0,
    )
    stack.processes.append(process)
    stack.process_usage["locust"] = ProcessUsage(name="locust", pid=process.pid)
    started = time.monotonic()
    stopped_reason = None
    try:
        while process.poll() is None:
            stack.sample_processes()
            if psutil.virtual_memory().available < MIN_FREE_MEMORY_BYTES:
                stopped_reason = "free_memory_below_400_mib"
            elif shutil.disk_usage(temp_directory).free < MIN_FREE_DISK_BYTES:
                stopped_reason = "free_disk_below_512_mib"
            else:
                try:
                    if stack.database_bytes() > MAX_TEST_DATABASE_BYTES:
                        stopped_reason = "test_databases_exceeded_2_gib"
                except psycopg.Error:
                    stopped_reason = "database_limit_check_failed"
            if stopped_reason is not None:
                _stop_process(process)
                break
            if time.monotonic() - started > maximum_seconds + 30:
                stopped_reason = "load_time_limit_exceeded"
                _stop_process(process)
                break
            Event().wait(0.5)
    finally:
        if process.poll() is None:
            _stop_process(process)
        log.close()
    if process.returncode not in (0, -signal.SIGINT, 130) and stopped_reason is None:
        tail = (temp_directory / "locust.log").read_text(encoding="utf-8", errors="replace")[-1200:]
        raise RuntimeError(f"Locust failed with exit {process.returncode}: {tail}")
    return _read_observations(latency_path), stopped_reason


def _drain(stack: LocalStack, deadline_seconds: int) -> tuple[float, int]:
    started = time.monotonic()
    deadline = started + deadline_seconds
    final_backlog = 0
    while time.monotonic() < deadline:
        stack.sample_processes()
        with make_session_factory(stack.app_engine)() as session:
            unresolved = int(
                session.scalar(
                    select(func.count())
                    .select_from(Operation)
                    .where(Operation.status.not_in(("succeeded", "failed")))
                )
                or 0
            )
        final_backlog = stack.backlog()
        if unresolved == 0 and final_backlog == 0:
            return time.monotonic() - started, final_backlog
        Event().wait(0.25)
    return time.monotonic() - started, final_backlog


def _prepare_output(path_text: str, seed_value: int, profile: str) -> tuple[Path, Path, Path]:
    directory = Path(path_text).expanduser().resolve()
    directory.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ")
    stem = f"ledgerflow-{profile}-{seed_value}-{stamp}"
    return directory, directory / f"{stem}.json", directory / f"{stem}.md"


def run_benchmark(args: argparse.Namespace) -> dict[str, Any]:
    defaults = PROFILE_DEFAULTS[args.profile]
    order_count = args.orders or defaults["orders"]
    clients = args.clients or defaults["clients"]
    if order_count < 1:
        raise ValueError("--orders must be positive")
    maximum_clients = 10 if args.profile == "smoke" else 100
    if clients < 1 or clients > maximum_clients:
        raise ValueError(f"{args.profile} clients must be between 1 and {maximum_clients}")
    base = Settings()
    if args.profile == "scale" and order_count > 10_000:
        raise ValueError("scale profile is capped at 10000 distinct orders")
    _, result_path, markdown_path = _prepare_output(args.out, args.seed, args.profile)
    with tempfile.TemporaryDirectory(prefix="lftest-load-") as temporary:
        temp_directory = Path(temporary)
        stack = LocalStack(base, args.workers, temp_directory)
        started = time.monotonic()
        try:
            stack.migrate()
            stack.start_services()
            plan = stack.seed(order_count, clients, args.seed, args.impairment)
            if args.impairment == "faults":
                stack.set_faults(plan)
            load_started = time.monotonic()
            observations, stopped_reason = _locust_run(
                stack,
                plan,
                clients=clients,
                maximum_seconds=int(defaults["max_seconds"]),
                temp_directory=temp_directory,
            )
            drain_seconds, backlog = _drain(stack, int(defaults["drain_seconds"]))
            duration = time.monotonic() - load_started
            measured = stack.metrics()
            verify_ok, verify_report = _verify(stack)
            if not verify_ok:
                stopped_reason = stopped_reason or "ledgerflow_verify_failed"
            acceptance_latencies = [
                float(item["response_time_ms"])
                for item in observations
                if item.get("name") == "payment_accept" and item.get("status") == 202
            ]
            duplicate_retries = sum(
                item.get("name") == "payment_retry" and item.get("status") == 202
                for item in observations
            )
            planned_declines = sum(item["payment_method"] == "sim_decline" for item in plan)
            metadata = {
                "profile": args.profile,
                "impairment": args.impairment,
                "seed": args.seed,
                "worker_count": args.workers,
                "clients": clients,
                "duration_seconds": round(duration, 3),
                "startup_seconds": round(load_started - started, 3),
                "hardware": {
                    "platform": platform.platform(),
                    "processor": platform.processor() or "unknown",
                    "logical_cpu_count": psutil.cpu_count(logical=True),
                    "physical_cpu_count": psutil.cpu_count(logical=False),
                    "total_memory_mib": round(psutil.virtual_memory().total / (1024 * 1024), 1),
                },
                "versions": _versions(base),
                "limits": {
                    "max_duration_seconds": int(defaults["max_seconds"]),
                    "minimum_free_memory_mib": 400,
                    "minimum_free_disk_mib": 512,
                    "max_test_database_mib": round(MAX_TEST_DATABASE_BYTES / (1024 * 1024)),
                },
                "database_bytes": stack.database_bytes(),
                "process_resources": {
                    name: usage.json() for name, usage in stack.process_usage.items()
                },
                "table_statistics": measured["table_statistics"],
                "slowest_statements": measured["slow_statements"],
                "verification": {
                    "ok": verify_ok,
                    "checks": verify_report.get("checks", []),
                },
                "orders_with_timeout_fault": sum(bool(item["timeout"]) for item in plan),
                "orders_with_duplicate_callback_fault": sum(
                    bool(item["duplicate_callback"]) for item in plan
                ),
                "requested_order_retries": sum(bool(item["retry"]) for item in plan),
                "orders_with_planned_decline": planned_declines,
            }
            report = build_load_report(
                requested_orders=order_count,
                attempts=len(observations),
                acceptance_latencies_ms=acceptance_latencies,
                accepted_orders=measured["accepted_orders"],
                unique_operations=measured["unique_operations"],
                provider_operations=measured["provider_operations"],
                provider_successes=measured["provider_successes"],
                journals=measured["journals"],
                failures=measured["failures"],
                duplicate_http_attempts=duplicate_retries,
                duplicate_callback_deliveries=measured["duplicate_callback_deliveries"],
                duplicate_message_deliveries=measured["duplicate_message_deliveries"],
                backlog=backlog,
                unresolved=measured["unresolved"],
                terminal_latencies_ms=measured["terminal_latencies_ms"],
                duration_seconds=duration,
                drain_seconds=drain_seconds,
                stopped_reason=stopped_reason,
                metadata=metadata,
            )
            report["integrity_checks"]["ledgerflow_verify_passed"] = verify_ok
            settled = measured["accepted_orders"] == order_count and measured["unresolved"] == 0
            failures_explained = (
                measured["failures"] == planned_declines
                if settled
                else measured["failures"] <= planned_declines
            )
            report["integrity_checks"]["failures_are_planned_declines"] = failures_explained
            report["ok"] = bool(report["ok"] and verify_ok and failures_explained)
        finally:
            stack.cleanup()
    report["result_path"] = str(result_path)
    report["markdown_path"] = str(markdown_path)
    result_path.write_text(json.dumps(report, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    markdown_path.write_text(markdown_report(report), encoding="utf-8")
    return report


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--profile", choices=tuple(PROFILE_DEFAULTS), required=True)
    parser.add_argument("--impairment", choices=("none", "faults"), required=True)
    parser.add_argument("--seed", type=int, required=True)
    parser.add_argument("--out", required=True)
    parser.add_argument("--workers", type=int, default=2)
    parser.add_argument("--orders", type=int)
    parser.add_argument("--clients", type=int)
    args = parser.parse_args()
    if args.workers < 1 or args.workers > 20:
        parser.error("--workers must be between 1 and 20")
    try:
        report = run_benchmark(args)
    except (OSError, RuntimeError, TimeoutError, ValueError, psycopg.Error) as exc:
        print(
            json.dumps(
                {"kind": "ledgerflow_load_result", "ok": False, "error_type": type(exc).__name__},
                separators=(",", ":"),
            )
        )
        return 2
    print(json.dumps(report, separators=(",", ":")))
    return 0 if report["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
