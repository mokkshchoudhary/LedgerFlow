from __future__ import annotations

import hashlib
import hmac
import json
import socket
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta
from queue import Queue

import httpx
import pytest
import uvicorn
from fastapi import FastAPI, Request
from fastapi.responses import Response


def payload(reference: str, amount: int = 12500, **overrides: object) -> dict[str, object]:
    body: dict[str, object] = {
        "reference": reference,
        "merchant_id": "mer_contract",
        "amount_minor": amount,
        "currency": "GBP",
        "payment_method": "sim_success",
        "original_reference": None,
        "correlation_id": "cor_contract",
    }
    body.update(overrides)
    return body


def test_health_auth_and_operation_contract(client, api_headers):
    assert client.get("/health/live").json() == {"status": "live"}
    assert client.get("/health/ready").status_code == 200
    assert client.post("/captures", json=payload("cap_auth")).status_code == 401
    response = client.post("/captures", headers=api_headers, json=payload("cap_contract"))
    assert response.status_code == 200
    assert set(response.json()) == {
        "reference",
        "provider_operation_id",
        "kind",
        "status",
        "failure_code",
        "merchant_id",
        "amount_minor",
        "currency",
        "original_reference",
        "effective_at",
        "recorded_at",
    }
    assert client.get("/operations/cap_contract", headers=api_headers).json() == response.json()
    assert client.get("/operations/absent", headers=api_headers).status_code == 404


def test_conflict_retry_and_provider_balance(client, api_headers):
    merchant = "mer_balance"
    first = client.post(
        "/captures", headers=api_headers, json=payload("cap_repeat", merchant_id=merchant)
    ).json()
    second = client.post(
        "/captures", headers=api_headers, json=payload("cap_repeat", merchant_id=merchant)
    ).json()
    assert first == second
    assert (
        client.post(
            "/captures",
            headers=api_headers,
            json=payload("cap_repeat", 12501, merchant_id=merchant),
        ).status_code
        == 409
    )
    refund = payload(
        "ref_once", 2500, merchant_id=merchant, payment_method=None, original_reference="cap_repeat"
    )
    assert client.post("/refunds", headers=api_headers, json=refund).json()["status"] == "succeeded"
    too_much = payload(
        "ref_over",
        11000,
        merchant_id=merchant,
        payment_method=None,
        original_reference="cap_repeat",
    )
    assert (
        client.post("/refunds", headers=api_headers, json=too_much).json()["failure_code"]
        == "original_not_refundable"
    )
    payout = payload("pay_over", 11000, merchant_id=merchant, payment_method=None)
    payout_result = client.post("/payouts", headers=api_headers, json=payout).json()
    assert payout_result["failure_code"] == "insufficient_provider_balance", payout_result


def test_fault_admin_hold_release_and_faults(client, api_headers, admin_headers):
    assert (
        client.get(
            "/admin/faults", headers=admin_headers, params={"merchant_id": "mer_contract"}
        ).status_code
        == 200
    )
    fault = client.post(
        "/admin/faults",
        headers=admin_headers,
        json={
            "merchant_id": "mer_drop",
            "fault": "accept_then_drop_response",
            "count": 1,
            "params": {},
            "expires_in_seconds": 60,
        },
    )
    assert fault.status_code == 201
    hold = client.post(
        "/admin/faults",
        headers=admin_headers,
        json={
            "merchant_id": "mer_hold",
            "fault": "hold_callbacks",
            "params": {},
        },
    )
    assert hold.status_code == 201
    response = client.post(
        "/captures", headers=api_headers, json=payload("cap_held", merchant_id="mer_hold")
    )
    assert response.status_code == 200
    released = client.post(
        "/admin/callbacks/release", headers=admin_headers, json={"merchant_id": "mer_hold"}
    )
    assert released.json()["released"] == 1
    assert (
        client.delete(f"/admin/faults/{hold.json()['fault_id']}", headers=admin_headers).status_code
        == 404
    )


