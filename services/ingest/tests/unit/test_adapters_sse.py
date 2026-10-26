"""上交所采集器单测（T29 AC1、AC2 与边界条件）。

所有 HTTP 用 respx 模拟，响应体直接使用最终审查录制的 ``fixtures/sse/real_*.json``；
负例在测试里从真实样本深拷贝后删改字段构造（录制文件本身不修改）。
"""

from __future__ import annotations

import copy
import datetime as dt
import json
import re
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import httpx
import pytest
import respx

from nexus_common.errors import NexusError, TransientError
from nexus_ingest.adapters import SseCollector, get_collector
from nexus_ingest.adapters.sse import SSE_API, SSE_REFERER, SSE_STATIC

FIXTURES = Path(__file__).resolve().parents[1] / "fixtures"


def load_json(exchange: str, name: str) -> Any:
    """真实录制样本；见 tests/fixtures/README.md。"""
    return json.loads((FIXTURES / exchange / name).read_text(encoding="utf-8"))


def search_row(**changes: Any) -> dict[str, Any]:
    """One real search row with deliberate edits (negative cases)."""
    payload = copy.deepcopy(load_json("sse", "real_search_moore.json"))
    row = payload["pageHelp"]["data"][0]
    for key, value in changes.items():
        if value is _DELETE:
            row.pop(key, None)
        else:
            row[key] = value
    return payload


def file_row(index: int, **changes: Any) -> dict[str, Any]:
    payload = copy.deepcopy(load_json("sse", "real_files_2098.json"))
    row = payload["pageHelp"]["data"][index]
    for key, value in changes.items():
        if value is _DELETE:
            row.pop(key, None)
        else:
            row[key] = value
    return payload


class _Delete:
    pass


_DELETE = _Delete()


@pytest.fixture
def http() -> Iterator[httpx.Client]:
    with httpx.Client() as client:
        yield client


@pytest.fixture
def collector(http: httpx.Client) -> SseCollector:
    return SseCollector(client=http)


# -- AC1：搜索项目（真实参数名 stockAuditName） ----------------------------------------


@respx.mock
def test_search_maps_real_sse_row(collector: SseCollector) -> None:
    route = respx.get(SSE_API).mock(
        return_value=httpx.Response(200, json=load_json("sse", "real_search_moore.json"))
    )

    page = collector.search("摩尔线程", 1, 20)

    assert (page.page, page.size, page.total) == (1, 20, 1)
    assert len(page.items) == 1
    candidate = page.items[0]
    assert candidate.external_ref == "2098"
    assert candidate.name.startswith("摩尔线程")
    assert candidate.name == "摩尔线程智能科技（北京）股份有限公司"
    assert candidate.board.root == "star"
    assert candidate.exchange.root == "sse"
    assert candidate.audit_status == "注册生效"
    assert candidate.sponsor == "中信证券股份有限公司"
    assert candidate.accepted_on == dt.date(2025, 6, 30)
    assert candidate.updated_on == dt.date(2025, 11, 8)

    request = route.calls.last.request
    assert request.url.params["stockAuditName"] == "摩尔线程"
    assert "companyFullName" not in request.url.params


@respx.mock
def test_search_out_of_range_page_returns_empty_items(collector: SseCollector) -> None:
    payload = copy.deepcopy(load_json("sse", "real_search_moore.json"))
    payload["pageHelp"]["data"] = []
    respx.get(SSE_API).mock(return_value=httpx.Response(200, json=payload))

    page = collector.search("摩尔线程", 5, 10)

    assert page.items == []
    assert (page.page, page.size, page.total) == (5, 10, 1)


@respx.mock
def test_search_missing_stock_audit_name_raises_upstream_unavailable(
    collector: SseCollector,
) -> None:
    payload = search_row(stockAuditName=_DELETE)
    respx.get(SSE_API).mock(return_value=httpx.Response(200, json=payload))

    with pytest.raises(NexusError) as excinfo:
        collector.search("摩尔线程", 1, 10)

    assert excinfo.value.code == "UPSTREAM_UNAVAILABLE"
    assert "stockAuditName" in excinfo.value.detail


@respx.mock
def test_unknown_issue_market_type_is_upstream_unavailable(collector: SseCollector) -> None:
    payload = search_row(issueMarketType=2)
    respx.get(SSE_API).mock(return_value=httpx.Response(200, json=payload))

    with pytest.raises(NexusError) as excinfo:
        collector.search("摩尔线程", 1, 10)

    assert excinfo.value.code == "UPSTREAM_UNAVAILABLE"
    assert "issueMarketType" in excinfo.value.detail


@respx.mock
def test_unknown_curr_status_number_is_kept_as_text(collector: SseCollector) -> None:
    payload = search_row(currStatus=99)
    respx.get(SSE_API).mock(return_value=httpx.Response(200, json=payload))

    page = collector.search("摩尔线程", 1, 10)

    assert page.items[0].audit_status == "99"


