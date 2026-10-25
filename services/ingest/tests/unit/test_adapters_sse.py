"""上交所采集器单测（T09 AC1、AC2、AC4、AC5 与边界条件）。所有 HTTP 用 respx 模拟。"""

from __future__ import annotations

import datetime as dt
import json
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
    """合成样本；见 tests/fixtures/README.md。"""
    return json.loads((FIXTURES / exchange / name).read_text(encoding="utf-8"))


@pytest.fixture
def http() -> Iterator[httpx.Client]:
    with httpx.Client() as client:
        yield client


@pytest.fixture
def collector(http: httpx.Client) -> SseCollector:
    return SseCollector(client=http)


# -- AC1：搜索项目并映射 board ----------------------------------------------------------


@respx.mock
def test_search_maps_issuer_candidate_page(collector: SseCollector) -> None:
    respx.get(SSE_API).mock(return_value=httpx.Response(200, json=load_json("sse", "search_page1.json")))

    page = collector.search("高凯", 1, 10)

    assert (page.page, page.size, page.total) == (1, 10, 2)
    assert [c.external_ref for c in page.items] == ["SH-2024-0012", "SH-2024-0031"]
    assert [c.name for c in page.items] == ["上海高凯科技股份有限公司", "高凯新材料（上海）股份有限公司"]
    assert [c.board.root for c in page.items] == ["star", "main"]
    assert [c.exchange.root for c in page.items] == ["sse", "sse"]

    first = page.items[0]
    assert first.audit_status == "已问询"
    assert first.sponsor == "中信证券股份有限公司"
    assert first.accepted_on == dt.date(2024, 3, 5)
    assert first.updated_on == dt.date(2024, 8, 12)

    second = page.items[1]
    assert second.audit_status == "上市委会议通过"
    assert second.sponsor is None
    assert second.accepted_on is None
    assert second.updated_on == dt.date(2024, 7, 30)


@respx.mock
def test_search_out_of_range_page_returns_empty_items(collector: SseCollector) -> None:
    respx.get(SSE_API).mock(return_value=httpx.Response(200, json=load_json("sse", "search_page_empty.json")))

    page = collector.search("高凯", 5, 10)

    assert page.items == []
    assert (page.page, page.size, page.total) == (5, 10, 2)


@respx.mock
def test_search_missing_field_raises_upstream_unavailable(collector: SseCollector) -> None:
    respx.get(SSE_API).mock(
        return_value=httpx.Response(200, json=load_json("sse", "search_missing_name.json"))
    )

    with pytest.raises(NexusError) as excinfo:
        collector.search("高凯", 1, 10)

    assert excinfo.value.code == "UPSTREAM_UNAVAILABLE"
    assert "companyFullName" in excinfo.value.detail


@respx.mock
def test_get_issuer_returns_candidate(collector: SseCollector) -> None:
    respx.get(SSE_API).mock(return_value=httpx.Response(200, json=load_json("sse", "search_page1.json")))

    candidate = collector.get_issuer("SH-2024-0031")

    assert candidate.external_ref == "SH-2024-0031"
    assert candidate.name == "高凯新材料（上海）股份有限公司"
    assert candidate.board.root == "main"


@respx.mock
def test_get_issuer_unknown_ref_raises_issuer_not_found(collector: SseCollector) -> None:
    respx.get(SSE_API).mock(return_value=httpx.Response(200, json=load_json("sse", "search_page_empty.json")))

    with pytest.raises(NexusError) as excinfo:
        collector.get_issuer("SH-9999-0000")

    assert excinfo.value.code == "ISSUER_NOT_FOUND"


# -- AC2：文件类型与问询轮次 ------------------------------------------------------------


