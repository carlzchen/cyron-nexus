"""Redis distributed locks. Worker-owned (task common-resilience)."""

from __future__ import annotations

import threading
import time
import uuid
from collections.abc import Iterator
from contextlib import contextmanager

import redis
from loguru import logger

from nexus_common.resilience._redis import redis_client

LOCK_KEY_PREFIX = "lock:"
#: Blocking acquisitions poll with this interval.
BLOCKING_POLL_S = 0.05

_RELEASE_LUA = """
if redis.call('get', KEYS[1]) == ARGV[1] then
  return redis.call('del', KEYS[1])
end
return 0
"""

_RENEW_LUA = """
if redis.call('get', KEYS[1]) == ARGV[1] then
  return redis.call('pexpire', KEYS[1], ARGV[2])
end
return 0
"""


def _try_acquire(client: redis.Redis, key: str, token: str, ttl_ms: int) -> bool:
    return bool(client.set(key, token, nx=True, px=ttl_ms))


def _renew_loop(
    client: redis.Redis, key: str, token: str, ttl_ms: int, stop: threading.Event, interval_s: float
) -> None:
    script = client.register_script(_RENEW_LUA)
    while not stop.wait(interval_s):
        try:
            renewed = script(keys=[key], args=[token, ttl_ms])
        except redis.RedisError:
            logger.warning("lock renew failed for {key} (redis error); will retry", key=key)
            continue
        if not renewed:
            # The lock moved on (expired or taken over): stop renewing, never touch foreign locks.
            logger.warning("lock {key} is no longer owned; stopping renewal", key=key)
            return


@contextmanager
def redis_lock(name: str, ttl_s: int = 600, blocking: bool = False, extend: bool = True) -> Iterator[bool]:
    """Acquire SET NX PX lock `lock:<name>`; yields True if acquired (False when blocking=False and busy).
    When extend=True a background thread renews the TTL every ttl/3 seconds until exit. Releases only if owned."""
    client = redis_client()
    key = f"{LOCK_KEY_PREFIX}{name}"
    token = uuid.uuid4().hex
    ttl_ms = max(1, int(ttl_s * 1000))

    if not _try_acquire(client, key, token, ttl_ms):
        if not blocking:
            yield False
            return
        while not _try_acquire(client, key, token, ttl_ms):
            time.sleep(BLOCKING_POLL_S)

    stop = threading.Event()
    renewer: threading.Thread | None = None
    if extend:
        # Renew at ttl/3 so a slow renewal still beats the expiry; floor keeps tiny TTLs sane.
        interval_s = max(0.05, ttl_ms / 3000)
        renewer = threading.Thread(
            target=_renew_loop,
            args=(client, key, token, ttl_ms, stop, interval_s),
            name=f"nexus-lock-renew:{name}",
            daemon=True,
        )
        renewer.start()
    try:
        yield True
    finally:
        stop.set()
        if renewer is not None:
            renewer.join(timeout=2.0)
        try:
            client.register_script(_RELEASE_LUA)(keys=[key], args=[token])
        except redis.RedisError:
            # The TTL will reclaim the lock; never mask the body's exception with a release failure.
            logger.warning("lock release failed for {key} (redis error); relying on TTL", key=key)
