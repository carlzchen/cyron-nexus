"""Tianyancha MCP provider tests (T100 AC1–AC3 + quota/rate/private edge cases).

The recorded real responses in ``tests/fixtures/tianyancha/`` are replayed with respx, so the
Markdown-table parsing, the ``call_tool`` proxy and the entitlement cache are exercised
without reaching the network.
"""

from __future__ import annotations

import json
import uuid
from collections.abc import Callable
from datetime import datetime
from pathlib import Path
from typing import Any

import httpx
import respx

from nexus_registry import service as _registry_service  # noqa: F401  # breaks providers <-> lookup cycle
from nexus_registry.providers.quota import ProviderCallRecord, QuotaLedger, quota_key
from nexus_registry.providers.tianyancha import (
    TIANYANCHA_DEFAULT_URL,
    TianyanchaProvider,
    clear_entitlement_cache,
)
from nexus_registry.service.types import EntityView

FIXTURES = Path(__file__).resolve().parents[1] / "fixtures/tianyancha"
URL = "https://tianyancha.test/mcp"
ENTITY_NAME = "北京颖泰嘉和生物科技股份有限公司"
USCC = "91110108777062155P"
COMPANY_ID = "635185367"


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


def fixture(name: str) -> dict[str, Any]:
    return json.loads((FIXTURES / name).read_text(encoding="utf-8"))


def recorded_response(name: str) -> dict[str, Any]:
    """The JSON-RPC body of a recorded fixture (fixtures wrap request/response/http_status)."""
    return fixture(name)["response"]


def init_response(session_id: str = "sess-1") -> httpx.Response:
    return httpx.Response(
        200,
        json={"jsonrpc": "2.0", "id": "init", "result": {}},
        headers={"Mcp-Session-Id": session_id},
    )


def notifications_response() -> httpx.Response:
    return httpx.Response(202)


def ledger(*, used: int = 0, quota: int = 200) -> QuotaLedger:
    today = datetime.now().astimezone().date()
    client = FakeRedis({quota_key("tianyancha_mcp", today): used}) if used else FakeRedis()
    return QuotaLedger(
        client=client,  # type: ignore[arg-type]
        persist=lambda _: None,
        quotas={"tianyancha_mcp": quota},
    )


def entity(**attrs: Any) -> EntityView:
    return EntityView(
        id=uuid.uuid4(),
        org_id=attrs.pop("org_id", None),
        kind="company",
        name=attrs.pop("name", ENTITY_NAME),
        uscc=attrs.pop("uscc", USCC),
        attrs=attrs,
    )


class RecordingBreaker:
    """Stands in for the pybreaker wrapper; records what the provider asked it to run."""

    def __init__(self) -> None:
        self.calls = 0
        self.failures: list[BaseException] = []

    def __call__(self, name: str, fn: Callable[[], httpx.Response]) -> httpx.Response:
        assert name == "tianyancha_mcp"
        self.calls += 1
        try:
            return fn()
        except BaseException as exc:
            self.failures.append(exc)
            raise


def provider(
    *,
    api_key: str = "test-key",
    url: str = URL,
    used: int = 0,
    quota: int = 200,
    calls: list[ProviderCallRecord] | None = None,
    rate_limiter: Callable[[str, float, int], bool] = lambda *_: True,
    breaker: Callable[[str, Callable[[], httpx.Response]], httpx.Response] | None = None,
) -> TianyanchaProvider:
    return TianyanchaProvider(
        api_key=api_key,
        url=url,
        ledger=ledger(used=used, quota=quota),
        call_sink=(calls if calls is not None else []).append,
        rate_limiter=rate_limiter,
        breaker=breaker,
    )


def bodies(route: respx.Route) -> list[dict[str, Any]]:
    return [json.loads(call.request.content) for call in route.calls]


@respx.mock
def test_ac1_registration_facts_from_recorded_responses() -> None:
    """AC1: search + registration fixtures produce the contract basic payload."""
    clear_entitlement_cache()
    route = respx.post(URL).mock(
        side_effect=[
            init_response(),
            notifications_response(),
            httpx.Response(200, json=recorded_response("real_search_companies.json")),
            httpx.Response(200, json=recorded_response("real_registration_info.json")),
        ]
    )

    result = provider().lookup(entity(), ["basic"])

    assert result.skipped == []
    assert len(result) == 1
    draft = result[0]
    assert draft.provider == "tianyancha_mcp"
    assert draft.fact_kind == "basic"
    payload = draft.payload
    assert payload["name"] == ENTITY_NAME
    assert payload["uscc"] == USCC
    assert payload["legal_rep"] == "陈伯阳"
    assert payload["status"] == "active"
    assert payload["status_text"] == "存续"
    assert payload["established_on"] == "2005-07-01"
    assert payload["registered_capital"] == {
        "value": "1225800000",
        "currency": "CNY",
        "unit_text": "万元",
        "raw_text": "122580万人民币",
    }

    sent = bodies(route)
    assert [body["method"] for body in sent[:2]] == ["initialize", "notifications/initialized"]
    assert sent[2]["params"]["name"] == "search_companies"
    call_tool = sent[3]["params"]
    assert call_tool["name"] == "call_tool"
    assert call_tool["arguments"]["tool_name"] == "get_company_registration_info"
    assert call_tool["arguments"]["company_id"] == COMPANY_ID
    assert call_tool["arguments"]["company_name"] == ENTITY_NAME
    assert route.calls[3].request.headers["mcp-session-id"] == "sess-1"
    assert route.calls[3].request.headers["authorization"] == "Bearer test-key"


