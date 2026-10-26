"""Application-level fault injection (task T58; docker-level drills live in ``scripts/chaos/``).

``fault_injections`` is the single source of truth: a row whose ``active_until`` is in the past is ignored
immediately, no cleanup job is needed. This module is the application-side switch that T92's chaos drills
reuse (they stop containers/slow networks; this module simulates the same failures *inside* the process):

* ``off``          -> ``TransientError`` immediately (the caller's retry/fallback path runs)
* ``timeout``      -> ``InjectedTimeout`` (a ``TransientError`` subclass), as if the read timed out
* ``error``        -> ``NexusError('INTERNAL_ERROR', status=500)``
* ``circuit_open`` -> ``NexusError('UPSTREAM_UNAVAILABLE', status=502)``, as if the breaker were open
* ``slow``         -> sleep ``params.slow_ms`` (default 1000 ms) and continue

Usage from a provider/adapter, right before the network call::

    from scripts.fault_injection import assert_component

    assert_component("deepseek")
    response = http.post(...)

CLI::

    uv run python scripts/fault_injection.py --component deepseek --mode off --duration 60
    uv run python scripts/fault_injection.py --list

The lookup is cached for ``CACHE_TTL_S`` seconds so a hot provider does not hit Postgres on every request;
the cache is keyed by component + org, and ``reset_cache()`` exists for tests and the CLI.
"""

from __future__ import annotations

import argparse
import time
import uuid
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any, Protocol

from loguru import logger
from sqlalchemy import or_, select

from nexus_common.context import actor_var, org_id_var
from nexus_common.errors import NexusError, TransientError

#: Components allowed by the ``fault_injections_component_check`` constraint.
FAULT_COMPONENTS: tuple[str, ...] = (
    "deepseek",
    "vllm",
    "neo4j",
    "model_server",
    "mineru",
    "qcc_mcp",
    "akshare",
    "gleif",
    "sse",
    "szse",
    "bse",
    "hkex",
)

#: Modes allowed by the ``fault_injections_mode_check`` constraint.
FAULT_MODES: tuple[str, ...] = ("off", "timeout", "error", "circuit_open", "slow")

#: Spec 17.3 degradation implied by an injected component failure.
INJECTION_DEGRADE_LEVEL: dict[str, int] = {
    "model_server": 1,
    "mineru": 1,
    "qcc_mcp": 2,
    "deepseek": 3,
    "vllm": 3,
    "neo4j": 3,
}

#: Modes that make the component unusable (``slow`` still answers, just late).
UNAVAILABLE_MODES = frozenset({"off", "timeout", "error", "circuit_open"})

DEFAULT_SLOW_MS = 1000
DEFAULT_ERROR_STATUS = 500
CACHE_TTL_S = 1.0


class InjectedTimeout(TransientError):
    """Forced timeout: retryable, exactly like a real ``httpx.TimeoutException``."""


@dataclass(frozen=True)
class Injection:
    """One active fault-injection row."""

    component: str
    mode: str
    active_until: datetime
    params: dict[str, Any] = field(default_factory=dict)
    org_id: uuid.UUID | None = None
    id: uuid.UUID | None = None

    @property
    def slow_ms(self) -> int:
        try:
            return max(0, int(self.params.get("slow_ms", DEFAULT_SLOW_MS)))
        except (TypeError, ValueError):
            return DEFAULT_SLOW_MS

    @property
    def status_code(self) -> int:
        try:
            return int(self.params.get("status_code", DEFAULT_ERROR_STATUS))
        except (TypeError, ValueError):
            return DEFAULT_ERROR_STATUS


class InjectionStore(Protocol):
    """Read/write access to ``fault_injections`` (the DB store is the production implementation)."""

    def active(self, component: str, org_id: uuid.UUID | None, now: datetime) -> Injection | None: ...

    def create(
        self,
        component: str,
        mode: str,
        params: dict[str, Any],
        active_until: datetime,
        org_id: uuid.UUID | None,
        actor: str,
    ) -> Injection: ...


