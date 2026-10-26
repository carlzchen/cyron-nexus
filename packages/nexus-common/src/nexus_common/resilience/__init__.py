"""Breakers, retry presets, rate limits (architecture.md 4.6). Worker-owned (task common-resilience)."""

from __future__ import annotations

import math
import threading
import time
from collections.abc import Callable
from typing import Any

import pybreaker
import redis
from loguru import logger
from tenacity import retry, retry_if_exception_type, stop_after_attempt, wait_exponential

from nexus_common.config import get_settings
from nexus_common.errors import NexusError, TransientError
from nexus_common.observability.metrics import BREAKER_STATE
from nexus_common.resilience._redis import redis_client
from nexus_contracts import BREAKER_NAMES

BREAKER_KEY_PREFIX = "breaker:"
RATE_LIMIT_KEY_PREFIX = "rl:"

#: Up to 3 attempts in total (2 retries), exponential backoff 1s..10s.
RETRY_MAX_ATTEMPTS = 3
#: Module level so tests can swap in `tenacity.wait_none()` before building a decorated function.
RETRY_WAIT = wait_exponential(multiplier=1, min=1, max=10)

_STATE_CODES = {pybreaker.STATE_CLOSED: 0, pybreaker.STATE_HALF_OPEN: 1, pybreaker.STATE_OPEN: 2}

_breakers: dict[str, pybreaker.CircuitBreaker] = {}
_breakers_lock = threading.Lock()


def _state_code(state: str) -> int:
    return _STATE_CODES.get(state, 0)


class _BreakerStateGauge(pybreaker.CircuitBreakerListener):
    """Keep `nexus_breaker_state` in sync with every state change of the breaker."""

    def state_change(
        self,
        cb: pybreaker.CircuitBreaker,
        old_state: pybreaker.CircuitBreakerState | None,
        new_state: pybreaker.CircuitBreakerState,
    ) -> None:
        BREAKER_STATE.labels(name=cb.name or "").set(_state_code(new_state.name))


def breaker(name: str) -> pybreaker.CircuitBreaker:
    """Return the process-wide breaker for `name` (must be in nexus_contracts.BREAKER_NAMES) with state shared
    via Redis (pybreaker.CircuitRedisStorage); updates nexus_breaker_state gauge on state change."""
    if name not in BREAKER_NAMES:
        raise ValueError(f"unknown breaker name: {name!r}; expected one of {BREAKER_NAMES}")
    with _breakers_lock:
        existing = _breakers.get(name)
        if existing is not None:
            return existing
        settings = get_settings()
        storage: pybreaker.CircuitBreakerStorage
        try:
            storage = pybreaker.CircuitRedisStorage(
                state=pybreaker.STATE_CLOSED,
                redis_object=redis_client(),
                namespace=f"{BREAKER_KEY_PREFIX}{name}",
            )
        except redis.RedisError as exc:
            # Redis down must not take the upstream down with it: keep a per-process breaker instead.
            logger.warning(
                "breaker {}: redis unavailable ({}), using in-process state", name, type(exc).__name__
            )
            storage = pybreaker.CircuitMemoryStorage(pybreaker.STATE_CLOSED)
        cb = pybreaker.CircuitBreaker(
            fail_max=settings.breaker_fail_max,
            reset_timeout=settings.breaker_reset_timeout_s,
            # Business errors (NexusError) are not upstream failures; only transient ones may trip it.
            exclude=[NexusError],
            state_storage=storage,
            name=name,
            listeners=[_BreakerStateGauge()],
        )
        # The storage may already be open (another process tripped it); mirror that into the gauge.
        BREAKER_STATE.labels(name=name).set(_state_code(cb.current_state))
        _breakers[name] = cb
        return cb


def reset_breakers() -> None:
    """Forget the cached breaker objects; new ones are built from the current settings/Redis state."""
    with _breakers_lock:
        _breakers.clear()


def retrying[T](fn: Callable[..., T]) -> Callable[..., T]:
    """Decorator: tenacity preset - retry TransientError up to 3 times, exponential backoff 1s..10s, reraise."""
    decorated = retry(
        retry=retry_if_exception_type(TransientError),
        stop=stop_after_attempt(RETRY_MAX_ATTEMPTS),
        wait=RETRY_WAIT,
        reraise=True,
    )(fn)
    return decorated


