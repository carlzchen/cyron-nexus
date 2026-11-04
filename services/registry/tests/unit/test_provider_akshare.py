"""AKShare (Eastmoney) provider tests (T52 AC3 + success=false / non-listed edge cases).

The fixture is the real 2025-H1 top-ten holder response for 贵州茅台 600519 recorded in
``tests/fixtures/akshare``; respx replays it without touching the network.
"""

from __future__ import annotations

import json
import uuid
from pathlib import Path
from typing import Any

import httpx
import pytest
import respx

from nexus_registry import service as _registry_service  # noqa: F401  # breaks providers <-> lookup cycle
from nexus_registry.providers import akshare as akshare_module
from nexus_registry.providers.akshare import (
    AKSHARE_API,
    AkshareProvider,
    stock_code_from_text,
)
from nexus_registry.providers.quota import ProviderCallRecord
from nexus_registry.service.store import validate_payload
from nexus_registry.service.types import EntityView

FIXTURES = Path(__file__).resolve().parents[1] / "fixtures" / "akshare"


def load_fixture() -> dict[str, Any]:
    return json.loads((FIXTURES / "real_top10_holders_600519_2025H1.json").read_text(encoding="utf-8"))


def entity(*, uscc: str | None = None, **attrs: Any) -> EntityView:
    return EntityView(
        id=uuid.uuid4(),
        org_id=None,
        kind="company",
        name=attrs.pop("name", "贵州茅台酒股份有限公司"),
        uscc=uscc,
        attrs=attrs,
    )


def provider(**kwargs: Any) -> AkshareProvider:
    return AkshareProvider(rate_limiter=lambda *_: True, **kwargs)


def holder_row(name: str, ratio: float, *, org: bool = True, rank: int = 1) -> dict[str, Any]:
    return {
        "SECUCODE": "600519.SH",
        "SECURITY_CODE": "600519",
        "SECURITY_NAME_ABBR": "贵州茅台",
        "HOLDER_NAME": name,
        "HOLDER_RANK": rank,
        "HOLD_NUM": 100,
        "FREE_HOLDNUM_RATIO": ratio,
        "IS_HOLDORG": "1" if org else "0",
    }


# -- AC3: real top-ten holder response ---------------------------------------------------


@respx.mock
def test_top10_holders_ratio_divided() -> None:
    body = load_fixture()
    respx.get(AKSHARE_API).mock(return_value=httpx.Response(200, json=body))
    calls: list[ProviderCallRecord] = []

    result = provider(call_sink=calls.append).lookup(
        entity(stock_code="600519.SH", end_date="2025-06-30"), ["shareholder"]
    )

    assert len(result) == 10
    assert all(draft.fact_kind == "shareholder" for draft in result)
    assert all(draft.provider == "akshare" for draft in result)
    first = result[0].payload["holders"][0]
    assert first["holder_name"] == "中国贵州茅台酒厂(集团)有限责任公司"
    assert first["holder_type"] == "company"
    assert first["ratio"]["value"] == "0.54068839795771"

    ratios = [draft.payload["holders"][0]["ratio"]["value"] for draft in result]
    assert ratios[1] == "0.05800535472996"
    assert all("E" not in value.upper() for value in ratios)
    for draft in result:
        validate_payload(draft.fact_kind, draft.payload)

    assert [record.outcome for record in calls] == ["ok"]
    assert len(respx.calls) == 1
    request = respx.calls[0].request
    assert request.url.params["reportName"] == "RPT_F10_EH_FREEHOLDERS"
    assert 'SECUCODE="600519.SH"' in request.url.params["filter"]
    assert "END_DATE='2025-06-30'" in request.url.params["filter"]


@pytest.mark.parametrize("raw", ["600519", "600519.SH", "sh600519", "SH600519"])
def test_stock_code_forms(raw: str) -> None:
    assert stock_code_from_text(raw) == "600519.SH"


# -- Edge cases -------------------------------------------------------------------------


@respx.mock
def test_non_listed_not_applicable(monkeypatch: pytest.MonkeyPatch) -> None:
    """HK/non-listed entities have no A-share code, so AKShare is not applicable."""
    monkeypatch.setattr(akshare_module, "_listed_index", dict)
    calls: list[ProviderCallRecord] = []
    result = provider(call_sink=calls.append).lookup(entity(uscc="91310000MA1FL0TX7X"), ["shareholder"])

    assert list(result) == []
    assert result.skipped[0].provider == "akshare"
    assert result.skipped[0].reason == "not_applicable"
    assert calls == []
    assert len(respx.calls) == 0


@respx.mock
def test_success_false_error() -> None:
    """A failed upstream call yields skipped(error) and no half-written facts."""
    calls: list[ProviderCallRecord] = []
    respx.get(AKSHARE_API).mock(
        return_value=httpx.Response(200, json={"success": False, "code": 500, "message": "upstream blocked"})
    )

    result = provider(call_sink=calls.append).lookup(entity(stock_code="600519.SH"), ["shareholder"])

    assert list(result) == []
    assert result.skipped[0].reason == "error"
    assert "upstream blocked" in (result.skipped[0].detail or "")
    assert [record.outcome for record in calls] == ["error"]


@respx.mock
def test_pagination_reads_all_pages() -> None:
    def page(rows: list[dict[str, Any]], pages: int) -> dict[str, Any]:
        return {"success": True, "code": 0, "result": {"pages": pages, "data": rows}}

    respx.get(AKSHARE_API, params={"pageNumber": "1"}).mock(
        return_value=httpx.Response(200, json=page([holder_row("甲", 10.0)], 2))
    )
    respx.get(AKSHARE_API, params={"pageNumber": "2"}).mock(
        return_value=httpx.Response(200, json=page([holder_row("乙", 5.0, org=False, rank=2)], 2))
    )

    result = provider().lookup(entity(stock_code="600519.SH"), ["shareholder"])

    assert len(result) == 2
    assert [draft.payload["holders"][0]["holder_name"] for draft in result] == ["甲", "乙"]
    assert result[1].payload["holders"][0]["holder_type"] == "natural_person"
    assert len(respx.calls) == 2


@respx.mock
def test_second_page_failure_writes_nothing() -> None:
    """success=false on any page invalidates the whole response (no partial facts)."""
    respx.get(AKSHARE_API, params={"pageNumber": "1"}).mock(
        return_value=httpx.Response(
            200,
            json={
                "success": True,
                "code": 0,
                "result": {"pages": 2, "data": [holder_row("甲", 10.0)]},
            },
        )
    )
    respx.get(AKSHARE_API, params={"pageNumber": "2"}).mock(
        return_value=httpx.Response(200, json={"success": False, "code": 500})
    )

    result = provider().lookup(entity(stock_code="600519.SH"), ["shareholder"])

    assert list(result) == []
    assert result.skipped[-1].reason == "error"
