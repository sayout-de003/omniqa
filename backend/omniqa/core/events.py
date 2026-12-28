"""Live progress. execution_events is the durable record; Redis only wakes SSE listeners."""

import json
import time
from functools import lru_cache

import redis
import redis.asyncio
import structlog
from redis.backoff import NoBackoff
from redis.retry import Retry

from .config import get_settings

log = structlog.get_logger()
# Nothing here is worth waiting for: a request must not hang because Redis does not answer.
LIMITS = {"socket_connect_timeout": 1, "socket_timeout": 2}
PUBLISH_PAUSE = 10  # seconds without attempts after one failed
_quiet_until = 0.0


@lru_cache
def redis_client() -> redis.Redis:
    return redis.Redis.from_url(get_settings().redis_url, decode_responses=True, retry=Retry(NoBackoff(), 0), **LIMITS)


def listener() -> redis.asyncio.Redis:
    """One client per live stream. The caller closes it."""
    return redis.asyncio.Redis.from_url(get_settings().redis_url, **LIMITS)


def run_channel(org_id: str, run_id: str) -> str:
    return f"org:{org_id}:run:{run_id}"


def publish(org_id: str, run_id: str, payload: dict) -> None:
    """Call after commit. Losing a wake-up is harmless: SSE also polls."""
    global _quiet_until
    if time.monotonic() < _quiet_until:
        return
    try:
        redis_client().publish(run_channel(org_id, run_id), json.dumps(payload, default=str))
    except redis.RedisError as e:
        _quiet_until = time.monotonic() + PUBLISH_PAUSE
        log.warning("event_publish_failed", error=str(e))
