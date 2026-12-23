"""Environment configuration for the isolated processor simulator."""

from functools import lru_cache
from urllib.parse import quote_plus

from pydantic import Field, SecretStr
from pydantic_settings import BaseSettings, SettingsConfigDict


class DatabaseSettings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", extra="ignore")

    db_host: str = "127.0.0.1"
    db_port: int = 5544
    processor_db_name: str = "processor"

    def _url(self, role: str, password: SecretStr) -> str:
        return (
            f"postgresql+psycopg://processor_{role}:{quote_plus(password.get_secret_value())}"
            f"@{self.db_host}:{self.db_port}/{self.processor_db_name}"
        )


class MigrationSettings(DatabaseSettings):
    """Migrations get the owner password and nothing else."""

    processor_db_owner_password: SecretStr = Field(min_length=1)

    def database_url(self) -> str:
        return self._url("owner", self.processor_db_owner_password)


class Settings(DatabaseSettings):
    """The running simulator never sees the owner password. An empty secret is a startup error."""

    processor_db_app_password: SecretStr = Field(min_length=1)
    processor_api_token: SecretStr = Field(min_length=1)
    processor_admin_token: SecretStr = Field(min_length=1)
    processor_admin_enabled: bool = False
    callback_signing_secret: SecretStr = Field(min_length=1)
    ledgerflow_callback_url: str = "http://127.0.0.1:8100/internal/processor/callbacks"
    processor_host: str = "127.0.0.1"
    processor_port: int = 8101
    callback_poll_seconds: float = Field(default=0.5, gt=0)
    callback_connect_timeout: float = Field(default=2.0, gt=0)
    callback_read_timeout: float = Field(default=5.0, gt=0)

    def database_url(self) -> str:
        return self._url("app", self.processor_db_app_password)


@lru_cache
def get_settings() -> Settings:
    return Settings()  # type: ignore[call-arg]
