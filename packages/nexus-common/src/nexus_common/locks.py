"""Redis distributed locks. Worker-owned (task common-resilience)."""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager


@contextmanager
def redis_lock(name: str, ttl_s: int = 600, blocking: bool = False, extend: bool = True) -> Iterator[bool]:
    """Acquire SET NX PX lock `lock:<name>`; yields True if acquired (False when blocking=False and busy).
    When extend=True a background thread renews the TTL every ttl/3 seconds until exit. Releases only if owned."""
    raise NotImplementedError("task common-resilience")
    yield False  # pragma: no cover
