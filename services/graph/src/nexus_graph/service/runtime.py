"""Circuit-breaker routing shared by every graph read/write path."""

from __future__ import annotations

from collections.abc import Callable

import pybreaker
from loguru import logger

from nexus_common import degrade
from nexus_common.errors import NexusError
from nexus_common.resilience import breaker


class _Fallback:
    pass


FALLBACK = _Fallback()


def _breaker_for_neo4j() -> pybreaker.CircuitBreaker:
    return breaker("neo4j")


def call_neo4j[T](fn: Callable[[], T]) -> T | _Fallback:
    """Run `fn` through the shared `neo4j` breaker.

    * breaker open -> FALLBACK + degrade L3
    * Neo4j errors -> FALLBACK + degrade L3
    * business errors (NexusError) are re-raised unchanged
    """
    try:
        circuit = _breaker_for_neo4j()
    except pybreaker.CircuitBreakerError:
        degrade.note(3, "neo4j circuit open")
        return FALLBACK
    except Exception as exc:  # Redis unavailable: still try Neo4j directly.
        logger.warning(
            "graph: cannot load neo4j breaker ({err}); calling Neo4j directly",
            err=type(exc).__name__,
        )
        circuit = None

    try:
        if circuit is None:
            return fn()
        return circuit.call(fn)
    except pybreaker.CircuitBreakerError:
        degrade.note(3, "neo4j circuit open")
        return FALLBACK
    except NexusError:
        raise
    except Exception as exc:
        logger.warning("graph: neo4j call failed ({err}); using PG snapshot", err=type(exc).__name__)
        degrade.note(3, f"neo4j failure: {type(exc).__name__}")
        return FALLBACK
