"""Daily provider quota ledger (spec 10.2, US-05 AC3/AC4).

Redis holds the real-time counter (``quota:<provider>:<yyyymmdd>``); every successful
reserve also upserts the ``provider_quota_days`` reporting row. Redis being unavailable
must never fail a registry lookup: the ledger falls back to an in-process counter and
records a level-2 degradation note.
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from datetime import UTC, date, datetime, time, timedelta
from typing import Any

import redis
from loguru import logger

from nexus_common import degrade
from nexus_common.config import get_settings
from nexus_common.db import session_scope
from nexus_common.models import ProviderCall, ProviderQuotaDay
from nexus_common.observability.metrics import QUOTA_REMAINING
from nexus_common.resilience._redis import redis_client
from nexus_contracts.generated.internal import ProviderQuota, RegistryProvider

QUOTA_PROVIDERS: tuple[str, ...] = ("qcc_mcp", "akshare", "gleif")

#: AKShare and GLEIF are free but rate-limited; the ledger still reports a daily ceiling.
DEFAULT_DAILY_QUOTAS: dict[str, int] = {
    "qcc_mcp": 500,
    "akshare": 1_000,
    "gleif": 10_000,
}

QUOTA_KEY = "quota:{provider}:{day:%Y%m%d}"
#: The spec names the QCC counter ``quota:qcc:<yyyymmdd>`` (provider token without ``_mcp``).
KEY_PROVIDER = {"qcc_mcp": "qcc"}
DEGRADED_RATIO = 0.20

CallOutcome = str


@dataclass(frozen=True, slots=True)
class ReserveResult:
    """Outcome of taking one unit of a provider's daily quota."""

    ok: bool
    remaining: int
    reset_at: datetime
    used_today: int = 0
    quota: int = 0


@dataclass(frozen=True, slots=True)
class QuotaSnapshot:
    """The value persisted to ``provider_quota_days`` (used for reporting/alerting)."""

    provider: str
    day: date
    used: int
    quota: int
    org_id: uuid.UUID | None = None


@dataclass(frozen=True, slots=True)
class ProviderCallRecord:
    """One upstream call for the ``provider_calls`` table."""

    provider: str
    operation: str
    outcome: CallOutcome
    status_code: int | None = None
    detail: str | None = None


def quota_key(provider: str, day: date) -> str:
    """Redis key for one provider/day: ``quota:qcc:20261027`` (akshare/gleif keep their name)."""
    token = KEY_PROVIDER.get(provider, provider)
    return QUOTA_KEY.format(provider=token, day=day)


def reset_at(now: datetime | None = None) -> datetime:
    """Local-time next midnight (when the daily quota resets)."""
    current = now or datetime.now().astimezone()
    if current.tzinfo is None:
        current = current.replace(tzinfo=UTC)
    local = current.astimezone()
    tomorrow = local.date() + timedelta(days=1)
    return datetime.combine(tomorrow, time.min, tzinfo=local.tzinfo)


def quota_for(provider: str, *, settings: Any | None = None) -> int:
    """Configured daily ceiling. QCC comes from settings; the other layers use defaults."""
    provider = _normalise_provider(provider)
    if provider not in QUOTA_PROVIDERS:
        raise ValueError(f"unknown quota provider: {provider!r}")
    if provider == "qcc_mcp":
        config = settings or get_settings()
        return max(0, int(config.qcc_daily_quota))
    return DEFAULT_DAILY_QUOTAS[provider]


def _normalise_provider(provider: str) -> str:
    """Accept the short Redis token ``qcc`` as an alias for the contract name ``qcc_mcp``."""
    return "qcc_mcp" if provider == "qcc" else provider


