"""Exchange collectors (plan.md T09). M1 only implements sse and szse."""

from __future__ import annotations

from nexus_common.errors import NexusError

from .base import Collector, RemoteFile
from .sse import SseCollector
from .szse import SzseCollector

__all__ = ["Collector", "RemoteFile", "SseCollector", "SzseCollector", "get_collector"]

_NOT_IMPLEMENTED_IN_M1 = frozenset({"bse", "hkex"})


def get_collector(exchange: str) -> Collector:
    """Collector for an exchange. bse/hkex are M2/M3 work and raise NOT_IMPLEMENTED."""
    name = exchange.strip().lower()
    if name == "sse":
        return SseCollector()
    if name == "szse":
        return SzseCollector()
    if name in _NOT_IMPLEMENTED_IN_M1:
        raise NexusError("NOT_IMPLEMENTED", f"{name} collector is not implemented in M1")
    raise NexusError("VALIDATION_ERROR", f"unknown exchange {exchange!r}")