# Token bucket, refilled lazily on every access. State lives in a small hash so the bucket
# survives worker restarts:  tokens = min(burst, tokens + elapsed * rate).
# KEYS[1] = rl:<key>; ARGV = rate_per_s, burst, now (float seconds), ttl_ms.
_BUCKET_LUA = """
local key = KEYS[1]
local rate = tonumber(ARGV[1])
local burst = tonumber(ARGV[2])
local now = tonumber(ARGV[3])
local ttl_ms = tonumber(ARGV[4])

local tokens = tonumber(redis.call('HGET', key, 'tokens'))
local last = tonumber(redis.call('HGET', key, 'ts'))
if tokens == nil or last == nil then
  tokens = burst
  last = now
end
local elapsed = now - last
if elapsed > 0 then
  tokens = math.min(burst, tokens + elapsed * rate)
end

local allowed = 0
if tokens >= 1 then
  tokens = tokens - 1
  allowed = 1
end
redis.call('HSET', key, 'tokens', tokens, 'ts', now)
redis.call('PEXPIRE', key, ttl_ms)
return allowed
"""

# Same refill arithmetic, but only reports the wait (ms) until a token is available.
_RETRY_AFTER_LUA = """
local key = KEYS[1]
local rate = tonumber(ARGV[1])
local burst = tonumber(ARGV[2])
local now = tonumber(ARGV[3])
local ttl_ms = tonumber(ARGV[4])

local tokens = tonumber(redis.call('HGET', key, 'tokens'))
local last = tonumber(redis.call('HGET', key, 'ts'))
if tokens == nil or last == nil then
  return 0
end
local elapsed = now - last
if elapsed > 0 then
  tokens = math.min(burst, tokens + elapsed * rate)
  redis.call('HSET', key, 'tokens', tokens, 'ts', now)
  redis.call('PEXPIRE', key, ttl_ms)
end
if tokens >= 1 then
  return 0
end
return math.ceil((1 - tokens) / rate * 1000)
"""


def _check_bucket_args(rate_per_s: float, burst: int) -> None:
    if rate_per_s <= 0:
        raise ValueError(f"rate_per_s must be > 0, got {rate_per_s!r}")
    if burst < 1:
        raise ValueError(f"burst must be >= 1, got {burst!r}")


def _bucket_ttl_ms(rate_per_s: float, burst: int) -> int:
    # Keep an idle bucket around long enough to refill completely; never less than 1s.
    return max(1000, math.ceil(burst / rate_per_s * 2000))


def rate_limit(key: str, rate_per_s: float, burst: int) -> bool:
    """Redis Lua token bucket. Returns True if a token was taken, False if limited. Never blocks."""
    _check_bucket_args(rate_per_s, burst)
    script = redis_client().register_script(_BUCKET_LUA)
    allowed = script(
        keys=[f"{RATE_LIMIT_KEY_PREFIX}{key}"],
        args=[rate_per_s, burst, time.time(), _bucket_ttl_ms(rate_per_s, burst)],
    )
    return bool(allowed)


def retry_after_s(key: str, rate_per_s: float, burst: int) -> int:
    """Seconds until the next token is available (for Retry-After)."""
    _check_bucket_args(rate_per_s, burst)
    script = redis_client().register_script(_RETRY_AFTER_LUA)
    wait_ms = int(
        script(
            keys=[f"{RATE_LIMIT_KEY_PREFIX}{key}"],
            args=[rate_per_s, burst, time.time(), _bucket_ttl_ms(rate_per_s, burst)],
        )
    )
    if wait_ms <= 0:
        return 0
    return max(1, math.ceil(wait_ms / 1000))


def call_with_breaker[T](name: str, fn: Callable[..., T], *args: Any, **kwargs: Any) -> T:
    """Run fn through breaker(name); CircuitBreakerError -> NexusError('UPSTREAM_UNAVAILABLE')."""
    try:
        return breaker(name).call(fn, *args, **kwargs)
    except pybreaker.CircuitBreakerError as exc:
        raise NexusError("UPSTREAM_UNAVAILABLE", f"circuit '{name}' is open") from exc