def test_statement_revisions_and_half_open_interval(client, api_headers, admin_headers):
    body = payload("cap_statement", 12500, merchant_id="mer_stmt")
    created = client.post("/captures", headers=api_headers, json=body).json()
    start = datetime.fromisoformat(created["effective_at"].replace("Z", "+00:00"))
    request = {
        "merchant_id": "mer_stmt",
        "currency": "GBP",
        "start": (start - timedelta(seconds=1)).isoformat(),
        "end": (start + timedelta(seconds=1)).isoformat(),
    }
    first = client.post("/statements", headers=api_headers, json=request).json()
    repeated = client.post("/statements", headers=api_headers, json=request).json()
    assert first["revision"] == repeated["revision"] == 1
    assert first["closing_balance_minor"] == 12500
    csv_response = client.get(
        f"/statements/{first['statement_id']}/revisions/1?format=csv", headers=api_headers
    )
    assert (
        csv_response.text.splitlines()[0]
        == "line_id,operation_reference,kind,amount_minor,currency,effective_at"
    )
    edge_request = {
        **request,
        "start": created["effective_at"],
        "end": (start + timedelta(seconds=1)).isoformat(),
    }
    edge = client.post("/statements", headers=api_headers, json=edge_request).json()
    assert edge["lines"][0]["operation_reference"] == "cap_statement"


def test_admin_hidden_when_disabled(client, admin_headers, monkeypatch):
    from processor_sim.app import settings

    monkeypatch.setattr(settings, "processor_admin_enabled", False)
    assert (
        client.get(
            "/admin/faults", headers=admin_headers, params={"merchant_id": "mer_contract"}
        ).status_code
        == 404
    )
    monkeypatch.setattr(settings, "processor_admin_enabled", True)


def test_concurrent_identical_requests_converge(client, api_headers):
    request = payload("cap_concurrent", merchant_id="mer_concurrent")

    def submit(_index: int) -> dict[str, object]:
        response = client.post("/captures", headers=api_headers, json=request)
        assert response.status_code == 200
        return response.json()

    with ThreadPoolExecutor(max_workers=20) as pool:
        results = list(pool.map(submit, range(20)))
    assert all(result == results[0] for result in results)
    inspected = client.get(
        "/inspector/operations", headers=api_headers, params={"merchant_id": "mer_concurrent"}
    ).json()["items"]
    assert len(inspected) == 1
    assert inspected[0]["attempt_count"] == 20


def test_faulted_statement_revision_corrects_without_reuse(client, api_headers, admin_headers):
    merchant = "mer_statement_fault"
    client.post(
        "/captures", headers=api_headers, json=payload("cap_fault_statement", merchant_id=merchant)
    )
    client.post(
        "/refunds",
        headers=api_headers,
        json=payload(
            "ref_fault_statement",
            2500,
            merchant_id=merchant,
            payment_method=None,
            original_reference="cap_fault_statement",
        ),
    )
    fault = client.post(
        "/admin/faults",
        headers=admin_headers,
        json={
            "merchant_id": merchant,
            "fault": "statement_amount_error",
            "params": {"kind": "refund", "amount_delta_minor": 100},
        },
    )
    assert fault.status_code == 201
    request = {
        "merchant_id": merchant,
        "currency": "GBP",
        "start": "2000-01-01T00:00:00Z",
        "end": "2100-01-01T00:00:00Z",
    }
    wrong = client.post("/statements", headers=api_headers, json=request).json()
    corrected = client.post("/statements", headers=api_headers, json=request).json()
    assert wrong["revision"] == 1 and wrong["closing_balance_minor"] == 10100
    assert (
        next(line for line in wrong["lines"] if line["kind"] == "refund")["amount_minor"] == -2400
    )
    assert corrected["revision"] == 2 and corrected["closing_balance_minor"] == 10000
    assert (
        next(line for line in corrected["lines"] if line["kind"] == "refund")["amount_minor"]
        == -2500
    )


