"""Live progress. execution_events is the durable record; Redis only wakes SSE listeners."""

import json
from functools import lru_cache

import redis
import structlog

from .config import get_settings

log = structlog.get_logger()


@lru_cache
def redis_client() -> redis.Redis:
    return redis.Redis.from_url(get_settings().redis_url, decode_responses=True)


def run_channel(org_id: str, run_id: str) -> str:
    return f"org:{org_id}:run:{run_id}"


def publish(org_id: str, run_id: str, payload: dict) -> None:
    """Call after commit. Losing a wake-up is harmless: SSE also polls."""
    try:
        redis_client().publish(run_channel(org_id, run_id), json.dumps(payload, default=str))
    except redis.RedisError as e:
        log.warning("event_publish_failed", error=str(e))
