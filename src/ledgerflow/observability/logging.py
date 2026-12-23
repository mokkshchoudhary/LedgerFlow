import json
import logging
import re
from contextvars import ContextVar, Token
from datetime import UTC, datetime

from opentelemetry import trace

SECRET_PATTERN = re.compile(
    r"(?i)\b(authorization|cookie|set-cookie|password|api[-_ ]?key)\b"
    r"(\s*[:=]\s*)(?:bearer\s+)?[^\r\n,;]+|\blfk_[A-Za-z0-9_-]+"
)
_correlation_id: ContextVar[str | None] = ContextVar("ledgerflow_correlation_id", default=None)
_settings_secrets: set[str] = set()


def redact(value: str) -> str:
    redacted = SECRET_PATTERN.sub("[REDACTED]", value)
    for secret in sorted(_settings_secrets, key=len, reverse=True):
        if secret:
            redacted = redacted.replace(secret, "[REDACTED]")
    return redacted


def register_settings_secrets(settings: object) -> None:
    """Register actual SecretStr values so logs redact configured local credentials."""
    for name in getattr(type(settings), "model_fields", {}):
        value = getattr(settings, name, None)
        get_secret = getattr(value, "get_secret_value", None)
        if callable(get_secret):
            secret = get_secret()
            if secret:
                _settings_secrets.add(secret)


def set_correlation_id(value: str) -> Token[str | None]:
    return _correlation_id.set(value)


def reset_correlation_id(token: Token[str | None]) -> None:
    _correlation_id.reset(token)


class JsonFormatter(logging.Formatter):
    def __init__(self, component: str = "ledgerflow") -> None:
        super().__init__()
        self.component = component

    def format(self, record: logging.LogRecord) -> str:
        data = {
            "timestamp": datetime.now(UTC).isoformat().replace("+00:00", "Z"),
            "level": record.levelname.lower(),
            "component": getattr(record, "component", self.component),
            "logger": record.name,
            "message": redact(record.getMessage()),
        }
        context = trace.get_current_span().get_span_context()
        trace_id = getattr(record, "trace_id", None)
        if trace_id is None and context.is_valid:
            trace_id = f"{context.trace_id:032x}"
        data["trace_id"] = trace_id
        correlation_id = getattr(record, "correlation_id", None) or _correlation_id.get()
        data["correlation_id"] = correlation_id
        if hasattr(record, "exception_type"):
            data["exception_type"] = record.exception_type
        return json.dumps(data, separators=(",", ":"))


def configure_logging(component: str) -> None:
    handler = logging.StreamHandler()
    handler.setFormatter(JsonFormatter(component))
    root = logging.getLogger()
    root.handlers.clear()
    root.addHandler(handler)
    root.setLevel(logging.INFO)
    for noisy in ("httpx", "pika"):  # One line per request or connection step is noise.
        logging.getLogger(noisy).setLevel(logging.WARNING)
