import platform
from importlib.metadata import PackageNotFoundError, version
from pathlib import Path

from omniqa_contracts.enums import Operation
from pydantic import SecretStr
from pydantic_settings import BaseSettings, SettingsConfigDict

try:
    VERSION = version("omniqa")
except PackageNotFoundError:
    VERSION = "0.0.0"

CLOUD_OPERATIONS = [
    Operation.BROWSER_DISCOVER, Operation.BROWSER_EXECUTE_SCENARIO, Operation.BROWSER_AUDIT,
    Operation.API_EXECUTE_SCENARIO, Operation.CONNECTION_CHECK, Operation.LOGIC_STATEFUL,
]


class WorkerConfig(BaseSettings):
    """Environment variables OMNIQA_WORKER_*. A local agent fills this from CLI options instead."""

    model_config = SettingsConfigDict(env_prefix="OMNIQA_WORKER_", extra="ignore")

    api_url: str = "http://127.0.0.1:8400"
    token: SecretStr = SecretStr("")
    name: str = platform.node() or "worker"
    operations: list[Operation] = CLOUD_OPERATIONS
    local_paths: list[Path] = []
    poll_seconds: float = 2.0
    shutdown_grace_seconds: float = 60
    browser: str = "chromium"  # chromium | firefox | webkit
    # Chromium's own sandbox needs user namespaces. Turn it off only inside an isolated container.
    chromium_sandbox: bool = True
    # Touched while the worker is alive, for container health checks. An unreachable API does not make a worker unhealthy.
    health_file: Path | None = None
    otlp_endpoint: str = ""  # http://collector:4318. Empty = no tracing

    def alive(self) -> None:
        if self.health_file:
            self.health_file.touch()