def test_remaining_operation_and_callback_fault_effects(client, api_headers, admin_headers):
    from sqlalchemy import select

    from processor_sim.db import SessionLocal
    from processor_sim.models import CallbackEvent, Operation, OperationAttempt

    def install(merchant: str, fault_name: str, params: dict[str, object] | None = None) -> None:
        result = client.post(
            "/admin/faults",
            headers=admin_headers,
            json={"merchant_id": merchant, "fault": fault_name, "params": params or {}},
        )
        assert result.status_code == 201

    install("mer_fault_unavailable", "unavailable")
    unavailable = client.post(
        "/captures",
        headers=api_headers,
        json=payload("cap_unavailable", merchant_id="mer_fault_unavailable"),
    )
    assert unavailable.status_code == 503
    with SessionLocal() as db:
        attempt = db.scalar(
            select(OperationAttempt).where(OperationAttempt.reference == "cap_unavailable")
        )
        assert attempt is not None and attempt.result == "unavailable"
        assert db.scalar(select(Operation).where(Operation.reference == "cap_unavailable")) is None

    install("mer_fault_delay", "delay_response", {"delay_ms": 25})
    began = time.monotonic()
    delayed = client.post(
        "/captures",
        headers=api_headers,
        json=payload("cap_delay", merchant_id="mer_fault_delay"),
    )
    assert delayed.status_code == 200 and time.monotonic() - began >= 0.02

    install("mer_fault_decline", "decline", {"kind": "capture"})
    declined = client.post(
        "/captures",
        headers=api_headers,
        json=payload("cap_decline", merchant_id="mer_fault_decline"),
    )
    assert declined.json()["status"] == "failed"
    assert declined.json()["failure_code"] == "declined"

    install("mer_fault_lost", "lose_callback")
    client.post(
        "/captures",
        headers=api_headers,
        json=payload("cap_lost_callback", merchant_id="mer_fault_lost"),
    )
    with SessionLocal() as db:
        lost = db.scalar(
            select(CallbackEvent).join(Operation).where(Operation.reference == "cap_lost_callback")
        )
        assert lost is not None and lost.state == "lost"

    merchant = "mer_fault_stale"
    install(merchant, "hold_callbacks")
    install(merchant, "stale_processing_after_final")
    install(merchant, "callback_amount_mismatch", {"amount_delta_minor": 100})
    client.post(
        "/captures",
        headers=api_headers,
        json=payload("cap_stale_mismatch", merchant_id=merchant),
    )
    with SessionLocal() as db:
        events = list(
            db.scalars(
                select(CallbackEvent)
                .join(Operation)
                .where(Operation.reference == "cap_stale_mismatch")
            ).all()
        )
        events.sort(key=lambda event: event.event_type)
        assert [event.event_type for event in events] == [
            "operation.processing",
            "operation.succeeded",
        ]
        assert all(event.state == "held" for event in events)
        assert events[-1].amount_delta_minor == 100


@pytest.fixture
def callback_receiver(monkeypatch):
    from processor_sim.app import settings
    from processor_sim.config import get_settings

    received: Queue[tuple[bytes, dict[str, str]]] = Queue()
    receiver = FastAPI()
    secret = get_settings().callback_signing_secret.get_secret_value().encode()

    @receiver.post("/callbacks")
    async def callback(request: Request) -> Response:
        raw = await request.body()
        headers = {
            "timestamp": request.headers["x-sim-timestamp"],
            "delivery_id": request.headers["x-sim-delivery-id"],
            "signature": request.headers["x-sim-signature"],
        }
        expected = hmac.new(
            secret, headers["timestamp"].encode() + b"." + raw, hashlib.sha256
        ).hexdigest()
        accepted = hmac.compare_digest(headers["signature"], f"v1={expected}")
        received.put((raw, headers))
        return Response(status_code=202 if accepted else 401)

    receiver_socket = socket.socket()
    receiver_socket.bind(("127.0.0.1", 0))
    receiver_port = receiver_socket.getsockname()[1]
    receiver_socket.close()
    receiver_server = uvicorn.Server(
        uvicorn.Config(receiver, host="127.0.0.1", port=receiver_port, log_level="critical")
    )
    receiver_thread = threading.Thread(target=receiver_server.run, daemon=True)
    receiver_thread.start()
    deadline = time.monotonic() + 5
    while not receiver_server.started and time.monotonic() < deadline:
        threading.Event().wait(0.01)
    assert receiver_server.started
    monkeypatch.setattr(
        settings, "ledgerflow_callback_url", f"http://127.0.0.1:{receiver_port}/callbacks"
    )
    yield received, secret
    receiver_server.should_exit = True
    receiver_thread.join(timeout=5)
    assert not receiver_thread.is_alive()


