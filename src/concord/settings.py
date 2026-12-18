"""Configuration from environment variables, with .env as the local fallback."""

from datetime import time
from typing import Annotated

from pydantic import Field, SecretStr
from pydantic_settings import BaseSettings, SettingsConfigDict
from sqlalchemy import URL

# Long enough to refuse an empty value or a forgotten placeholder, which anyone could sign with.
Secret = Annotated[SecretStr, Field(min_length=16)]


class DatabaseSettings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", extra="ignore")

    postgres_host: str = "127.0.0.1"
    postgres_port: int = 5432
    postgres_db: str
    postgres_user: str
    postgres_password: SecretStr

    @property
    def database_url(self) -> URL:
        return URL.create(
            "postgresql+psycopg",
            username=self.postgres_user,
            password=self.postgres_password.get_secret_value(),
            host=self.postgres_host,
            port=self.postgres_port,
            database=self.postgres_db,
        )


class IngressSettings(DatabaseSettings):
    crm_webhook_secret: Secret
    # The address the CRM calls, exactly as configured there, because it is part of the signature.
    crm_webhook_url: str
    lists_client_state: Secret
    wordpress_shared_secret: Secret

    # Graph counts a delivery as failed after 3 seconds, so give up on the database before that.
    store_timeout_seconds: float = 2.5


class WorkerSettings(DatabaseSettings):
    crm_api_url: str
    crm_api_token: Secret
    lists_api_url: str
    lists_api_token: Secret
    lists_resource: str  # sites/{site-id}/lists/{list-id}
    # Where Graph sends its notifications, as it can reach us.
    lists_webhook_url: str
    lists_client_state: Secret
    wordpress_api_url: str
    wordpress_shared_secret: Secret

    reconcile_at: time = time(3)  # UTC, every day

    metrics_port: int = 9000

    job_workers: int = 4
    write_workers: int = 4
    # How long a worker may hold a job or write before others assume that it died.
    lease_seconds: float = 60
    poll_seconds: float = 0.25
    # How long to let work finish after SIGTERM. Keep it below the container's stop grace period.
    shutdown_seconds: float = 20

    retry_base_seconds: float = 1
    retry_longest_seconds: float = 300
    retry_max_attempts: int = 8
