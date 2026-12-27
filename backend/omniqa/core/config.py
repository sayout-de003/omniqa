from functools import lru_cache

from pydantic import SecretStr
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_prefix="OMNIQA_", env_file=".env", extra="ignore")

    env: str = "dev"  # dev | test | production
    # Three roles: owner runs migrations, app is subject to RLS, system bypasses RLS (see core/tenancy.py).
    database_url_owner: str = ""
    database_url_app: str = ""
    database_url_system: str = ""
    redis_url: str = "redis://127.0.0.1:6390/0"
    temporal_address: str = "127.0.0.1:7233"
    temporal_namespace: str = "default"
    temporal_task_queue: str = "omniqa-control"

    public_url: str = "http://127.0.0.1:8400"  # API origin, also what workers call
    dashboard_url: str = "http://127.0.0.1:5273"

    master_key: SecretStr = SecretStr("")  # at least 32 characters; per-organisation keys derive from it
    token_signing_key: SecretStr = SecretStr("")  # HS256 key of execution tokens
    cloud_worker_key: SecretStr = SecretStr("")  # shared by the cloud worker pool

    storage_backend: str = "filesystem"  # filesystem | s3
    storage_path: str = ".dev/objects"
    s3_bucket: str = ""
    s3_endpoint: str | None = None

    # The LLM is optional: without a provider every pipeline stage uses its deterministic path.
    llm_provider: str = "none"  # none | anthropic | openai_compatible | ollama
    llm_api_key: SecretStr = SecretStr("")
    llm_base_url: str | None = None
    llm_model_reasoning: str = ""
    llm_model_small: str = ""

    github_app_id: str = ""
    github_app_slug: str = ""
    github_app_private_key: SecretStr = SecretStr("")
    github_webhook_secret: SecretStr = SecretStr("")
    github_api_url: str = "https://api.github.com"
    github_web_url: str = "https://github.com"
    # OAuth of the same GitHub App: proves that the person connecting an installation has access to it.
    github_client_id: str = ""
    github_client_secret: SecretStr = SecretStr("")

    smtp_url: SecretStr = SecretStr("")  # smtp://user:password@host:587 (STARTTLS) or smtps://...:465
    email_from: str = "OmniQA <no-reply@localhost>"
    otlp_endpoint: str = ""
    session_hours: int = 24 * 14


@lru_cache
def get_settings() -> Settings:
    s = Settings()
    if s.env == "production":
        for f in ("master_key", "token_signing_key", "cloud_worker_key"):
            if len(getattr(s, f).get_secret_value()) < 32:
                raise RuntimeError(f"OMNIQA_{f.upper()} must be set to at least 32 characters")
    return s