def test_callback_signature_bytes_and_duplicate_delivery_identity(
    client, api_headers, admin_headers, callback_receiver
):
    received, secret = callback_receiver
    merchant = "mer_callbacks"
    for fault_name, params in (
        ("duplicate_callback", {"copies": 2}),
        ("callback_bad_signature", {}),
    ):
        response = client.post(
            "/admin/faults",
            headers=admin_headers,
            json={"merchant_id": merchant, "fault": fault_name, "params": params},
        )
        assert response.status_code == 201
    client.post(
        "/captures", headers=api_headers, json=payload("cap_callbacks", merchant_id=merchant)
    )
    records: list[tuple[bytes, dict[str, str]]] = []
    deadline = time.monotonic() + 10
    while len(records) < 2 and time.monotonic() < deadline:
        raw, headers = received.get(timeout=max(0.01, deadline - time.monotonic()))
        if json.loads(raw)["operation_reference"] == "cap_callbacks":
            records.append((raw, headers))
    assert len(records) == 2
    assert len({json.loads(raw)["event_id"] for raw, _ in records}) == 1
    assert len({headers["delivery_id"] for _, headers in records}) == 2
    checks = []
    for raw, headers in records:
        expected = hmac.new(
            secret, headers["timestamp"].encode() + b"." + raw, hashlib.sha256
        ).hexdigest()
        checks.append(hmac.compare_digest(headers["signature"], f"v1={expected}"))
    assert sorted(checks) == [False, True]


def test_two_copies_are_sent_twice_and_both_are_recorded(
    client, api_headers, admin_headers, callback_receiver
):
    """The first copy gave its lease back, so the event was claimed and sent again: 15 times."""
    received, _ = callback_receiver
    merchant = "mer_two_copies"
    client.post(
        "/admin/faults",
        headers=admin_headers,
        json={"merchant_id": merchant, "fault": "duplicate_callback", "params": {"copies": 2}},
    )
    client.post(
        "/captures", headers=api_headers, json=payload("cap_two_copies", merchant_id=merchant)
    )

    def event() -> dict:
        items = client.get(
            "/inspector/operations", headers=api_headers, params={"merchant_id": merchant}
        ).json()["items"]
        return items[0]["callbacks"][0]

    deadline = time.monotonic() + 10
    while event()["state"] != "delivered" and time.monotonic() < deadline:
        threading.Event().wait(0.05)
    assert event()["state"] == "delivered"
    assert len(event()["deliveries"]) == 2
    # Callbacks of earlier tests can arrive here as well.
    sent = [json.loads(received.get()[0])["operation_reference"] for _ in range(received.qsize())]
    assert sent.count("cap_two_copies") == 2


def test_drop_response_over_real_socket_then_lookup(
    client, api_headers, admin_headers, processor_app
):
    sock = socket.socket()
    sock.bind(("127.0.0.1", 0))
    port = sock.getsockname()[1]
    sock.close()
    server = uvicorn.Server(
        uvicorn.Config(
            processor_app,
            host="127.0.0.1",
            port=port,
            log_level="critical",
            http="processor_sim.protocol:ProcessorH11Protocol",
        )
    )
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    deadline = time.monotonic() + 5
    while not server.started and time.monotonic() < deadline:
        threading.Event().wait(0.01)
    assert server.started is True
    with httpx.Client(base_url=f"http://127.0.0.1:{port}", timeout=2) as wire:
        wire.post(
            "/admin/faults",
            headers=admin_headers,
            json={
                "merchant_id": "mer_socket",
                "fault": "accept_then_drop_response",
                "params": {},
            },
        )
        try:
            wire.post(
                "/captures",
                headers=api_headers,
                json=payload("cap_socket", merchant_id="mer_socket"),
            )
        except httpx.TransportError:
            pass
        else:
            raise AssertionError("expected transport error after committed provider operation")
        lookup = wire.get("/operations/cap_socket", headers=api_headers)
        assert lookup.status_code == 200
        assert lookup.json()["status"] == "succeeded"
    server.should_exit = True
    thread.join(timeout=5)
    assert not thread.is_alive()