@respx.mock
def test_list_files_maps_doc_types_and_inquiry_rounds(collector: SseCollector) -> None:
    respx.get(SSE_API).mock(return_value=httpx.Response(200, json=load_json("sse", "files.json")))

    files = collector.list_files("SH-2024-0012")

    # I0011 → 申报稿、I0012 → 上会稿、I0020 → 问询函、I0021 → 问询回复；按 doc_type 排序。
    assert [f.doc_type for f in files] == [
        "prospectus_filing",
        "prospectus_filing",
        "prospectus_hearing",
        "inquiry_letter",
        "inquiry_response",
        "inquiry_response",
        "inquiry_response",
    ]
    # 第一轮回复 → 1、第二轮回复 → 2、审核中心意见落实函 → 无轮次（None）。
    assert [f.inquiry_round for f in files] == [None, None, None, 1, 1, 2, None]
    assert files[2].url == f"{SSE_STATIC}/stockinfo/announcement/c/new/2024-05-20/9f0b2.pdf"
    assert files[3].published_at == dt.date(2024, 4, 8)
    assert "落实函" in files[-1].title


@respx.mock
def test_same_file_with_two_version_dates_is_kept_twice(collector: SseCollector) -> None:
    respx.get(SSE_API).mock(return_value=httpx.Response(200, json=load_json("sse", "files.json")))

    filings = [f for f in collector.list_files("SH-2024-0012") if f.doc_type == "prospectus_filing"]

    assert len(filings) == 2
    assert filings[0].title == filings[1].title
    assert [f.published_at for f in filings] == [dt.date(2024, 3, 12), dt.date(2024, 3, 28)]
    assert filings[0].url != filings[1].url


@respx.mock
def test_list_files_missing_field_raises_upstream_unavailable(collector: SseCollector) -> None:
    respx.get(SSE_API).mock(
        return_value=httpx.Response(200, json=load_json("sse", "files_missing_path.json"))
    )

    with pytest.raises(NexusError) as excinfo:
        collector.list_files("SH-2024-0012")

    assert excinfo.value.code == "UPSTREAM_UNAVAILABLE"
    assert "filePath" in excinfo.value.detail


# -- AC4：每个请求都带 Referer -----------------------------------------------------------


@respx.mock
def test_every_request_carries_referer(collector: SseCollector) -> None:
    seen: list[httpx.Request] = []

    def handle(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        if request.url.host == "static.sse.com.cn":
            return httpx.Response(200, content=b"%PDF-1.7 synthetic")
        if request.url.params.get("sqlId") == "GP_COMMON_FILE_SEARCH":
            return httpx.Response(200, json=load_json("sse", "files.json"))
        return httpx.Response(200, json=load_json("sse", "search_page1.json"))

    respx.get(url__regex=r"https://query\.sse\.com\.cn/commonSoaQuery\.do").mock(side_effect=handle)
    respx.get(url__regex=r"https://static\.sse\.com\.cn/.*").mock(side_effect=handle)

    collector.search("高凯", 1, 10)
    collector.get_issuer("SH-2024-0012")
    files = collector.list_files("SH-2024-0012")
    payload = collector.download(files[0])

    assert len(seen) == 4
    assert {request.headers.get("Referer") for request in seen} == {SSE_REFERER}
    assert payload == b"%PDF-1.7 synthetic"


# -- 其他协议行为 ------------------------------------------------------------------------


@respx.mock
def test_upstream_5xx_is_retryable(collector: SseCollector) -> None:
    respx.get(SSE_API).mock(return_value=httpx.Response(503))

    with pytest.raises(TransientError):
        collector.search("高凯", 1, 10)


def test_get_collector_returns_sse_adapter() -> None:
    assert isinstance(get_collector("sse"), SseCollector)


@pytest.mark.parametrize("exchange", ["hkex", "bse"])
def test_get_collector_not_implemented_for_bse_and_hkex(exchange: str) -> None:
    """AC5：M1 未实现的交易所 → NexusError NOT_IMPLEMENTED。"""
    with pytest.raises(NexusError) as excinfo:
        get_collector(exchange)

    assert excinfo.value.code == "NOT_IMPLEMENTED"


def test_get_collector_rejects_unknown_exchange() -> None:
    with pytest.raises(NexusError) as excinfo:
        get_collector("nyse")

    assert excinfo.value.code == "VALIDATION_ERROR"
