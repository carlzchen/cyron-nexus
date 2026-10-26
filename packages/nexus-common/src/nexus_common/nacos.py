"""Nacos configuration client with local cache and Redis/default fallback (task T58, spec 17.3 / US-15).

The client deliberately never blocks process startup: reads return the cached value (or the caller's
default) and a background thread, started by :meth:`NacosClient.subscribe`, refreshes the subscribed keys
every ``settings.degrade_poll_interval_s`` seconds (30 by default). A synchronous refresh happens lazily in
:meth:`get` once a cached entry is older than that window, so a change is visible within 30 seconds even
when no background thread was started.

Nacos values are plain strings; :func:`decode_value` turns JSON, integers and booleans into Python values and
keeps everything else as text (``degrade.level`` -> ``3``, ``breaker.deepseek`` -> ``{"fail_max": 5}``).

Every observed change is appended to :attr:`NacosClient.changes`, returned by :meth:`last_change` and
persisted to ``config_changes`` (``source='nacos'``). A change of ``degrade.level`` / ``degrade.level.<org>``
also writes a manual ``degrade_events`` row, which is what the system timeline shows (US-15 AC1).
"""

from __future__ import annotations

import json
import threading
import uuid
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any

import httpx
import redis
from loguru import logger

from nexus_common.config import Settings, get_settings

CONFIG_PATH = "/nacos/v1/cs/configs"
DEFAULT_GROUP = "DEFAULT_GROUP"

GLOBAL_DEGRADE_KEY = "degrade.level"
ORG_DEGRADE_KEY = "degrade.level.{org_id}"

#: All configuration keys owned by this task (documented here so services use the same spelling).
CONFIG_KEYS: tuple[str, ...] = (
    GLOBAL_DEGRADE_KEY,
    "degrade.level.<org>",
    "llm.route.<purpose>",
    "rule.thresholds.<code>",
    "rate_limit.<scope>",
    "breaker.<name>",
)


@dataclass(frozen=True)
class ConfigChange:
    """One observed Nacos value change (also the shape persisted to ``config_changes``)."""

    key: str
    old_value: Any
    new_value: Any
    actor: str = "svc:nacos"
    source: str = "nacos"
    org_id: uuid.UUID | None = None
    at: datetime = field(default_factory=lambda: datetime.now(UTC))

    @property
    def old(self) -> Any:
        """Short alias used by callers that build audit payloads."""
        return self.old_value

    @property
    def new(self) -> Any:
        """Short alias used by callers that build audit payloads."""
        return self.new_value


@dataclass(frozen=True)
class BreakerConfig:
    """Breaker thresholds from Nacos (validated, with settings defaults as fallback)."""

    fail_max: int
    reset_timeout_s: int


@dataclass(frozen=True)
class RateLimitConfig:
    """Per-scope token bucket settings from Nacos."""

    rate_per_s: float
    burst: int


ChangeRecorder = Callable[[ConfigChange], None]
#: level, component, reason, trigger, org_id
EventHook = Callable[[int, str, str, str, uuid.UUID | None], None]


def decode_value(raw: str) -> Any:
    """Decode a Nacos value: JSON first, then integer/boolean, otherwise the trimmed text."""
    text = (raw or "").strip()
    if text == "":
        return ""
    try:
        return json.loads(text)
    except (TypeError, ValueError):
        pass
    lowered = text.lower()
    if lowered == "true":
        return True
    if lowered == "false":
        return False
    try:
        return int(text)
    except ValueError:
        return text


def _as_level(value: Any) -> int:
    """Coerce a config value to a valid L0-L4 level (invalid values are ignored)."""
    try:
        level = int(value)
    except (TypeError, ValueError):
        return 0
    return level if 0 <= level <= 4 else 0


def _default_change_recorder(change: ConfigChange) -> None:
    """Persist a change to ``config_changes``; failures are logged, never raised."""
    from nexus_common.context import actor_var
    from nexus_common.db import session_scope
    from nexus_common.models import ConfigChange as ConfigChangeRow

    with session_scope(change.org_id) as session:
        session.add(
            ConfigChangeRow(
                key=change.key,
                old_value=change.old_value,
                new_value=change.new_value,
                source=change.source,
                actor=change.actor or actor_var.get(),
                created_by=actor_var.get(),
                org_id=change.org_id,
            )
        )