def test_refund_and_payout_never_overdraw_provider_balance(client, api_headers):
    merchant = "mer_balance_race"
    assert (
        client.post(
            "/captures",
            headers=api_headers,
            json=payload("bal_cap", merchant_id=merchant, amount_minor=12500),
        ).json()["status"]
        == "succeeded"
    )
    assert (
        client.post(
            "/payouts",
            headers=api_headers,
            json=payload("bal_pay", merchant_id=merchant, payment_method=None, amount=12250),
        ).json()["status"]
        == "succeeded"
    )
    refund = client.post(
        "/refunds",
        headers=api_headers,
        json=payload(
            "bal_ref",
            merchant_id=merchant,
            payment_method=None,
            amount=2500,
            original_reference="bal_cap",
        ),
    )
    assert refund.json()["failure_code"] == "insufficient_provider_balance"
    assert (
        client.post(
            "/payouts",
            headers=api_headers,
            json=payload("bal_pay2", merchant_id=merchant, payment_method=None, amount=251),
        ).json()["failure_code"]
        == "insufficient_provider_balance"
    )

    merchant = "mer_balance_concurrent"
    client.post(
        "/captures",
        headers=api_headers,
        json=payload("race_cap", merchant_id=merchant, amount=12500),
    )
    requests = [
        (
            "/refunds",
            payload(
                "race_ref",
                merchant_id=merchant,
                payment_method=None,
                amount=10000,
                original_reference="race_cap",
            ),
        ),
        ("/payouts", payload("race_pay", merchant_id=merchant, payment_method=None, amount=10000)),
    ]
    from concurrent.futures import ThreadPoolExecutor

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(
            pool.map(
                lambda item: client.post(item[0], headers=api_headers, json=item[1]).json(),
                requests,
            )
        )
    assert sum(result["status"] == "succeeded" for result in results) == 1


@pytest.mark.parametrize(
    "kind,path,original",
    [
        ("capture", "/captures", None),
        ("refund", "/refunds", "fault_cap"),
        ("payout", "/payouts", None),
    ],
)
@pytest.mark.parametrize(
    "fault_name,params,expected",
    [
        ("decline", {"kind": "KIND"}, "failed"),
        ("callback_amount_mismatch", {"amount_delta_minor": 9}, "succeeded"),
    ],
)
def test_kind_scoped_faults_apply_to_all_operation_kinds(
    client, api_headers, admin_headers, kind, path, original, fault_name, params, expected
):
    merchant = f"mer_fault_{kind}_{fault_name}"
    if kind != "capture":
        client.post(
            "/captures",
            headers=api_headers,
            json=payload(f"fault_cap_{kind}_{fault_name}", merchant_id=merchant, amount=5000),
        )
    if fault_name == "decline":
        params = {"kind": kind}
    client.post(
        "/admin/faults",
        headers=admin_headers,
        json={"merchant_id": merchant, "fault": fault_name, "params": params},
    )
    data = payload(
        f"fault_{kind}_{fault_name}",
        merchant_id=merchant,
        payment_method="sim_success" if kind == "capture" else None,
        amount=100,
        original_reference=f"fault_cap_{kind}_{fault_name}" if kind == "refund" else original,
    )
    result = client.post(path, headers=api_headers, json=data).json()
    assert result["status"] == expected
    if fault_name == "callback_amount_mismatch":
        from sqlalchemy import select

        from processor_sim.db import SessionLocal
        from processor_sim.models import CallbackEvent, Operation

        with SessionLocal() as db:
            event = db.scalar(
                select(CallbackEvent)
                .join(Operation)
                .where(
                    Operation.reference == data["reference"],
                    CallbackEvent.event_type == "operation.succeeded",
                )
            )
            assert event and event.amount_delta_minor == 9


