"""Deterministic synthetic order submission workload for Locust."""

from __future__ import annotations

import itertools
import json
import os
import threading
from pathlib import Path
from typing import Any

from locust import HttpUser, constant, events, task

_manifest_path = Path(os.environ["LEDGERFLOW_LOAD_MANIFEST"])
_manifest = json.loads(_manifest_path.read_text(encoding="utf-8"))
_orders: list[dict[str, Any]] = _manifest["orders"]
_client_count = int(_manifest["clients"])
_slot = itertools.count()
_finished = 0
_finish_lock = threading.Lock()
_latency_path = Path(os.environ["LEDGERFLOW_LOAD_LATENCIES"])
_latency_path.write_text("", encoding="utf-8")
_latency_lock = threading.Lock()


@events.request.add_listener
def save_observation(
    request_type: str,
    name: str,
    response_time: float,
    response_length: int,
    response=None,
    context=None,
    exception=None,
    start_time=None,
    url=None,
    **kwargs,
) -> None:
    del request_type, response_length, context, start_time, url, kwargs
    status = int(response.status_code) if response is not None else None
    row = {
        "name": name,
        "response_time_ms": float(response_time),
        "status": status,
        "error": type(exception).__name__ if exception is not None else None,
    }
    with _latency_lock, _latency_path.open("a", encoding="utf-8") as output:
        output.write(json.dumps(row, separators=(",", ":")) + "\n")


class PaymentOrderUser(HttpUser):
    wait_time = constant(0)

    def on_start(self) -> None:
        self.slot = next(_slot)
        self.batch = _orders[self.slot :: _client_count]
        self.position = 0

    @task
    def submit_next_order(self) -> None:
        global _finished
        if self.position >= len(self.batch):
            self.stop()
            with _finish_lock:
                _finished += 1
                if _finished >= _client_count:
                    self.environment.runner.quit()
            return
        order = self.batch[self.position]
        self.position += 1
        self._submit(order, "payment_accept")
        if order["retry"]:
            self._submit(order, "payment_retry")

    def _submit(self, order: dict[str, Any], request_name: str) -> None:
        path = f"/v1/merchants/{order['merchant_id']}/payments"
        with self.client.post(
            path,
            name=request_name,
            headers={
                "Authorization": f"Bearer {order['api_key']}",
                "Idempotency-Key": order["idempotency_key"],
            },
            json={
                "order_reference": order["order_reference"],
                "amount_minor": order["amount_minor"],
                "currency": "GBP",
                "payment_method": order["payment_method"],
            },
            catch_response=True,
        ) as response:
            if response.status_code != 202:
                response.failure(f"unexpected_status_{response.status_code}")
                return
            try:
                body = response.json()
            except ValueError:
                response.failure("invalid_json_response")
                return
            if not isinstance(body, dict) or not isinstance(body.get("operation_id"), str):
                response.failure("missing_operation_id")
                return
            response.success()
