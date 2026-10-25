"""Breakers, retry presets, rate limits (architecture.md 4.6). Worker-owned (task common-resilience)."""

from __future__ import annotations

from collections.abc import Callable
from typing import Any, TypeVar

import pybreaker

T = TypeVar("T")


def breaker(name: str) -> pybreaker.CircuitBreaker:
    """Return the process-wide breaker for `name` (must be in nexus_contracts.BREAKER_NAMES) with state shared
    via Redis (pybreaker.CircuitRedisStorage); updates nexus_breaker_state gauge on state change."""
    raise NotImplementedError("task common-resilience")


def retrying[T](fn: Callable[..., T]) -> Callable[..., T]:
    """Decorator: tenacity preset - retry TransientError up to 3 times, exponential backoff 1s..10s, reraise."""
    raise NotImplementedError("task common-resilience")


def rate_limit(key: str, rate_per_s: float, burst: int) -> bool:
    """Redis Lua token bucket. Returns True if a token was taken, False if limited. Never blocks."""
    raise NotImplementedError("task common-resilience")


def retry_after_s(key: str, rate_per_s: float, burst: int) -> int:
    """Seconds until the next token is available (for Retry-After)."""
    raise NotImplementedError("task common-resilience")


def call_with_breaker[T](name: str, fn: Callable[..., T], *args: Any, **kwargs: Any) -> T:
    """Run fn through breaker(name); CircuitBreakerError -> NexusError('UPSTREAM_UNAVAILABLE')."""
    raise NotImplementedError("task common-resilience")