def test_fault_selection_skips_older_nonmatching_kind(client, api_headers, admin_headers):
    merchant = "mer_fault_order"
    for kind in ("payout", "capture"):
        client.post(
            "/admin/faults",
            headers=admin_headers,
            json={"merchant_id": merchant, "fault": "decline", "params": {"kind": kind}},
        )
    response = client.post(
        "/captures", headers=api_headers, json=payload("fault_order", merchant_id=merchant)
    )
    assert response.json()["failure_code"] == "declined"


def test_timestamp_precision_validation_and_unknown_routes(client, api_headers):
    from datetime import timedelta

    merchant = "mer_precise"
    client.post("/captures", headers=api_headers, json=payload("precise_cap", merchant_id=merchant))
    # A tight interval around the provider timestamp must retain its precision.
    from sqlalchemy import select

    from processor_sim.db import SessionLocal
    from processor_sim.models import Operation

    with SessionLocal() as db:
        effective = db.scalar(
            select(Operation.effective_at).where(Operation.reference == "precise_cap")
        )
    assert effective is not None
    start, end = effective - timedelta(microseconds=1), effective + timedelta(microseconds=1)
    result = client.post(
        "/statements",
        headers=api_headers,
        json={
            "merchant_id": merchant,
            "start": start.isoformat(),
            "end": end.isoformat(),
            "currency": "GBP",
        },
    ).json()
    assert len(result["lines"]) == 1
    wider = client.post(
        "/statements",
        headers=api_headers,
        json={
            "merchant_id": merchant,
            "start": (effective - timedelta(microseconds=2)).isoformat(),
            "end": end.isoformat(),
            "currency": "GBP",
        },
    ).json()
    assert wider["lines"] and wider["statement_id"] != result["statement_id"]
    csv_result = client.get(
        f"/statements/{result['statement_id']}/revisions/1?format=csv", headers=api_headers
    )
    assert "." in csv_result.text.splitlines()[1]
    assert client.get("/definitely-missing").status_code == 404
    assert client.get("/captures").status_code == 405


def test_correlation_and_merchant_ids_are_rejected_before_commit(client, api_headers):
    for field, value in (("correlation_id", "bad\nheader"), ("merchant_id", "bad\nmerchant")):
        data = payload("safe_" + field)
        data[field] = value
        response = client.post("/captures", headers=api_headers, json=data)
        assert response.status_code == 422
        assert value not in response.text


def test_statement_revision_is_serialized_and_fault_waits_for_matching_line(
    client, api_headers, admin_headers
):
    from concurrent.futures import ThreadPoolExecutor

    from sqlalchemy import func, select

    from processor_sim.db import SessionLocal
    from processor_sim.models import StatementRevision

    merchant = "mer_statement_lock"
    client.post(
        "/captures", headers=api_headers, json=payload("stmt_lock_cap", merchant_id=merchant)
    )
    client.post(
        "/admin/faults",
        headers=admin_headers,
        json={
            "merchant_id": merchant,
            "fault": "statement_amount_error",
            "params": {"kind": "payout", "amount_delta_minor": -10},
        },
    )
    request_body = {
        "merchant_id": merchant,
        "start": "2020-01-01T00:00:00Z",
        "end": "2030-01-01T00:00:00Z",
        "currency": "GBP",
    }
    with ThreadPoolExecutor(max_workers=2) as pool:
        responses = list(
            pool.map(
                lambda _: client.post("/statements", headers=api_headers, json=request_body),
                range(2),
            )
        )
    assert [response.status_code for response in responses] == [200, 200]
    assert responses[0].json()["revision"] == responses[1].json()["revision"] == 1
    client.post(
        "/payouts",
        headers=api_headers,
        json=payload("stmt_lock_pay", merchant_id=merchant, payment_method=None, amount=100),
    )
    revised = client.post("/statements", headers=api_headers, json=request_body).json()
    assert revised["revision"] == 2
    assert (
        next(line for line in revised["lines"] if line["kind"] == "payout")["amount_minor"] == -110
    )
    with SessionLocal() as db:
        assert (
            db.scalar(
                select(func.count())
                .select_from(StatementRevision)
                .where(StatementRevision.merchant_id == merchant)
            )
            == 2
        )


