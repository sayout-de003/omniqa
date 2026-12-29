import ipaddress
import json
from functools import lru_cache
from typing import Literal

from pydantic import Field, SecretStr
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
    # Rotation: raise the version with the new key and move the old one here. See docs/runbooks/enterprise.md.
    master_key_version: int = Field(1, ge=1)
    master_keys_previous: SecretStr = SecretStr("")  # JSON: {"1": "old key"}
    customer_keys: str = "none"  # none | aws_kms: organisations may bring their own KMS key
    token_signing_key: SecretStr = SecretStr("")  # HS256 key of execution tokens
    cloud_worker_key: SecretStr = SecretStr("")  # shared by the cloud worker pool
    # JSON {"org_...": "worker key"}: that organisation's cloud jobs run only on workers with its own key.
    dedicated_worker_keys: SecretStr = SecretStr("")
    # Addresses of reverse proxies in front of the API, comma-separated CIDRs. Only they may name the real client.
    trusted_proxies: str = ""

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
    llm_vision: Literal["auto", "yes", "no"] = "auto"  # whether the models read pictures; auto = ask the provider

    github_app_id: str = ""
    github_app_slug: str = ""
    github_app_private_key: SecretStr = SecretStr("")
    github_webhook_secret: SecretStr = SecretStr("")
    github_api_url: str = "https://api.github.com"
    github_web_url: str = "https://github.com"
    # OAuth of the same GitHub App: proves that the person connecting an installation has access to it.
    github_client_id: str = ""
    github_client_secret: SecretStr = SecretStr("")
    # OAuth applications. A self-managed GitLab uses the client id and secret that the customer enters.
    gitlab_client_id: str = ""
    gitlab_client_secret: SecretStr = SecretStr("")
    bitbucket_client_id: str = ""
    bitbucket_client_secret: SecretStr = SecretStr("")

    smtp_url: SecretStr = SecretStr("")  # smtp://user:password@host:587 (STARTTLS) or smtps://...:465
    email_from: str = "OmniQA <no-reply@localhost>"
    session_hours: int = 24 * 14

    # A public site that nobody proved to own can only be looked at. Turn this off only where everyone who can sign in is
    # trusted to test nothing but their own sites.
    require_site_proof: bool = True

    otlp_endpoint: str = ""  # http://collector:4318. Empty = no tracing
    metrics_bind: str = ""  # address:port of the Prometheus endpoint. Empty = off. Must not be public

    payment_provider: str = "none"  # none | razorpay | stripe
    razorpay_key_id: str = ""
    razorpay_key_secret: SecretStr = SecretStr("")
    razorpay_webhook_secret: SecretStr = SecretStr("")
    stripe_secret_key: SecretStr = SecretStr("")
    stripe_webhook_secret: SecretStr = SecretStr("")

    def previous_keys(self) -> dict[int, str]:
        return {int(k): str(v) for k, v in json.loads(self.master_keys_previous.get_secret_value() or "{}").items()}

    def dedicated_workers(self) -> dict[str, str]:
        return json.loads(self.dedicated_worker_keys.get_secret_value() or "{}")

    def check(self) -> None:
        """Refuse to start with settings that would fail later, or fail open."""
        if self.master_key_version in self.previous_keys():
            raise RuntimeError("OMNIQA_MASTER_KEYS_PREVIOUS must not contain the current OMNIQA_MASTER_KEY_VERSION")
        needed = {"none": (), "razorpay": ("razorpay_key_id", "razorpay_key_secret", "razorpay_webhook_secret"),
                  "stripe": ("stripe_secret_key", "stripe_webhook_secret")}
        if self.payment_provider not in needed:
            raise RuntimeError("OMNIQA_PAYMENT_PROVIDER must be none, razorpay or stripe")
        for f in needed[self.payment_provider]:
            v = getattr(self, f)
            if not (v if isinstance(v, str) else v.get_secret_value()):
                raise RuntimeError(f"OMNIQA_{f.upper()} is needed for OMNIQA_PAYMENT_PROVIDER={self.payment_provider}")
        if self.customer_keys not in ("none", "aws_kms"):
            raise RuntimeError("OMNIQA_CUSTOMER_KEYS must be none or aws_kms")
        for part in filter(None, (x.strip() for x in self.trusted_proxies.split(","))):
            ipaddress.ip_network(part)
        keys = list(self.dedicated_workers().values())
        if any(len(k) < 32 for k in keys) or len({*keys, self.cloud_worker_key.get_secret_value()}) != len(keys) + 1:
            raise RuntimeError("OMNIQA_DEDICATED_WORKER_KEYS needs a different key of at least 32 characters for each")


@lru_cache
def get_settings() -> Settings:
    s = Settings()
    s.check()
    if s.env == "production":
        for f in ("master_key", "token_signing_key", "cloud_worker_key"):
            if len(getattr(s, f).get_secret_value()) < 32:
                raise RuntimeError(f"OMNIQA_{f.upper()} must be set to at least 32 characters")
    return s
