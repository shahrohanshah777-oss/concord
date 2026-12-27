"""Configuration from environment variables, with .env as the local fallback."""

from datetime import time
from typing import Annotated

from pydantic import Field, SecretStr, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict
from sqlalchemy import URL

from concord.models import LlmProvider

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


class ChaosSettings(DatabaseSettings):
    """Where `concord chaos` reaches the simulators' fault switches and Toxiproxy."""

    crm_api_url: str
    crm_api_token: Secret
    lists_api_url: str
    toxiproxy_api_url: str = "http://toxiproxy:8474"
    ingress_url: str = "http://ingress:8000"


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

    # Whether the AI worker runs and reads listing copy after the guardrail's rules. Then a verdict
    # waits for it, and WordPress keeps showing the copy it last let through meanwhile.
    llm_enabled: bool = False


class AiSettings(DatabaseSettings):
    """The AI layer. Off unless switched on: the sync core never needs it."""

    llm_enabled: bool = False
    # Tried in this order. One that is down, out of budget or answers nonsense passes to the next.
    llm_providers: list[LlmProvider] = [LlmProvider.GROQ, LlmProvider.OLLAMA]

    groq_api_key: SecretStr | None = None
    groq_url: str = "https://api.groq.com/openai/v1"
    groq_model: str = "openai/gpt-oss-120b"
    groq_reasoning_effort: str | None = "low"  # reasoning tokens count against the budget
    # Below the free tier's limits. Its response headers for gpt-oss-120b gave them on 2026-12-22:
    # 100 requests a day and 8,000 tokens a minute.
    groq_tokens_per_minute: int = 8_000
    groq_daily_requests: int = 90
    groq_daily_tokens: int = 180_000

    ollama_url: str = "http://ollama:11434"
    ollama_model: str = "qwen2.5:3b"
    ollama_context_tokens: int = 8_192
    ollama_timeout_seconds: float = 300  # a small model on a laptop CPU

    # Larger documents are refused rather than sent; Groq's free tier allows 8,000 tokens a minute.
    llm_max_input_tokens: int = 6_000
    # Waiting longer than this for one provider isn't worth it while another could answer.
    llm_patience_seconds: float = 30

    embedding_model: str = "BAAI/bge-small-en-v1.5"
    embedding_cache_dir: str | None = None

    ops_runbook_path: str = "docs/runbook.md"  # relative to the working directory
    ops_max_steps: int = 3
    ops_token_budget: int = 40_000  # per question

    intake_watch_dir: str | None = None
    intake_poll_seconds: float = 2
    intake_lease_seconds: float = 900

    # The listing guardrail sits in the publish path: past this, the rules' verdict stands alone and
    # is marked unverified. evals/README.md says how it was measured.
    guardrail_timeout_seconds: float = 90
    guardrail_lease_seconds: float = 300
    # A check that fails this often for reasons other than an unavailable model is settled by the
    # rules alone, so that no copy waits forever.
    guardrail_max_attempts: int = 5

    retry_base_seconds: float = 1
    retry_longest_seconds: float = 300
    retry_max_attempts: int = 8

    @field_validator("groq_api_key", "intake_watch_dir", "embedding_cache_dir", mode="before")
    @classmethod
    def _empty_is_unset(cls, value: object) -> object:
        """`GROQ_API_KEY=` in .env means no key, not an empty one."""
        return None if value == "" else value