def test_validation_errors_are_redacted_and_bodies_are_limited(client, api_headers):
    bad = payload("safe_validation")
    bad["secret_card_number"] = "4242424242424242"
    response = client.post("/captures", headers=api_headers, json=bad)
    assert response.status_code == 422
    assert "secret_card_number" in response.text and "4242424242424242" not in response.text
    oversized = client.post(
        "/captures",
        headers={**api_headers, "Content-Type": "application/json"},
        content=b" " * 70000,
    )
    assert oversized.status_code == 413
    from processor_sim.app import AuthError, _auth

    with pytest.raises(AuthError):
        _auth("Bearer ☃")


def test_concurrent_identical_payout_retry_checks_balance_once(client, api_headers, monkeypatch):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Lock

    from sqlalchemy import select

    import processor_sim.operations as operations
    from processor_sim.db import SessionLocal
    from processor_sim.models import OperationAttempt

    merchant = "mer_same_ref_race"
    client.post(
        "/captures", headers=api_headers, json=payload("same_ref_cap", merchant_id=merchant)
    )
    original = operations._balance
    calls = 0
    lock = Lock()

    def counted(db, merchant_id):
        nonlocal calls
        with lock:
            calls += 1
        return original(db, merchant_id)

    monkeypatch.setattr(operations, "_balance", counted)
    request_body = payload("same_ref_pay", merchant_id=merchant, payment_method=None, amount=1000)
    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(
            pool.map(
                lambda _: client.post("/payouts", headers=api_headers, json=request_body), range(2)
            )
        )
    assert [result.status_code for result in results] == [200, 200]
    assert results[0].json() == results[1].json()
    assert calls == 1
    with SessionLocal() as db:
        attempts = db.scalars(
            select(OperationAttempt).where(OperationAttempt.reference == "same_ref_pay")
        ).all()
    assert sorted(attempt.result for attempt in attempts) == ["created", "replayed"]


def test_runtime_grants_protect_immutable_rows_and_statement_truncate(client):
    from sqlalchemy import text

    from processor_sim.db import engine

    with engine.connect() as connection:
        assert connection.execute(
            text("SELECT NOT has_table_privilege(current_user, 'operations', 'UPDATE')")
        ).scalar_one()
        assert connection.execute(
            text("SELECT NOT has_table_privilege(current_user, 'operation_attempts', 'DELETE')")
        ).scalar_one()
        assert connection.execute(
            text("SELECT NOT has_table_privilege(current_user, 'callback_deliveries', 'UPDATE')")
        ).scalar_one()
        with pytest.raises(Exception):
            connection.execute(text("TRUNCATE statement_lines"))


def test_hung_callback_receiver_does_not_delay_live_health(client, api_headers, monkeypatch):
    import asyncio

    from processor_sim.app import settings

    entered = threading.Event()
    release = threading.Event()
    receiver = FastAPI()

    @receiver.post("/callbacks")
    async def hang(_: Request) -> Response:
        entered.set()
        await asyncio.to_thread(release.wait)
        return Response(status_code=202)

    receiver_socket = socket.socket()
    receiver_socket.bind(("127.0.0.1", 0))
    port = receiver_socket.getsockname()[1]
    receiver_socket.close()
    server = uvicorn.Server(
        uvicorn.Config(receiver, host="127.0.0.1", port=port, log_level="critical")
    )
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    deadline = time.monotonic() + 5
    while not server.started and time.monotonic() < deadline:
        threading.Event().wait(0.01)
    assert server.started
    monkeypatch.setattr(settings, "ledgerflow_callback_url", f"http://127.0.0.1:{port}/callbacks")
    try:
        client.post("/captures", headers=api_headers, json=payload("cap_hung_receiver"))
        assert entered.wait(2)
        began = time.monotonic()
        health = client.get("/health/live")
        assert health.status_code == 200
        assert time.monotonic() - began < 0.2
    finally:
        release.set()
        server.should_exit = True
        thread.join(timeout=5)
        assert not thread.is_alive()