class DbInjectionStore:
    """Postgres-backed store using the shared ``session_scope`` (RLS aware: org + platform rows)."""

    def active(self, component: str, org_id: uuid.UUID | None, now: datetime) -> Injection | None:
        from nexus_common.db import session_scope
        from nexus_common.models import FaultInjection

        with session_scope(org_id) as session:
            stmt = select(FaultInjection).where(
                FaultInjection.component == component,
                FaultInjection.is_deleted == 0,
                FaultInjection.active_until > now,
            )
            if org_id is None:
                stmt = stmt.where(FaultInjection.org_id.is_(None))
            else:
                stmt = stmt.where(or_(FaultInjection.org_id.is_(None), FaultInjection.org_id == org_id))
            row = session.execute(
                stmt.order_by(FaultInjection.created_at.desc()).limit(1)
            ).scalar_one_or_none()
            if row is None:
                return None
            return Injection(
                component=row.component,
                mode=row.mode,
                active_until=row.active_until,
                params=dict(row.params or {}),
                org_id=row.org_id,
                id=row.id,
            )

    def create(
        self,
        component: str,
        mode: str,
        params: dict[str, Any],
        active_until: datetime,
        org_id: uuid.UUID | None,
        actor: str,
    ) -> Injection:
        from nexus_common.db import session_scope
        from nexus_common.models import FaultInjection

        with session_scope(org_id) as session:
            row = FaultInjection(
                component=component,
                mode=mode,
                params=params,
                active_until=active_until,
                created_by=actor,
                updated_by=actor,
                org_id=org_id,
            )
            session.add(row)
            session.flush()
            session.refresh(row)
            return Injection(
                component=row.component,
                mode=row.mode,
                active_until=row.active_until,
                params=dict(row.params or {}),
                org_id=row.org_id,
                id=row.id,
            )


class MemoryInjectionStore:
    """In-process store for unit tests (never exported to services)."""

    def __init__(self) -> None:
        self.rows: list[Injection] = []

    def create(
        self,
        component: str,
        mode: str,
        params: dict[str, Any],
        active_until: datetime,
        org_id: uuid.UUID | None,
        actor: str,
    ) -> Injection:
        injection = Injection(
            component=component,
            mode=mode,
            active_until=active_until,
            params=dict(params),
            org_id=org_id,
            id=uuid.uuid4(),
        )
        self.rows.append(injection)
        return injection

    def active(self, component: str, org_id: uuid.UUID | None, now: datetime) -> Injection | None:
        candidates = [
            row
            for row in self.rows
            if row.component == component
            and row.active_until > now
            and (row.org_id is None or row.org_id == org_id)
        ]
        return candidates[-1] if candidates else None


_UNSET = object()
_cache: dict[tuple[str, str], tuple[float, Injection | None]] = {}


def reset_cache() -> None:
    """Drop the short-lived lookup cache (tests, CLI)."""
    _cache.clear()


def _cache_key(component: str, org_id: uuid.UUID | None) -> tuple[str, str]:
    return component, str(org_id) if org_id is not None else ""


def get_active(
    component: str,
    *,
    org_id: uuid.UUID | object | None = _UNSET,
    now: datetime | None = None,
    store: InjectionStore | None = None,
    use_cache: bool = True,
) -> Injection | None:
    """Active injection for ``component`` in the current org (or an explicit org / platform scope)."""
    target_org = org_id_var.get() if org_id is _UNSET else org_id  # type: ignore[assignment]
    moment = now or datetime.now(UTC)
    key = _cache_key(component, target_org)  # type: ignore[arg-type]
    # An explicit `now` means the caller is time-travelling (tests, replay); never serve that from the cache.
    cacheable = use_cache and now is None
    if cacheable:
        cached = _cache.get(key)
        if cached is not None and cached[0] > time.monotonic():
            return cached[1]
    backend = store or DbInjectionStore()
    try:
        injection = backend.active(component, target_org, moment)  # type: ignore[arg-type]
    except Exception as exc:
        # An unreachable table must not fail-open into a real external call *and* must not break requests:
        # treat "cannot check" as "no injection" and log loudly.
        logger.warning(
            "fault_injection: cannot read injections for {component} ({exc})",
            component=component,
            exc=type(exc).__name__,
        )
        injection = None
    if cacheable:
        _cache[key] = (time.monotonic() + CACHE_TTL_S, injection)
    return injection


def injection_mode(
    component: str,
    *,
    org_id: uuid.UUID | object | None = _UNSET,
    now: datetime | None = None,
    store: InjectionStore | None = None,
) -> str | None:
    """Active mode for ``component`` (None when there is no unexpired row)."""
    injection = get_active(component, org_id=org_id, now=now, store=store)
    return injection.mode if injection is not None else None


def assert_component(
    component: str,
    *,
    org_id: uuid.UUID | object | None = _UNSET,
    now: datetime | None = None,
    store: InjectionStore | None = None,
    sleeper: Callable[[float], None] = time.sleep,
) -> None:
    """Apply the active injection for ``component`` immediately before an outbound call."""
    injection = get_active(component, org_id=org_id, now=now, store=store)
    if injection is None:
        return
    mode = injection.mode
    if mode == "off":
        raise TransientError(f"fault injection: {component} is off")
    if mode == "timeout":
        raise InjectedTimeout(f"fault injection: {component} forced timeout")
    if mode == "error":
        raise NexusError(
            "INTERNAL_ERROR",
            f"fault injection: {component} forced HTTP {injection.status_code}",
            status=injection.status_code,
        )
    if mode == "circuit_open":
        raise NexusError(
            "UPSTREAM_UNAVAILABLE",
            f"fault injection: {component} circuit is open",
            status=502,
        )
    if mode == "slow":
        sleeper(injection.slow_ms / 1000.0)


