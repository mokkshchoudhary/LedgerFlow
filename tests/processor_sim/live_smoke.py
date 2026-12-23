"""Start the real local service, exercise capture and lookup, then stop it."""

from __future__ import annotations

import subprocess
import sys
import time

import httpx

from processor_sim.config import get_settings


def main() -> None:
    process = subprocess.Popen(
        [sys.executable, "-m", "processor_sim.main", "serve"],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    client = httpx.Client(base_url="http://127.0.0.1:8101", timeout=1)
    try:
        deadline = time.monotonic() + 15
        while time.monotonic() < deadline:
            try:
                if client.get("/health/ready").status_code == 200:
                    break
            except httpx.HTTPError:
                pass
            time.sleep(0.1)
        else:
            raise RuntimeError("processor-sim did not become ready on 127.0.0.1:8101")

        settings = get_settings()
        headers = {"Authorization": f"Bearer {settings.processor_api_token.get_secret_value()}"}
        payload = {
            "reference": "cap_live_smoke_20261222",
            "merchant_id": "mer_live_smoke",
            "amount_minor": 12500,
            "currency": "GBP",
            "payment_method": "sim_success",
            "original_reference": None,
            "correlation_id": "cor_live_smoke",
        }
        capture = client.post("/captures", headers=headers, json=payload)
        assert capture.status_code == 200, capture.text
        lookup = client.get("/operations/cap_live_smoke_20261222", headers=headers)
        assert lookup.status_code == 200 and lookup.json() == capture.json(), lookup.text
        operation_status = lookup.json()["status"]
        print(
            f"capture={capture.status_code} lookup={lookup.status_code} status={operation_status}"
        )
    finally:
        client.close()
        process.terminate()
        try:
            process.wait(timeout=5)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait()


if __name__ == "__main__":
    main()
