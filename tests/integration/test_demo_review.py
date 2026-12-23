"""Demo lab defects found in review: each test failed before its fix."""

from __future__ import annotations

import threading
from datetime import UTC, datetime, timedelta

import psycopg
import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select, text
from sqlalchemy.exc import OperationalError
from tests.integration.test_dashboard_api import _capture, _user

from ledgerflow.api.app import create_app
from ledgerflow.domain import demo
from ledgerflow.persistence.models import DemoRun, DemoStep

pytestmark = pytest.mark.integration


@pytest.fixture
def people(db):
    return _user(db, "review-demo-operator", "operator"), _user(
        db, "review-demo-reviewer", "reviewer"
    )


def _start(db, people) -> DemoRun:
    with db["factory"].begin() as session:
        return demo.create_demo_run(
            session,
            created_by_user_id=people[0],
            source_organisation_id=db["org"],
            operator_user_id=people[0],
            reviewer_user_id=people[1],
        )


def _claim(db, run: DemoRun, people) -> tuple[str, str]:
    with db["factory"].begin() as session:
        claimed = demo.claim_demo_step(session, run_id=run.id, actor_id=people[0])
        assert claimed is not None
        return claimed[1].id, claimed[2]


def _step_result(ok: bool) -> dict:
    return {"checks": [demo._check("amount captured", 12500, 12500 if ok else 12400)]}


def test_a_check_that_differs_fails_the_step_and_keeps_the_numbers(db, people, monkeypatch):
    cleared = []
    monkeypatch.setattr(demo, "_step_one", lambda *_args: _step_result(ok=False))
    monkeypatch.setattr(demo, "clear_demo_faults", lambda *args: cleared.append(args[-1]))
    run = _start(db, people)
    demo.perform_demo_step(db["factory"], db["settings"], run.id, *_claim(db, run, people))
    with db["factory"]() as session:
        step = session.scalar(
            select(DemoStep).where(DemoStep.run_id == run.id, DemoStep.number == 1)
        )
        assert step.status == "failed" and session.get(DemoRun, run.id).status == "failed"
        assert step.checks[0]["actual"] == 12400
        assert "amount captured" in step.failure_sentence
    assert cleared == [run.merchant_id]


def test_abandoned_runs_do_not_block_a_new_one(db, people):
    assert len({_start(db, people).id for _ in range(5)}) == 5


def test_a_finishing_step_waits_for_the_run_before_it_locks_the_step(db, people, monkeypatch):
    """claim_demo_step locks run, then step; the opposite order here would deadlock with it."""
    monkeypatch.setattr(demo, "_step_one", lambda *_args: _step_result(ok=True))
    run = _start(db, people)
    step_id, token = _claim(db, run, people)
    with db["factory"]() as holder:
        holder.execute(text("SELECT id FROM demo_runs WHERE id=:id FOR UPDATE"), {"id": run.id})
        worker = threading.Thread(
            target=demo.perform_demo_step,
            args=(db["factory"], db["settings"], run.id, step_id, token),
        )
        worker.start()
        worker.join(timeout=2)
        assert worker.is_alive()
        try:
            holder.execute(
                text("SELECT id FROM demo_steps WHERE id=:id FOR UPDATE NOWAIT"), {"id": step_id}
            )
        except OperationalError:
            pytest.fail("the finishing step holds the step row while it waits for the run row")
        finally:
            holder.rollback()
            worker.join(timeout=10)
    with db["factory"]() as session:
        assert session.get(DemoStep, step_id).status == "passed"


def test_statement_period_belongs_to_the_run_and_not_to_the_clock(db, people):
    """A run that continues after midnight must correct the same statement."""
    sent = []

    class Client:
        def post(self, _url, *, headers, json):
            del headers
            sent.append((json["start"], json["end"]))
            body = {"merchant_id": json["merchant_id"], "currency": "GBP"}
            return type("Response", (), {"status_code": 200, "json": lambda _self: body})()

    run = _start(db, people)
    run.created_at = datetime(2026, 1, 15, 23, 58, tzinfo=UTC)
    demo._issue_statement(Client(), db["settings"], run)
    start, end = (datetime.fromisoformat(value.replace("Z", "+00:00")) for value in sent[0])
    assert start <= run.created_at and end >= run.created_at + timedelta(hours=23)


def test_only_demo_merchants_send_database_notifications(db, people):
    """NOTIFY takes a lock on the whole server at commit, so ordinary payments must not use it."""
    settings = db["settings"]
    with psycopg.connect(
        host=settings.db_host,
        port=settings.db_port,
        dbname=db["database"],
        user="ledgerflow_app",
        password=settings.ledgerflow_db_app_password.get_secret_value(),
        autocommit=True,
    ) as listener:
        listener.execute("LISTEN ledgerflow_operation_status")
        _capture(db, "REVIEW-NOTIFY")
        assert list(listener.notifies(timeout=1, stop_after=1)) == []


def test_showcase_session_is_read_only_and_evidence_outage_is_not_a_crash(db, people):
    run = _start(db, people)
    with db["factory"].begin() as session:
        session.get(DemoRun, run.id).status = "passed"
    settings = db["settings"].model_copy(
        update={"ledgerflow_demo_enabled": True, "processor_base_url": "http://127.0.0.1:9"}
    )
    client = TestClient(create_app(settings, db["factory"]), raise_server_exceptions=False)
    view = client.post("/v1/auth/showcase").json()
    assert client.get(f"/v1/demo/runs/{run.id}/evidence").status_code == 503
    left = client.post("/v1/auth/logout", headers={"X-CSRF-Token": view["csrf_token"]})
    assert left.status_code == 403
    assert client.get("/v1/auth/me").status_code == 200
