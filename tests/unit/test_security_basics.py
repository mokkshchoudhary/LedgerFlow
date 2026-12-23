import argparse

from sqlalchemy import select

from ledgerflow.cli import main as cli
from ledgerflow.config import get_settings
from ledgerflow.observability.logging import redact
from ledgerflow.persistence.models import ApiKey


def test_bootstrap_prints_raw_key_once_and_stores_only_digest(db, monkeypatch, capsys):
    settings = db["settings"].model_copy(update={"ledgerflow_db_name": db["database"]})
    monkeypatch.setattr(cli, "get_settings", lambda process=None: settings)
    args = argparse.Namespace(org="Bootstrap Org", merchant="Bootstrap Shop", json=True)
    assert cli._bootstrap(args) == 0
    output = capsys.readouterr().out
    import json

    result = json.loads(output)
    raw = result["api_key"]
    assert output.count(raw) == 1
    assert raw.startswith("lfk_")
    with db["factory"]() as session:
        key = session.scalar(select(ApiKey).where(ApiKey.id == result.get("key_id", "")))
        assert key is None
        digest_rows = session.scalars(
            select(ApiKey).where(
                ApiKey.key_digest == __import__("hashlib").sha256(raw.encode()).digest()
            )
        ).all()
        assert len(digest_rows) == 1
        assert raw.encode() not in digest_rows[0].key_digest


def test_missing_secret_error_names_variable_without_value(monkeypatch):
    import ledgerflow.config as config

    class FailingSettings:
        def __init__(self):
            raise ValueError("LEDGERFLOW_DB_APP_PASSWORD=do-not-print")

    monkeypatch.setattr(config, "Settings", FailingSettings)
    config.get_settings.cache_clear()
    try:
        try:
            get_settings()
        except ValueError as exc:
            assert str(exc) == "Missing required setting: LEDGERFLOW_DB_APP_PASSWORD"
            assert "do-not-print" not in str(exc)
        else:
            raise AssertionError("expected missing-secret error")
    finally:
        config.get_settings.cache_clear()


def test_log_redaction_removes_bearer_and_key_material():
    text = "Authorization: Bearer lfk_super-secret api_key=lfk_other-secret"
    redacted = redact(text)
    assert "super-secret" not in redacted
    assert "other-secret" not in redacted
