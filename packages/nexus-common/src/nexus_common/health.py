"""Standard readiness checks registered by every service app (review O4). Planner-owned."""

from __future__ import annotations

from collections.abc import Callable

from nexus_common.config import get_settings


def _db() -> bool:
    import psycopg

    url = get_settings().database_url.replace("postgresql+psycopg://", "postgresql://")
    with psycopg.connect(url, connect_timeout=2) as c:
        c.execute("SELECT 1")
    return True


def _redis() -> bool:
    import redis

    return bool(redis.Redis.from_url(get_settings().redis_url, socket_timeout=2).ping())


def _broker() -> bool:
    from kombu import Connection

    with Connection(get_settings().broker_url, connect_timeout=2) as c:
        c.ensure_connection(max_retries=1)
    return True


def standard_checks() -> dict[str, Callable[[], bool]]:
    return {"db": _db, "redis": _redis, "broker": _broker}