class QuotaLedger:
    """Redis counter + ``provider_quota_days`` persistence for one process."""

    def __init__(
        self,
        *,
        client: redis.Redis | None = None,
        persist: Any | None = None,
        quotas: dict[str, int] | None = None,
        now: Any | None = None,
    ) -> None:
        self._client = client
        self._persist_hook = persist
        self._quotas = dict(quotas or {})
        self._now = now
        #: In-process fallback when Redis is down (also used to keep tests hermetic).
        self._memory: dict[tuple[str, date], int] = {}

    @property
    def client(self) -> redis.Redis:
        if self._client is None:
            self._client = redis_client()
        return self._client

    def _current_time(self) -> datetime:
        return self._now() if callable(self._now) else datetime.now().astimezone()

    def _quota(self, provider: str) -> int:
        if provider in self._quotas:
            return max(0, int(self._quotas[provider]))
        return quota_for(provider)

    # -- Public API ----------------------------------------------------------------------

    def reserve(self, provider: str, org_id: uuid.UUID | None = None) -> ReserveResult:
        """Take one unit; never raises when Redis is unavailable."""
        provider = _normalise_provider(provider)
        day = self._current_time().date()
        reset = reset_at(self._current_time())
        quota = self._quota(provider)
        used = self._increment(provider, day, reset)
        remaining = max(0, quota - used)
        snapshot = QuotaSnapshot(
            provider=provider, day=day, used=used, quota=quota, org_id=org_id
        )
        self._persist(snapshot)

        status = ReserveResult(
            ok=used <= quota,
            remaining=remaining,
            reset_at=reset,
            used_today=used,
            quota=quota,
        )
        QUOTA_REMAINING.labels(provider=provider).set(remaining)
        return status

    def remaining(
        self, provider: str, org_id: uuid.UUID | None = None
    ) -> ReserveResult:
        """Read (without consuming) the current remaining quota and reset time."""
        provider = _normalise_provider(provider)
        day = self._current_time().date()
        reset = reset_at(self._current_time())
        quota = self._quota(provider)
        used = self._read(provider, day)
        remaining = max(0, quota - used)
        QUOTA_REMAINING.labels(provider=provider).set(remaining)
        return ReserveResult(
            ok=remaining > 0,
            remaining=remaining,
            reset_at=reset,
            used_today=used,
            quota=quota,
        )

    def report(self, org_id: uuid.UUID | None = None) -> list[ProviderQuota]:
        """Contract payload for ``GET /internal/registry/quota`` (all three layers)."""
        report: list[ProviderQuota] = []
        for provider in QUOTA_PROVIDERS:
            status = self.remaining(provider, org_id)
            degraded = status.quota > 0 and status.remaining < status.quota * DEGRADED_RATIO
            report.append(
                ProviderQuota(
                    provider=RegistryProvider.model_validate(provider),
                    remaining=status.remaining,
                    quota=status.quota,
                    used_today=status.used_today,
                    reset_at=status.reset_at,
                    degraded=degraded,
                )
            )
        return report

    # -- Internal ------------------------------------------------------------------------

    def _increment(self, provider: str, day: date, reset: datetime) -> int:
        key = quota_key(provider, day)
        try:
            used = int(self.client.incr(key))
            if used == 1:
                ttl = max(1, int((reset - self._current_time()).total_seconds()))
                self.client.expire(key, ttl)
            return used
        except redis.RedisError as exc:
            logger.warning(
                "quota: redis unavailable for {provider} ({error}); using process counter",
                provider=provider,
                error=type(exc).__name__,
            )
            degrade.note(2, "quota_redis_unavailable")
            used = self._memory.get((provider, day), 0) + 1
            self._memory[(provider, day)] = used
            return used

    def _read(self, provider: str, day: date) -> int:
        key = quota_key(provider, day)
        try:
            raw = self.client.get(key)
        except redis.RedisError as exc:
            logger.warning(
                "quota: redis unavailable while reading {provider} ({error}); using process counter",
                provider=provider,
                error=type(exc).__name__,
            )
            degrade.note(2, "quota_redis_unavailable")
            return self._memory.get((provider, day), 0)
        if raw is None:
            return self._memory.get((provider, day), 0)
        try:
            return int(raw)
        except (TypeError, ValueError):
            logger.warning("quota: ignoring non-numeric counter {raw!r} for {key}", raw=raw, key=key)
            return 0

    def _persist(self, snapshot: QuotaSnapshot) -> None:
        if self._persist_hook is not None:
            self._persist_hook(snapshot)
            return
        persist_quota_day(snapshot)


def persist_quota_day(snapshot: QuotaSnapshot) -> None:
    """Upsert the daily reporting row; failures only produce a warning (Redis is the live value)."""
    try:
        with session_scope(snapshot.org_id) as session:
            query = session.query(ProviderQuotaDay).filter(
                ProviderQuotaDay.provider == snapshot.provider,
                ProviderQuotaDay.day == snapshot.day,
                ProviderQuotaDay.is_deleted == 0,
            )
            query = (
                query.filter(ProviderQuotaDay.org_id.is_(None))
                if snapshot.org_id is None
                else query.filter(ProviderQuotaDay.org_id == snapshot.org_id)
            )
            row = query.one_or_none()
            if row is None:
                session.add(
                    ProviderQuotaDay(
                        provider=snapshot.provider,
                        day=snapshot.day,
                        used=snapshot.used,
                        quota=snapshot.quota,
                        org_id=snapshot.org_id,
                        created_by="svc:registry",
                        updated_by="svc:registry",
                    )
                )
            else:
                row.used = max(row.used, snapshot.used)
                row.quota = snapshot.quota
                row.updated_by = "svc:registry"
    except Exception as exc:  # never let quota reporting fail a lookup
        logger.warning(
            "quota: could not persist {provider} {day} ({error})",
            provider=snapshot.provider,
            day=snapshot.day.isoformat(),
            error=type(exc).__name__,
        )


def record_provider_call(record: ProviderCallRecord, *, project_id: uuid.UUID | None = None) -> None:
    """Append one ``provider_calls`` row; never raises."""
    try:
        with session_scope(None) as session:
            session.add(
                ProviderCall(
                    provider=record.provider,
                    operation=record.operation,
                    outcome=record.outcome,
                    project_id=project_id,
                    created_by="svc:registry",
                )
            )
    except Exception as exc:  # metering must not break the data chain
        logger.warning(
            "provider_calls: could not record {provider}/{outcome} ({error})",
            provider=record.provider,
            outcome=record.outcome,
            error=type(exc).__name__,
        )
