"""Shared Redis connection for the resilience primitives (architecture.md 4.6). Worker-owned.

One lazily created client per configured URL; `reset_clients()` lets tests pick up a new
`NEXUS_REDIS_URL` (session fixtures start a random-port container and clear the settings cache).
"""

from __future__ import annotations

from functools import lru_cache

import redis

from nexus_common.config import get_settings


@lru_cache(maxsize=8)
def _client(url: str) -> redis.Redis:
    # decode_responses=False: pybreaker's CircuitRedisStorage expects bytes from GET.
    return redis.Redis.from_url(url)


def redis_client() -> redis.Redis:
    """Redis client for the current `NEXUS_REDIS_URL` (connections are opened lazily)."""
    return _client(get_settings().redis_url)


def reset_clients() -> None:
    """Drop cached clients (used when the settings/URL change, e.g. between test sessions)."""
    _client.cache_clear()
