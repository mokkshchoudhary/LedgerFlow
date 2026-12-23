"""Validated local runtime configuration."""

from functools import lru_cache

from pydantic import Field, SecretStr
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", env_file_encoding="utf-8", extra="ignore")

    db_host: str = "127.0.0.1"
    db_port: int = 5544
    ledgerflow_db_name: str = "ledgerflow"
    ledgerflow_db_owner_password: SecretStr | None = None
    ledgerflow_db_app_password: SecretStr | None = None
    postgres_password: SecretStr | None = None
    rabbitmq_host: str = "127.0.0.1"
    rabbitmq_port: int = 5673
    rabbitmq_vhost: str = "/"
    rabbitmq_queue_prefix: str = Field(default="", max_length=40, pattern=r"^[A-Za-z0-9_.-]*$")
    rabbitmq_password: SecretStr | None = None
    processor_db_name: str = "processor"
    processor_db_owner_password: SecretStr | None = None
    processor_db_app_password: SecretStr | None = None
    processor_api_token: SecretStr | None = None
    processor_admin_token: SecretStr | None = None
    callback_signing_secret: SecretStr | None = None
    processor_admin_enabled: bool = False
    # The admin token is only required by the API process when the demo control plane is enabled.
    ledgerflow_demo_enabled: bool = False
    processor_base_url: str = "http://127.0.0.1:8101"
    ledgerflow_callback_url: str = "http://127.0.0.1:8100/internal/processor/callbacks"
    ledgerflow_allowed_origins: str = "http://127.0.0.1:3100,http://localhost:3100"
    ledgerflow_trusted_proxy: str = ""
    ledgerflow_secrets_dir: str = "secrets"
    api_host: str = "127.0.0.1"
    api_port: int = 8100
    database_pool_size: int = Field(default=20, ge=1, le=100)
    database_pool_overflow: int = Field(default=10, ge=0, le=100)
    database_lock_timeout_ms: int = Field(default=10_000, ge=100, le=60_000)
    sync_threadpool_tokens: int = Field(default=40, ge=10, le=200)
    event_stream_capacity: int = Field(default=50, ge=1, le=500)
    event_stream_max_seconds: int = Field(default=600, ge=30, le=3600)
    event_stream_heartbeat_seconds: int = Field(default=15, ge=2, le=60)

    def database_url(self, role: str, database: str | None = None) -> str:
        if role not in {"owner", "app"}:
            raise ValueError("Unknown database role")
        secret = getattr(self, f"ledgerflow_db_{role}_password")
        if secret is None or not secret.get_secret_value():
            raise ValueError(f"Missing required setting: LEDGERFLOW_DB_{role.upper()}_PASSWORD")
        password = secret.get_secret_value()
        db = database or self.ledgerflow_db_name
        from urllib.parse import quote_plus

        return (
            f"postgresql+psycopg://ledgerflow_{role}:{quote_plus(password)}@"
            f"{self.db_host}:{self.db_port}/{db}"
        )

    def secret(self, name: str) -> str:
        value = getattr(self, name, None)
        if value is None or not value.get_secret_value():
            raise ValueError(f"Missing required setting: {name.upper()}")
        return value.get_secret_value()


@lru_cache
def get_settings(component: str = "api") -> Settings:
    try:
        settings = Settings()
        required = {
            "migrate": ("ledgerflow_db_owner_password",),
            "api": (
                "ledgerflow_db_app_password",
                "rabbitmq_password",
                "callback_signing_secret",
            ),
            "relay": ("ledgerflow_db_app_password", "rabbitmq_password"),
            "worker": (
                "ledgerflow_db_app_password",
                "rabbitmq_password",
                "processor_api_token",
            ),
            "scheduler": (
                "ledgerflow_db_app_password",
                "rabbitmq_password",
                "processor_api_token",
            ),
            "bootstrap": ("ledgerflow_db_app_password",),
        }.get(component, ())
        for name in required:
            value = getattr(settings, name)
            if value is None or not value.get_secret_value():
                env_name = name.upper()
                raise ValueError(f"Missing required setting: {env_name}")
        if (
            component == "api"
            and settings.ledgerflow_demo_enabled
            and (
                settings.processor_admin_token is None
                or not settings.processor_admin_token.get_secret_value()
            )
        ):
            raise ValueError("Missing required setting: PROCESSOR_ADMIN_TOKEN")
        if component != "api" or not settings.ledgerflow_demo_enabled:
            settings.processor_admin_token = None
        return settings
    except Exception as exc:
        message = str(exc)
        names = (
            "POSTGRES_PASSWORD",
            "LEDGERFLOW_DB_OWNER_PASSWORD",
            "LEDGERFLOW_DB_APP_PASSWORD",
            "RABBITMQ_PASSWORD",
            "PROCESSOR_DB_OWNER_PASSWORD",
            "PROCESSOR_DB_APP_PASSWORD",
            "PROCESSOR_API_TOKEN",
            "PROCESSOR_ADMIN_TOKEN",
            "CALLBACK_SIGNING_SECRET",
        )
        missing = [name for name in names if name.lower() in message.lower()]
        if missing:
            raise ValueError(f"Missing required setting: {missing[0]}") from None
        raise
