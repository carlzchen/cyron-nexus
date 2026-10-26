"""Exchange collectors (plan.md T09, plan-m2m4.md T36).

``sse``、``szse``、``bse``、``hkex`` are exposed through ``get_collector``; contracts/internal.yaml
supports all four exchanges, so every implemented adapter is enabled.
"""

from __future__ import annotations

import importlib
from typing import Any

from nexus_common.errors import NexusError

from .base import Collector, RemoteFile
from .bse import BseCollector
from .hkex import HkexCollector
from .sse import SseCollector
from .szse import SzseCollector

__all__ = [
    "BseCollector",
    "Collector",
    "HkexCollector",
    "RemoteFile",
    "SseCollector",
    "SzseCollector",
    "get_collector",
]

_KNOWN_EXCHANGES = frozenset({"sse", "szse", "bse", "hkex"})


def get_collector(exchange: str) -> Collector:
    """Collector for an exchange, loaded from ``adapters.<exchange>``.

    A module exposes its implementation as ``COLLECTOR``; the older sse/szse modules predate that
    constant and are still found by their ``<Exchange>Collector`` class name. An unknown exchange
    raises ``VALIDATION_ERROR``; an exchange without an adapter raises ``NOT_IMPLEMENTED``.
    """
    name = exchange.strip().lower()
    if name not in _KNOWN_EXCHANGES:
        raise NexusError("VALIDATION_ERROR", f"unknown exchange {exchange!r}")

    try:
        module = importlib.import_module(f"{__name__}.{name}")
    except ModuleNotFoundError as exc:
        if exc.name == f"{__name__}.{name}":
            raise NexusError("NOT_IMPLEMENTED", f"{name} collector is not implemented") from exc
        raise

    factory: Any = getattr(module, "COLLECTOR", None)
    if factory is None:
        # Backwards compatibility for sse/szse, which expose only the class itself.
        factory = getattr(module, f"{name.capitalize()}Collector", None)
    if factory is None:
        raise NexusError("NOT_IMPLEMENTED", f"{name} collector is not implemented")
    collector: Collector = factory()
    return collector
