"""QCC MCP provider tests (T52 AC1, AC2, AC4 + 401/403 edge case).

Every network call is mocked with respx; the quota ledger uses an in-memory fake so a
missing key, an exhausted quota and an invalid key are all exercised without containers.
"""

from __future__ import annotations

import json
import uuid
from datetime import datetime
from typing import Any

import httpx
import respx
from loguru import logger

from nexus_common import degrade
from nexus_registry import service as _registry_service  # noqa: F401  # breaks providers <-> lookup cycle
from nexus_registry.providers.qcc import (
    QCC_AUTH_FAILURES,
    QCC_MCP_ENDPOINT,
    QccProvider,
)
from nexus_registry.providers.quota import ProviderCallRecord, QuotaLedger, quota_key
from nexus_registry.service.types import EntityView


class FakeRedis:
    def __init__(self, values: dict[str, int] | None = None) -> None:
        self.values = dict(values or {})
        self.expiries: dict[str, int] = {}

    def incr(self, key: str) -> int:
        self.values[key] = int(self.values.get(key, 0)) + 1
        return self.values[key]

    def expire(self, key: str, ttl: int) -> bool:
        self.expiries[key] = ttl
        return True

    def get(self, key: str) -> bytes | None:
        value = self.values.get(key)
        return None if value is None else str(value).encode()


def entity(**attrs: Any) -> EntityView:
    return EntityView(
        id=uuid.uuid4(),
        org_id=None,
        kind="company",
        name=attrs.pop("name", "贵州茅台酒股份有限公司"),
        uscc=attrs.pop("uscc", "91520000214400165L"),
        attrs=attrs,
    )


def ledger(*, used: int = 0, quota: int = 500) -> QuotaLedger:
    today = datetime.now().astimezone().date()
    client = FakeRedis({quota_key("qcc_mcp", today): used}) if used else FakeRedis()
    return QuotaLedger(
        client=client,  # type: ignore[arg-type]
        persist=lambda _: None,
        quotas={"qcc_mcp": quota},
    )


def mcp_text(payload: dict[str, Any]) -> dict[str, Any]:
    return {
        "jsonrpc": "2.0",
        "id": "1",
        "result": {"content": [{"type": "text", "text": json.dumps(payload)}]},
    }


@respx.mock
def test_no_key_is_skipped_disabled() -> None:
    """AC1: no key -> skipped(disabled), no HTTP call, no exception, no key in logs."""
    messages: list[str] = []
    sink = logger.add(lambda message: messages.append(str(message)), level="DEBUG")
    try:
        provider = QccProvider(api_key="", ledger=ledger(), rate_limiter=lambda *_: True)
        result = provider.lookup(entity(), ["basic", "shareholder"])
    finally:
        logger.remove(sink)

    assert list(result) == []
    assert result.skipped[0].provider == "qcc_mcp"
    assert result.skipped[0].reason == "disabled"
    assert len(respx.calls) == 0
    assert provider.available() is False
    assert provider.skip_reason(private_entity=False, env="prod") == "disabled"
    assert all("api_key" not in message.lower() for message in messages)


@respx.mock
def test_quota_exhausted_degrades() -> None:
    """AC2: exhausted quota -> skipped, level 2 degradation, one provider_calls row."""
    degrade.reset()
    calls: list[ProviderCallRecord] = []
    provider = QccProvider(
        api_key="test-key",
        ledger=ledger(used=5, quota=5),
        call_sink=calls.append,
        rate_limiter=lambda *_: True,
    )

    result = provider.lookup(entity(), ["basic"])

    assert list(result) == []
    assert result.skipped[0].reason == "quota_exhausted"
    assert degrade.noted_level() >= 2
    assert [record.outcome for record in calls] == ["quota_exhausted"]
    assert calls[0].provider == "qcc_mcp"
    assert len(respx.calls) == 0


@respx.mock
def test_cache_hit_skips_paid() -> None:
    """AC4: a valid registry_facts cache means the paid layer is not called."""
    calls: list[ProviderCallRecord] = []
    ledger_client = FakeRedis()
    provider = QccProvider(
        api_key="test-key",
        ledger=QuotaLedger(
            client=ledger_client,  # type: ignore[arg-type]
            persist=lambda _: None,
            quotas={"qcc_mcp": 500},
        ),
        cache_lookup=lambda _entity, _kind: True,
        call_sink=calls.append,
        rate_limiter=lambda *_: True,
    )

    result = provider.lookup(entity(), ["basic", "shareholder"])

    assert list(result) == []
    assert result.skipped == []
    assert calls == []
    assert len(respx.calls) == 0
    # No quota was consumed because the cache short-circuited the layer.
    assert ledger_client.values == {}


@respx.mock
def test_401_is_error_not_crash() -> None:
    """Edge case: 401/403 -> skipped(error) + alert metric, no retry storm."""
    before = QCC_AUTH_FAILURES._value.get()
    calls: list[ProviderCallRecord] = []
    respx.post(QCC_MCP_ENDPOINT).mock(return_value=httpx.Response(401))
    provider = QccProvider(
        api_key="revoked-key",
        ledger=ledger(),
        call_sink=calls.append,
        rate_limiter=lambda *_: True,
    )

    result = provider.lookup(entity(), ["basic"])

    assert list(result) == []
    assert result.skipped[0].reason == "error"
    assert "401" in (result.skipped[0].detail or "")
    assert [record.outcome for record in calls] == ["error"]
    assert len(respx.calls) == 1  # never retried
    assert QCC_AUTH_FAILURES._value.get() == before + 1


@respx.mock
def test_403_is_error_not_crash() -> None:
    calls: list[ProviderCallRecord] = []
    respx.post(QCC_MCP_ENDPOINT).mock(return_value=httpx.Response(403))
    provider = QccProvider(
        api_key="revoked-key",
        ledger=ledger(),
        call_sink=calls.append,
        rate_limiter=lambda *_: True,
    )

    result = provider.lookup(entity(), ["basic"])

    assert list(result) == []
    assert result.skipped[0].reason == "error"
    assert "403" in (result.skipped[0].detail or "")
    assert [record.outcome for record in calls] == ["error"]
    assert len(respx.calls) == 1


@respx.mock
def test_successful_basic_call_maps_tool_and_hides_key() -> None:
    route = respx.post(QCC_MCP_ENDPOINT).mock(
        return_value=httpx.Response(200, json=mcp_text({"name": "贵州茅台", "status_text": "存续"}))
    )
    messages: list[str] = []
    sink = logger.add(lambda message: messages.append(str(message)), level="DEBUG")
    secret = "super-secret-qcc-key"
    try:
        provider = QccProvider(
            api_key=secret,
            ledger=ledger(),
            call_sink=lambda _: None,
            rate_limiter=lambda *_: True,
        )
        result = provider.lookup(entity(), ["basic"])
    finally:
        logger.remove(sink)

    assert len(result) == 1
    assert result[0].fact_kind == "basic"
    assert result[0].payload["name"] == "贵州茅台"
    assert result[0].payload["status"] == "active"
    assert result.skipped == []

    request = route.calls[0].request
    body = json.loads(request.content)
    assert body["params"]["name"] == "company_basic"
    assert request.headers["authorization"] == f"Bearer {secret}"
    assert all(secret not in message for message in messages)