def _default_event_hook(
    level: int, component: str, reason: str, trigger: str, org_id: uuid.UUID | None
) -> None:
    """Write the degradation timeline row for a Nacos-driven manual level change."""
    from nexus_common import degrade

    degrade.record_event(level, component, reason, trigger=trigger, org_id=org_id)


def _org_from_key(key: str) -> uuid.UUID | None:
    prefix = f"{GLOBAL_DEGRADE_KEY}."
    if not key.startswith(prefix):
        return None
    try:
        return uuid.UUID(key[len(prefix) :])
    except ValueError:
        return None


class NacosClient:
    """Small synchronous Nacos 2.x client for the keys in :data:`CONFIG_KEYS`.

    ``http`` is injectable so unit tests can run without Nacos (and without Docker). The production client is
    built by :func:`client` with the URL/credentials from :class:`~nexus_common.config.Settings`.
    """

    def __init__(
        self,
        *,
        base_url: str | None = None,
        username: str | None = None,
        password: str | None = None,
        namespace: str | None = None,
        group: str = DEFAULT_GROUP,
        poll_interval_s: float | None = None,
        http: httpx.Client | Any | None = None,
        recorder: ChangeRecorder | None = None,
        event_hook: EventHook | None = None,
        clock: Callable[[], float] | None = None,
        settings: Settings | None = None,
    ) -> None:
        import time

        self._settings = settings or get_settings()
        self.base_url = (base_url or self._settings.nacos_url).rstrip("/")
        self.username = username if username is not None else self._settings.nacos_username
        self.password = password if password is not None else self._settings.nacos_password.get_secret_value()
        self.namespace = namespace if namespace is not None else self._settings.nacos_namespace
        self.group = group
        self.poll_interval_s = float(
            poll_interval_s if poll_interval_s is not None else self._settings.degrade_poll_interval_s
        )
        if self.poll_interval_s < 1:
            raise ValueError("poll_interval_s must be >= 1")
        self._clock = clock or time.monotonic
        self._recorder = recorder or _default_change_recorder
        self._event_hook = event_hook or _default_event_hook
        self._http = http or httpx.Client(
            base_url=self.base_url,
            timeout=httpx.Timeout(
                min(float(self._settings.http_connect_timeout_s), self.poll_interval_s),
                connect=float(self._settings.http_connect_timeout_s),
            ),
        )

        self._values: dict[str, Any] = {}
        self._known: dict[str, Any] = {}
        self._fetched_at: dict[str, float] = {}
        self._last_change: dict[str, ConfigChange] = {}
        self.changes: list[ConfigChange] = []
        self._keys: set[str] = set()
        self._available = True
        self._notified_down = False

        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._lock = threading.RLock()

    # ------------------------------------------------------------------ state

    @property
    def available(self) -> bool:
        """False after the last refresh failed (the client then serves cached/default values)."""
        return self._available

    @property
    def subscribed_keys(self) -> tuple[str, ...]:
        return tuple(sorted(self._keys))

    @property
    def running(self) -> bool:
        return self._thread is not None and self._thread.is_alive()

    def last_change(self, key: str) -> ConfigChange | None:
        """Most recent observed change for ``key`` (None when it never changed)."""
        return self._last_change.get(key)

    # ------------------------------------------------------------------ reading

    def get(self, key: str, default: Any = None) -> Any:
        """Return the cached value for ``key``, refreshing when the cached entry is stale.

        A Nacos outage never raises: the caller gets its ``default`` (the caller then falls back to Redis or
        hard-coded defaults, which is exactly what :func:`nexus_common.degrade.current_level` does).
        """
        with self._lock:
            cached = key in self._values
            fresh = cached and (self._clock() - self._fetched_at.get(key, 0.0)) < self.poll_interval_s
        if not fresh:
            self.refresh([key])
        with self._lock:
            if key not in self._values:
                return default
            value = self._values[key]
        return default if value is None else value

    def get_int(self, key: str, default: int = 0) -> int:
        """Convenience wrapper for integer settings such as ``degrade.level``."""
        value = self.get(key, default)
        try:
            return int(value)
        except (TypeError, ValueError):
            return default

    def breaker_config(
        self, name: str, *, default_fail_max: int | None = None, default_reset_timeout_s: int | None = None
    ) -> BreakerConfig:
        """Breaker thresholds from ``breaker.<name>`` (cached by :meth:`get`), settings as fallback.

        Accepts ``{"fail_max": 5, "reset_timeout_s": 30}`` (or the long ``reset_timeout`` spelling used by
        older configs). Invalid or unavailable values fall back to the process settings.
        """
        fail_default = int(default_fail_max or self._settings.breaker_fail_max)
        reset_default = int(default_reset_timeout_s or self._settings.breaker_reset_timeout_s)
        raw = self.get(f"breaker.{name}", None)
        if isinstance(raw, str):
            try:
                raw = json.loads(raw)
            except ValueError:
                raw = None
        if not isinstance(raw, dict):
            return BreakerConfig(fail_default, reset_default)
        try:
            fail_max = int(raw.get("fail_max", fail_default))
            reset_candidate = raw.get("reset_timeout_s", raw.get("reset_timeout", reset_default))
            reset_timeout = int(reset_default if reset_candidate is None else reset_candidate)
        except (TypeError, ValueError):
            return BreakerConfig(fail_default, reset_default)
        if fail_max < 1 or reset_timeout < 1:
            return BreakerConfig(fail_default, reset_default)
        return BreakerConfig(fail_max, reset_timeout)

    def rate_limit_config(
        self, scope: str, *, default_rate_per_s: float = 1.0, default_burst: int = 1
    ) -> RateLimitConfig:
        """Token-bucket settings from ``rate_limit.<scope>`` with safe defaults."""
        raw = self.get(f"rate_limit.{scope}", None)
        if isinstance(raw, str):
            try:
                raw = json.loads(raw)
            except ValueError:
                raw = None
        if not isinstance(raw, dict):
            return RateLimitConfig(default_rate_per_s, default_burst)
        try:
            rate = float(raw.get("rate_per_s", default_rate_per_s))
            burst = int(raw.get("burst", default_burst))
        except (TypeError, ValueError):
            return RateLimitConfig(default_rate_per_s, default_burst)
        if rate <= 0 or burst < 1:
            return RateLimitConfig(default_rate_per_s, default_burst)
        return RateLimitConfig(rate, burst)

    def rule_thresholds(self, code: str, default: dict[str, Any] | None = None) -> dict[str, Any]:
        """``rule.thresholds.<code>`` as a dict (empty dict when missing/unavailable)."""
        raw = self.get(f"rule.thresholds.{code}", default or {})
        return raw if isinstance(raw, dict) else (default or {})

    def llm_route(self, purpose: str, default: dict[str, Any] | None = None) -> dict[str, Any]:
        """``llm.route.<purpose>`` as a dict (empty dict when missing/unavailable)."""
        raw = self.get(f"llm.route.{purpose}", default or {})
        return raw if isinstance(raw, dict) else (default or {})

    # ------------------------------------------------------------------ refreshing

    def refresh(self, keys: Iterable[str] | None = None) -> bool:
        """Fetch ``keys`` (default: every subscribed key) once. Returns True when every fetch succeeded."""
        selected = list(keys) if keys is not None else sorted(self._keys)
        ok = True
        for key in selected:
            ok = self._refresh_one(key) and ok
        return ok

    def poll_once(self) -> bool:
        """One poll cycle used by the background thread and by tests."""
        return self.refresh()

    def _refresh_one(self, key: str) -> bool:
        success, value = self._fetch(key)
        if not success:
            self._mark_unavailable(key)
            return False
        self._mark_available()
        change: ConfigChange | None = None
        with self._lock:
            previous_known = key in self._known
            old_value = self._known.get(key)
            self._values[key] = value
            self._fetched_at[key] = self._clock()
            if previous_known and old_value != value:
                change = ConfigChange(
                    key=key,
                    old_value=old_value,
                    new_value=value,
                    actor="svc:nacos",
                    source="nacos",
                    org_id=_org_from_key(key),
                )
                self.changes.append(change)
                self._last_change[key] = change
            self._known[key] = value
        if change is not None:
            self._record_change(change)
        return True

    def _fetch(self, key: str) -> tuple[bool, Any]:
        params: dict[str, str] = {"dataId": key, "group": self.group}
        if self.namespace and self.namespace != "public":
            params["tenant"] = self.namespace
        if self.username:
            params["username"] = self.username
        if self.password:
            params["password"] = self.password
        try:
            response = self._http.get(CONFIG_PATH, params=params)
        except Exception as exc:  # httpx transport errors, TransientError from the shared hook, ...
            logger.warning("nacos: read of {key} failed ({exc})", key=key, exc=type(exc).__name__)
            return False, None
        status = getattr(response, "status_code", 0)
        if status == 404:
            # The key is simply not configured yet; Nacos itself is healthy.
            return True, None
        if status != 200:
            logger.warning("nacos: read of {key} returned HTTP {status}", key=key, status=status)
            return False, None
        return True, decode_value(getattr(response, "text", ""))

    def _record_change(self, change: ConfigChange) -> None:
        try:
            self._recorder(change)
        except Exception as exc:  # DB down must not break configuration reads
            logger.warning(
                "nacos: could not persist config change {key} ({exc})", key=change.key, exc=type(exc).__name__
            )
        if change.key == GLOBAL_DEGRADE_KEY or change.key.startswith(f"{GLOBAL_DEGRADE_KEY}."):
            self._record_degrade_event(change)

    def _record_degrade_event(self, change: ConfigChange) -> None:
        level = _as_level(change.new_value)
        if level < 1:
            return
        reason = f"nacos {change.key} changed to {level}"
        try:
            self._event_hook(level, "nacos", reason, "manual", _org_from_key(change.key))
        except Exception as exc:
            logger.warning(
                "nacos: could not record degrade event for {key} ({exc})",
                key=change.key,
                exc=type(exc).__name__,
            )

    def _mark_unavailable(self, key: str) -> None:
        self._available = False
        if self._notified_down:
            return
        self._notified_down = True
        logger.warning("nacos: unavailable while reading {key}; serving cache/defaults", key=key)
        try:
            from nexus_common import degrade

            degrade.note(0, f"nacos unavailable: {key}")
        except Exception:  # pragma: no cover - degrade must never turn a config read into a failure
            logger.debug("nacos: could not record the unavailable note")

    def _mark_available(self) -> None:
        self._available = True
        self._notified_down = False

    # ------------------------------------------------------------------ background polling

    def subscribe(self, keys: Iterable[str]) -> None:
        """Register ``keys`` and start the background refresh thread (idempotent)."""
        with self._lock:
            self._keys.update(keys)
        self.start()

    def start(self) -> threading.Thread:
        """Start the daemon refresh thread; long polling timeouts never block the caller."""
        with self._lock:
            if self._thread is not None and self._thread.is_alive():
                return self._thread
            self._stop.clear()
            thread = threading.Thread(target=self._poll_loop, name="nacos-config", daemon=True)
            self._thread = thread
            thread.start()
            return thread

    def _poll_loop(self) -> None:
        while not self._stop.is_set():
            try:
                self.refresh()
            except Exception as exc:  # pragma: no cover - refresh already handles its own failures
                logger.warning("nacos: poll cycle failed ({exc})", exc=type(exc).__name__)
            self._stop.wait(self.poll_interval_s)

    def stop(self, timeout: float = 1.0) -> None:
        """Stop the background thread (used by app shutdown and tests)."""
        self._stop.set()
        thread = self._thread
        if thread is not None and thread.is_alive():
            thread.join(timeout=timeout)
        self._thread = None

    def close(self) -> None:
        self.stop()
        close = getattr(self._http, "close", None)
        if callable(close):
            close()


_default_client: NacosClient | None = None
_default_lock = threading.Lock()


def client() -> NacosClient:
    """Process-wide Nacos client (lazy; no network call and no thread at import/first construction)."""
    global _default_client
    with _default_lock:
        if _default_client is None:
            _default_client = NacosClient()
        return _default_client


def reset_client() -> None:
    """Forget the process-wide client (tests and app shutdown)."""
    global _default_client
    with _default_lock:
        existing, _default_client = _default_client, None
    if existing is not None:
        existing.close()


def redis_level(org_id: uuid.UUID | None) -> int:
    """Manual level stored in Redis (``degrade:level`` / ``degrade:level:<org>``), 0 when unavailable."""
    from nexus_common.resilience._redis import redis_client

    keys = ["degrade:level"]
    if org_id is not None:
        keys.append(f"degrade:level:{org_id}")
    try:
        values = redis_client().mget(keys)
    except redis.RedisError:
        return 0
    levels: list[int] = []
    for raw in values:
        if raw is None:
            continue
        try:
            levels.append(int(raw))
        except (TypeError, ValueError):
            continue
    return max(levels, default=0)
