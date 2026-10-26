"""Quota ledger tests (T52 AC5 + quota edge cases).

Redis is replaced by a tiny in-memory fake; persistence is exercised through the
injectable ``persist`` hook so these stay unit tests (no containers).
"""

from __future__ import annotations

import uuid
from datetime import datetime

import pytest
import redis
from fastapi.testclient import TestClient

from nexus_common import degrade
from nexus_common.auth import Principal, internal_principal
from nexus_registry.app import create_app
from nexus_registry.providers.quota import (
    QuotaLedger,
    QuotaSnapshot,
    quota_key,
    reset_at,
)
from nexus_registry.routers.quota import get_quota_ledger


class FakeRedis:
    """Just the handful of Redis operations the ledger uses."""

    def __init__(self, values: dict[str, int] | None = None) -> None:
        self.values = dict(values or {})
        self.expiries: dict[str, int] = {}
        self.error: Exception | None = None

    def incr(self, key: str) -> int:
        if self.error is not None:
            raise self.error
        self.values[key] = int(self.values.get(key, 0)) + 1
        return self.values[key]

    def expire(self, key: str, ttl: int) -> bool:
        if self.error is not None:
            raise self.error
        self.expiries[key] = ttl
        return True

    def get(self, key: str) -> bytes | None:
        if self.error is not None:
            raise self.error
        value = self.values.get(key)
        return None if value is None else str(value).encode()


def test_daily_ledger_upsert() -> None:
    """Two reserves increment the same daily row (first insert, then update)."""
    client = FakeRedis()
    snapshots: list[QuotaSnapshot] = []
    ledger = QuotaLedger(
        client=client,  # type: ignore[arg-type]
        persist=snapshots.append,
        quotas={"qcc_mcp": 100},
    )

    first = ledger.reserve("qcc_mcp", None)
    second = ledger.reserve("qcc_mcp", None)

    assert first.ok is True
    assert first.used_today == 1
    assert first.remaining == 99
    assert second.used_today == 2
    assert second.remaining == 98
    assert [row.used for row in snapshots] == [1, 2]
    assert all(row.provider == "qcc_mcp" and row.quota == 100 for row in snapshots)
    key = next(iter(client.values))
    assert key.startswith("quota:qcc:")
    assert key.endswith(datetime.now().astimezone().strftime("%Y%m%d"))
    assert client.expiries[key] > 0


def test_quota_exhausted_stops_reserving() -> None:
    ledger = QuotaLedger(
        client=FakeRedis(),  # type: ignore[arg-type]
        persist=lambda _: None,
        quotas={"qcc_mcp": 1},
    )

    assert ledger.reserve("qcc_mcp").ok is True
    exhausted = ledger.reserve("qcc_mcp")

    assert exhausted.ok is False
    assert exhausted.remaining == 0
    assert exhausted.used_today == 2


def test_reset_at() -> None:
    reset = reset_at()

    assert reset.hour == 0
    assert reset.minute == 0
    assert reset.second == 0
    assert reset.tzinfo is not None
    assert reset > datetime.now().astimezone()
    assert (reset - datetime.now().astimezone()).total_seconds() <= 24 * 3600


def test_redis_down_fallback() -> None:
    """Redis errors must not fail the lookup; use a process counter and note level 2."""
    degrade.reset()
    client = FakeRedis()
    client.error = redis.ConnectionError("redis down")
    ledger = QuotaLedger(
        client=client,  # type: ignore[arg-type]
        persist=lambda _: None,
        quotas={"qcc_mcp": 3},
    )

    first = ledger.reserve("qcc_mcp", None)
    second = ledger.reserve("qcc_mcp", None)
    status = ledger.remaining("qcc_mcp", None)

    assert first.ok is True
    assert first.used_today == 1
    assert second.used_today == 2
    assert status.used_today == 2
    assert status.remaining == 1
    assert degrade.noted_level() >= 2


def test_quota_key_matches_spec() -> None:
    assert quota_key("qcc_mcp", datetime(2026, 10, 27).date()) == "quota:qcc:20261027"
    assert quota_key("akshare", datetime(2026, 10, 27).date()) == "quota:akshare:20261027"


# -- AC5: GET /internal/registry/quota ---------------------------------------------------


def _client(ledger: QuotaLedger) -> TestClient:
    org = uuid.uuid4()
    principal = Principal(
        user_id=None,
        org_id=org,
        org_code="registry-test",
        roles=frozenset(),
        group_codes=frozenset(),
        actor="svc:registry-test",
    )
    app = create_app()
    app.dependency_overrides[internal_principal] = lambda: principal
    app.dependency_overrides[get_quota_ledger] = lambda: ledger
    return TestClient(app)


def test_quota_endpoint_reports_all_providers_and_degrades_qcc() -> None:
    today = datetime.now().astimezone().date()
    client = FakeRedis({quota_key("qcc_mcp", today): 90})
    ledger = QuotaLedger(
        client=client,  # type: ignore[arg-type]
        persist=lambda _: None,
        quotas={"qcc_mcp": 100, "akshare": 1000, "gleif": 10000},
    )

    response = _client(ledger).get("/internal/registry/quota")

    assert response.status_code == 200, response.text
    providers = {item["provider"]: item for item in response.json()["providers"]}
    assert list(providers) == ["qcc_mcp", "akshare", "gleif"]
    assert providers["qcc_mcp"]["remaining"] == 10
    assert providers["qcc_mcp"]["quota"] == 100
    assert providers["qcc_mcp"]["degraded"] is True
    assert providers["akshare"]["remaining"] == 1000
    assert providers["akshare"]["degraded"] is False
    assert providers["gleif"]["remaining"] == 10000
    for item in providers.values():
        assert item["reset_at"]
        assert item["used_today"] >= 0


def test_quota_endpoint_healthy_qcc_not_degraded() -> None:
    ledger = QuotaLedger(
        client=FakeRedis(),  # type: ignore[arg-type]
        persist=lambda _: None,
        quotas={"qcc_mcp": 100, "akshare": 1000, "gleif": 10000},
    )

    response = _client(ledger).get("/internal/registry/quota")

    assert response.status_code == 200
    qcc = next(item for item in response.json()["providers"] if item["provider"] == "qcc_mcp")
    assert qcc["remaining"] == 100
    assert qcc["degraded"] is False


@pytest.mark.parametrize("_", [0])
def test_report_does_not_consume_quota(_: int) -> None:
    """A read-only report must not increment the counter."""
    client = FakeRedis()
    ledger = QuotaLedger(
        client=client,  # type: ignore[arg-type]
        persist=lambda _: None,
        quotas={"qcc_mcp": 100, "akshare": 1000, "gleif": 10000},
    )

    ledger.report(None)
    ledger.report(None)

    assert all(value == 0 for value in client.values.values())