@respx.mock
def test_get_issuer_uses_stock_audit_num(collector: SseCollector) -> None:
    route = respx.get(SSE_API).mock(
        return_value=httpx.Response(200, json=load_json("sse", "real_by_ref_2098.json"))
    )

    candidate = collector.get_issuer("2098")

    assert candidate.external_ref == "2098"
    assert candidate.name == "摩尔线程智能科技（北京）股份有限公司"
    assert candidate.board.root == "star"
    assert route.calls.last.request.url.params["stockAuditNum"] == "2098"


@respx.mock
def test_get_issuer_unknown_ref_raises_issuer_not_found(collector: SseCollector) -> None:
    payload = copy.deepcopy(load_json("sse", "real_search_moore.json"))
    payload["pageHelp"]["data"] = []
    respx.get(SSE_API).mock(return_value=httpx.Response(200, json=payload))

    with pytest.raises(NexusError) as excinfo:
        collector.get_issuer("9999")

    assert excinfo.value.code == "ISSUER_NOT_FOUND"


# -- AC2：文件列表（fileTitle / fileUpdTime / /stock 前缀） ------------------------------


@respx.mock
def test_list_files_maps_real_sse_rows(collector: SseCollector) -> None:
    respx.get(SSE_API).mock(return_value=httpx.Response(200, json=load_json("sse", "real_files_2098.json")))

    files = collector.list_files("2098")

    assert len(files) == 26
    assert all(f.url.startswith("https://static.sse.com.cn/stock/disclosure/") for f in files)

    registration = [f for f in files if f.doc_type == "prospectus_registration"]
    assert registration
    # title 取 fileTitle（不是物理文件名 fileName），doc_type 只按标题判断。
    assert all(f.title.endswith("招股说明书（注册稿）") for f in registration)
    assert all(".pdf" not in f.title for f in registration)

    responses = [f for f in files if f.doc_type == "inquiry_response"]
    # 这两行的 fileType 是空字符串，仍然必须按标题识别成问询回复。
    assert len(responses) == 2
    assert {f.inquiry_round for f in responses} == {1, 2}
    assert any("第二轮" in f.title for f in responses)

    latest = max(registration, key=lambda f: f.published_at or dt.date.min)
    assert latest.title == ("摩尔线程智能科技（北京）股份有限公司科创板首次公开发行股票招股说明书（注册稿）")
    assert latest.url == (
        "https://static.sse.com.cn/stock/disclosure/announcement/c/202510/002098_20251030_2DKD.pdf"
    )
    assert latest.published_at == dt.date(2025, 10, 30)


@respx.mock
def test_list_files_missing_path_raises_upstream_unavailable(collector: SseCollector) -> None:
    payload = file_row(0, filePath=_DELETE)
    respx.get(SSE_API).mock(return_value=httpx.Response(200, json=payload))

    with pytest.raises(NexusError) as excinfo:
        collector.list_files("2098")

    assert excinfo.value.code == "UPSTREAM_UNAVAILABLE"
    assert "filePath" in excinfo.value.detail


# -- 请求头与传输错误 -------------------------------------------------------------------


@respx.mock
def test_every_request_carries_referer(collector: SseCollector) -> None:
    seen: list[httpx.Request] = []

    def handle(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        if request.url.host == "static.sse.com.cn":
            return httpx.Response(200, content=b"%PDF-1.7 recorded sample")
        if request.url.params.get("sqlId") == "GP_COMMON_FILE_SEARCH":
            return httpx.Response(200, json=load_json("sse", "real_files_2098.json"))
        if request.url.params.get("stockAuditNum"):
            return httpx.Response(200, json=load_json("sse", "real_by_ref_2098.json"))
        return httpx.Response(200, json=load_json("sse", "real_search_moore.json"))

    respx.get(url__regex=r"https://query\.sse\.com\.cn/commonSoaQuery\.do").mock(side_effect=handle)
    respx.get(url__regex=re.escape(SSE_STATIC) + r"/.*").mock(side_effect=handle)

    collector.search("摩尔线程", 1, 20)
    collector.get_issuer("2098")
    files = collector.list_files("2098")
    payload = collector.download(files[0])

    assert len(seen) == 4
    assert {request.headers.get("Referer") for request in seen} == {SSE_REFERER}
    assert payload == b"%PDF-1.7 recorded sample"


@respx.mock
def test_upstream_5xx_is_retryable(collector: SseCollector) -> None:
    respx.get(SSE_API).mock(return_value=httpx.Response(503))

    with pytest.raises(TransientError):
        collector.search("摩尔线程", 1, 10)


def test_get_collector_returns_sse_adapter() -> None:
    assert isinstance(get_collector("sse"), SseCollector)


def test_get_collector_returns_bse_and_hkex_adapters() -> None:
    """Both M2/M3 collectors are enabled now that contracts/internal.yaml supports them."""
    from nexus_ingest.adapters import BseCollector, HkexCollector

    assert isinstance(get_collector("bse"), BseCollector)
    assert isinstance(get_collector("hkex"), HkexCollector)


def test_get_collector_rejects_unknown_exchange() -> None:
    with pytest.raises(NexusError) as excinfo:
        get_collector("nyse")

    assert excinfo.value.code == "VALIDATION_ERROR"