def degradation_level(
    component: str | None = None,
    *,
    org_id: uuid.UUID | object | None = _UNSET,
    now: datetime | None = None,
    store: InjectionStore | None = None,
) -> int:
    """Degradation level implied by active injections (L3 for deepseek/vllm/neo4j, L2 qcc, L1 reranker)."""
    components = (component,) if component is not None else FAULT_COMPONENTS
    level = 0
    for name in components:
        mode = injection_mode(name, org_id=org_id, now=now, store=store)
        if mode is None:
            continue
        level = max(level, INJECTION_DEGRADE_LEVEL.get(name, 0))
    return level


def graph_backend(
    *,
    org_id: uuid.UUID | object | None = _UNSET,
    now: datetime | None = None,
    store: InjectionStore | None = None,
) -> str:
    """``pg_snapshot`` when Neo4j is unavailable (spec 17.3 L3), otherwise ``neo4j``."""
    mode = injection_mode("neo4j", org_id=org_id, now=now, store=store)
    return "pg_snapshot" if mode in UNAVAILABLE_MODES else "neo4j"


def create_injection(
    component: str,
    mode: str,
    duration_s: float,
    *,
    params: dict[str, Any] | None = None,
    org_id: uuid.UUID | None = None,
    store: InjectionStore | None = None,
    now: datetime | None = None,
    actor: str | None = None,
) -> Injection:
    """Validate and persist one injection (the CLI and T92's drills both call this)."""
    if component not in FAULT_COMPONENTS:
        raise ValueError(f"unknown component {component!r}; expected one of {FAULT_COMPONENTS}")
    if mode not in FAULT_MODES:
        raise ValueError(f"unknown mode {mode!r}; expected one of {FAULT_MODES}")
    if duration_s <= 0:
        raise ValueError("duration must be > 0 seconds")
    moment = now or datetime.now(UTC)
    active_until = moment + timedelta(seconds=float(duration_s))
    backend = store or DbInjectionStore()
    injection = backend.create(
        component,
        mode,
        dict(params or {}),
        active_until,
        org_id,
        actor or actor_var.get(),
    )
    _cache.pop(_cache_key(component, org_id), None)
    return injection


def _parse_args(argv: Sequence[str] | None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        prog="fault_injection",
        description="Create/list application-level fault injections (fault_injections table).",
    )
    parser.add_argument("--component", choices=FAULT_COMPONENTS, help="dependency to break")
    parser.add_argument("--mode", choices=FAULT_MODES, help="how it breaks")
    parser.add_argument(
        "--duration", type=float, default=60.0, help="seconds until the injection expires (default: 60)"
    )
    parser.add_argument("--slow-ms", type=int, default=DEFAULT_SLOW_MS, help="delay for --mode slow")
    parser.add_argument(
        "--status-code", type=int, default=DEFAULT_ERROR_STATUS, help="HTTP status for --mode error"
    )
    parser.add_argument("--org", help="org UUID (omit for a platform-wide injection)")
    parser.add_argument("--list", action="store_true", help="list known components and modes, then exit")
    args = parser.parse_args(argv)
    if args.list:
        return args
    if args.component is None:
        parser.error("--component is required unless --list is used")
    if args.mode is None:
        parser.error("--mode is required unless --list is used")
    if args.duration <= 0:
        parser.error("--duration must be > 0")
    return args


def main(argv: Sequence[str] | None = None, *, store: InjectionStore | None = None) -> int:
    """CLI entry point. Returns a process exit code (0 on success)."""
    args = _parse_args(argv)
    if args.list:
        logger.info("components: {components}", components=", ".join(FAULT_COMPONENTS))
        logger.info("modes: {modes}", modes=", ".join(FAULT_MODES))
        return 0
    org_id: uuid.UUID | None = None
    if args.org:
        try:
            org_id = uuid.UUID(args.org)
        except ValueError:
            logger.error("invalid --org UUID: {org}", org=args.org)
            return 2
    params: dict[str, Any] = {}
    if args.mode == "slow":
        params["slow_ms"] = max(0, args.slow_ms)
    if args.mode == "error":
        params["status_code"] = args.status_code
    injection = create_injection(
        args.component,
        args.mode,
        args.duration,
        params=params,
        org_id=org_id,
        store=store,
        actor="svc:fault_injection",
    )
    logger.info(
        "injected {component}={mode} until {until} (id={id})",
        component=injection.component,
        mode=injection.mode,
        until=injection.active_until.isoformat(),
        id=injection.id,
    )
    return 0


if __name__ == "__main__":  # pragma: no cover - exercised through main() in tests
    raise SystemExit(main())