@respx.mock
def test_ac2_vip_tool_is_plan_required_and_not_requested_twice() -> None:
    """AC2: a 403 entitlement answer becomes plan_required, is cached, and never trips the breaker."""
    clear_entitlement_cache()
    calls: list[ProviderCallRecord] = []
    breaker = RecordingBreaker()
    route = respx.post(URL).mock(
        side_effect=[
            init_response(),
            notifications_response(),
            httpx.Response(200, json=recorded_response("real_search_companies.json")),
            httpx.Response(403, json=recorded_response("real_shareholder_info_vip_required.json")),
        ]
    )
    subject = provider(calls=calls, breaker=breaker)

    first = subject.lookup(entity(), ["shareholder"])

    assert list(first) == []
    assert [(skip.provider, skip.reason) for skip in first.skipped] == [("tianyancha_mcp", "plan_required")]
    assert "requiredPlan=vip" in (first.skipped[0].detail or "")
    assert len(route.calls) == 4
    assert breaker.failures == []
    assert calls[-1].provider == "tianyancha_mcp"
    assert calls[-1].outcome == "ok"
    assert "plan_required" in (calls[-1].detail or "")

    # The entitlement is cached for this process: the tool is skipped without another request.
    second = subject.lookup(entity(), ["shareholder"])
    assert second.skipped[0].reason == "plan_required"
    assert "requiredPlan=vip" in (second.skipped[0].detail or "")
    assert len(route.calls) == 4


@respx.mock
def test_ac3_hosted_endpoint_without_key_sends_no_authorization_header() -> None:
    """AC3: a hosted endpoint URL is the credential, so no Authorization header is sent."""
    clear_entitlement_cache()
    hosted = "https://modelscope.example/mcp"
    route = respx.post(hosted).mock(
        side_effect=[
            init_response(),
            notifications_response(),
            httpx.Response(200, json=recorded_response("real_search_companies.json")),
            httpx.Response(200, json=recorded_response("real_registration_info.json")),
        ]
    )
    subject = provider(api_key="", url=hosted)

    assert subject.available() is True
    result = subject.lookup(entity(), ["basic"])

    assert len(result) == 1
    assert result[0].fact_kind == "basic"
    assert all("authorization" not in call.request.headers for call in route.calls)


@respx.mock
def test_official_endpoint_without_key_is_disabled() -> None:
    """A missing key on the official endpoint disables the layer without any HTTP call."""
    subject = provider(api_key="", url=TIANYANCHA_DEFAULT_URL)

    assert subject.available() is False
    result = subject.lookup(entity(), ["basic"])

    assert [(skip.provider, skip.reason) for skip in result.skipped] == [("tianyancha_mcp", "disabled")]
    assert len(respx.calls) == 0


@respx.mock
def test_quota_exhausted_skips_without_request() -> None:
    """Edge case: an exhausted daily quota skips the layer and the chain moves on."""
    calls: list[ProviderCallRecord] = []
    subject = provider(used=2, quota=2, calls=calls)

    result = subject.lookup(entity(), ["basic"])

    assert [(skip.provider, skip.reason) for skip in result.skipped] == [
        ("tianyancha_mcp", "quota_exhausted")
    ]
    assert [record.outcome for record in calls] == ["quota_exhausted"]
    assert len(respx.calls) == 0


@respx.mock
def test_rate_limited_skips_without_request() -> None:
    """Edge case: the per-minute limiter refuses the call."""
    subject = provider(rate_limiter=lambda *_: False)

    result = subject.lookup(entity(), ["basic"])

    assert [(skip.provider, skip.reason) for skip in result.skipped] == [("tianyancha_mcp", "rate_limited")]
    assert len(respx.calls) == 0


@respx.mock
def test_private_entity_is_not_looked_up() -> None:
    """Edge case: a private entity never leaves the platform boundary."""
    result = provider().lookup(entity(org_id=uuid.uuid4()), ["basic"])

    assert [(skip.provider, skip.reason) for skip in result.skipped] == [("tianyancha_mcp", "private_entity")]
    assert len(respx.calls) == 0


@respx.mock
def test_unsupported_fact_kind_is_not_applicable() -> None:
    """Only registration/shareholder/officer/UBO are served; other kinds are skipped."""
    result = provider().lookup(entity(), ["investment"])

    assert [(skip.provider, skip.reason) for skip in result.skipped] == [("tianyancha_mcp", "not_applicable")]
    assert len(respx.calls) == 0


@respx.mock
def test_search_by_uscc_reads_the_candidate_table() -> None:
    """search_companies anchors by name or USCC and exposes the candidate company_id."""
    clear_entitlement_cache()
    route = respx.post(URL).mock(
        side_effect=[
            init_response(),
            notifications_response(),
            httpx.Response(200, json=recorded_response("real_search_companies.json")),
        ]
    )

    found = provider().search(USCC, query_type="uscc")

    assert len(found) == 10
    assert found[0].company_id == COMPANY_ID
    assert found[0].uscc == USCC
    assert found[0].legal_rep == "陈伯阳"
    arguments = bodies(route)[2]["params"]["arguments"]
    assert arguments["query"] == USCC
    assert arguments["uscc"] == USCC


def test_default_chain_puts_tianyancha_before_the_m1_layers() -> None:
    """lookup.py chain order: cache (handled earlier) → tianyancha_mcp → qcc_mcp → …."""
    from nexus_registry.service.lookup import _default_chain

    chain = _default_chain("dev")

    assert [item.name for item in chain] == [
        "tianyancha_mcp",
        "qcc_mcp",
        "akshare",
        "gleif",
        "document",
        "fixture",
    ]
