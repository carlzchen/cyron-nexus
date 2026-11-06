"""Quick report: name resolution and deterministic checks (no network)."""

from __future__ import annotations

import httpx
import pytest

from nexus_agent.service import quick
from nexus_common.errors import NexusError


def _client(rows_by_query: dict[str, list[dict[str, str]]]) -> httpx.Client:
    def handler(request: httpx.Request) -> httpx.Response:
        rows = rows_by_query.get(request.url.params["input"], [])
        return httpx.Response(200, json={"QuotationCodeTable": {"Data": rows}})

    return httpx.Client(transport=httpx.MockTransport(handler))


def test_resolve_strips_company_suffix_and_skips_hk_lines() -> None:
    http = _client(
        {
            "宁德时代": [
                {"Code": "03750", "Name": "宁德时代", "SecurityTypeName": "港股", "MktNum": "116"},
                {"Code": "300750", "Name": "宁德时代", "SecurityTypeName": "深A", "MktNum": "0"},
            ]
        }
    )
    assert quick.resolve(http, "宁德时代股份有限公司") == ("SZ", "300750", "宁德时代")


def test_resolve_unknown_company_is_not_found() -> None:
    with pytest.raises(NexusError) as exc:
        quick.resolve(_client({}), "不存在的公司")
    assert exc.value.code == "ISSUER_NOT_FOUND"


def test_checks_flag_sanctions_insiders_platforms_and_control() -> None:
    company = {"short_name": "甲"}
    holders = [
        {"name": "控股集团", "ratio": "55.00%"},
        {"name": "张三", "ratio": "5.00%"},
        {"name": "某某投资合伙企业(有限合伙)", "ratio": "2.00%"},
    ]
    executives = [{"name": "张三", "position": "董事长"}]
    screened = {
        "matches": [
            {"name": "控股集团", "role": "前十大股东", "listed_name": "X", "datasets": "OFAC", "score": 100.0}
        ]
    }
    codes = [f["code"] for f in quick._checks(company, holders, [], executives, [], screened)]
    assert codes == ["Q-01", "Q-02", "Q-03", "Q-04", "Q-06"]
