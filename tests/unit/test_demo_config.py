from __future__ import annotations

import json
import os
import subprocess
import sys

import pytest

from ledgerflow.api.app import create_app
from ledgerflow.config import get_settings


@pytest.mark.parametrize(
    ("enabled", "api_retains_admin_token"),
    [("false", False), ("true", True)],
)
def test_processor_admin_token_is_only_given_to_enabled_api_demo(
    monkeypatch: pytest.MonkeyPatch, enabled: str, api_retains_admin_token: bool
) -> None:
    monkeypatch.setenv("LEDGERFLOW_DB_APP_PASSWORD", "application-test-secret")
    monkeypatch.setenv("RABBITMQ_PASSWORD", "rabbit-test-secret")
    monkeypatch.setenv("CALLBACK_SIGNING_SECRET", "callback-test-secret")
    monkeypatch.setenv("PROCESSOR_ADMIN_TOKEN", "admin-test-secret")
    monkeypatch.setenv("LEDGERFLOW_DEMO_ENABLED", enabled)
    get_settings.cache_clear()
    try:
        api_settings = get_settings("api")
        assert (api_settings.processor_admin_token is not None) is api_retains_admin_token
        app = create_app(api_settings, session_factory=object())
        assert (app.state.settings.processor_admin_token is not None) is api_retains_admin_token
        bootstrap_settings = get_settings("bootstrap")
        assert bootstrap_settings.processor_admin_token is None
    finally:
        get_settings.cache_clear()


def test_enabled_api_demo_requires_processor_admin_token(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("LEDGERFLOW_DB_APP_PASSWORD", "application-test-secret")
    monkeypatch.setenv("RABBITMQ_PASSWORD", "rabbit-test-secret")
    monkeypatch.setenv("CALLBACK_SIGNING_SECRET", "callback-test-secret")
    monkeypatch.setenv("PROCESSOR_ADMIN_TOKEN", "")
    monkeypatch.setenv("LEDGERFLOW_DEMO_ENABLED", "true")
    get_settings.cache_clear()
    try:
        with pytest.raises(ValueError, match="PROCESSOR_ADMIN_TOKEN"):
            get_settings("api")
    finally:
        get_settings.cache_clear()


def test_demo_run_reports_an_unreachable_api_as_json(tmp_path):
    (tmp_path / "willow-demo-credentials.json").write_text(
        json.dumps(
            {"users": {name: {"password": "x"} for name in ("willow-operator", "willow-reviewer")}}
        ),
        encoding="utf-8",
    )
    result = subprocess.run(
        [
            sys.executable,
            "-c",
            "from ledgerflow.cli.main import main; main()",
            *("demo", "run", "--scenario", "lost-response", "--json"),
        ],
        env={**os.environ, "LEDGERFLOW_SECRETS_DIR": str(tmp_path), "API_PORT": "9"},
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
    assert result.returncode == 1
    report = json.loads(result.stdout)
    assert report["ok"] is False and "does not answer" in report["error"]
