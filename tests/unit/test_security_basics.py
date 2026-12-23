from ledgerflow.config import get_settings
from ledgerflow.observability.logging import redact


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
