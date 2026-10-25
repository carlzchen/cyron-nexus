"""深交所采集器单测（T09 AC3、AC4 与边界条件）。所有 HTTP 用 respx 模拟。"""

from __future__ import annotations

import datetime as dt
import json
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import httpx
import pytest
import respx

from nexus_common.errors import NexusError
from nexus_ingest.adapters import SzseCollector, get_collector
from nexus_ingest.adapters.szse import SZSE_API, SZSE_REFERER, SZSE_REQUESTED_WITH, SZSE_STATIC

FIXTURES = Path(__file__).resolve().parents[1] / "fixtures"


def load_json(exchange: str, name: str) -> Any:
    """合成样本；见 tests/fixtures/README.md。"""
    return json.loads((FIXTURES / exchange / name).read_text(encoding="utf-8"))


@pytest.fixture
def http() -> Iterator[httpx.Client]:
    with httpx.Client() as client:
        yield client


@pytest.fixture
def collector(http: httpx.Client) -> SzseCollector:
    return SzseCollector(client=http)


# -- AC3：enquiryResponseAttachment 按轮次排序 -------------------------------------------


@respx.mock
def test_list_files_orders_inquiry_responses_by_round(collector: SzseCollector) -> None:
    respx.get(f"{SZSE_API}/details").mock(
        return_value=httpx.Response(200, json=load_json("szse", "details.json"))
    )

    files = collector.list_files("SZ-2024-0007")

    # 整体按 doc_type 排序：招股书 → 问询函 → 问询回复。
    assert [f.doc_type for f in files] == [
        "prospectus_filing",
        "prospectus_hearing",
        "prospectus_registration",
        "inquiry_letter",
        "inquiry_letter",
        "inquiry_response",
        "inquiry_response",
        "inquiry_response",
    ]

    # 样本里回复是二轮、一轮、落实函的乱序；输出必须按轮次 1 → 2 → 无轮次。
    responses = [f for f in files if f.doc_type == "inquiry_response"]
    assert [f.inquiry_round for f in responses] == [1, 2, None]
    assert [f.published_at for f in responses] == [
        dt.date(2024, 5, 20),
        dt.date(2024, 8, 2),
        dt.date(2024, 9, 20),
    ]
    assert "第一轮" in responses[0].title
    assert "第二轮" in responses[1].title
    assert "落实函" in responses[2].title
    assert responses[0].url == f"{SZSE_STATIC}/ipo/2024/0007/0201.pdf"

    letters = [f for f in files if f.doc_type == "inquiry_letter"]
    assert [f.inquiry_round for f in letters] == [1, 2]

    prospectuses = [f for f in files if f.doc_type.startswith("prospectus_")]
    assert [f.doc_type for f in prospectuses] == [
        "prospectus_filing",
        "prospectus_hearing",
        "prospectus_registration",
    ]


@respx.mock
def test_search_maps_issuer_candidates(collector: SzseCollector) -> None:
    respx.get(f"{SZSE_API}/query").mock(
        return_value=httpx.Response(200, json=load_json("szse", "search_page1.json"))
    )

    page = collector.search("高凯", 1, 20)

    assert (page.page, page.size, page.total) == (1, 20, 2)
    assert [c.external_ref for c in page.items] == ["SZ-2024-0007", "SZ-2023-0102"]
    assert [c.board.root for c in page.items] == ["chinext", "main"]
    assert [c.exchange.root for c in page.items] == ["szse", "szse"]
    assert page.items[0].name == "深圳高凯精密科技股份有限公司"
    assert page.items[0].audit_status == "已问询"
    assert page.items[0].accepted_on == dt.date(2024, 3, 1)
    assert page.items[1].sponsor is None
    assert page.items[1].accepted_on is None


@respx.mock
def test_get_issuer_returns_candidate(collector: SzseCollector) -> None:
    respx.get(f"{SZSE_API}/details").mock(
        return_value=httpx.Response(200, json=load_json("szse", "details.json"))
    )

    candidate = collector.get_issuer("SZ-2024-0007")

    assert candidate.external_ref == "SZ-2024-0007"
    assert candidate.name == "深圳高凯精密科技股份有限公司"
    assert candidate.board.root == "chinext"
    assert candidate.audit_status == "已问询"
    assert candidate.sponsor == "华泰联合证券有限责任公司"
    assert candidate.accepted_on == dt.date(2024, 3, 1)
    assert candidate.updated_on == dt.date(2024, 9, 21)


@respx.mock
def test_get_issuer_unknown_ref_raises_issuer_not_found(collector: SzseCollector) -> None:
    respx.get(f"{SZSE_API}/details").mock(return_value=httpx.Response(200, json={"data": None}))

    with pytest.raises(NexusError) as excinfo:
        collector.get_issuer("SZ-9999-9999")

    assert excinfo.value.code == "ISSUER_NOT_FOUND"


@respx.mock
def test_get_issuer_missing_field_raises_upstream_unavailable(collector: SzseCollector) -> None:
    respx.get(f"{SZSE_API}/details").mock(
        return_value=httpx.Response(200, json=load_json("szse", "details_missing_audit_status.json"))
    )

    with pytest.raises(NexusError) as excinfo:
        collector.get_issuer("SZ-2024-0007")

    assert excinfo.value.code == "UPSTREAM_UNAVAILABLE"
    assert "auditst" in excinfo.value.detail


# -- AC4：每个请求带 Referer，且带 X-Requested-With ---------------------------------------


@respx.mock
def test_every_request_carries_referer_and_requested_with(collector: SzseCollector) -> None:
    seen: list[httpx.Request] = []

    def handle(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        if request.url.host == "reportdocs.static.szse.cn":
            return httpx.Response(200, content=b"%PDF-1.7 synthetic")
        if request.url.path.endswith("/details"):
            return httpx.Response(200, json=load_json("szse", "details.json"))
        return httpx.Response(200, json=load_json("szse", "search_page1.json"))

    respx.get(url__regex=r"https://www\.szse\.cn/api/ras/projectrends/.*").mock(side_effect=handle)
    respx.get(url__regex=r"https://reportdocs\.static\.szse\.cn/.*").mock(side_effect=handle)

    collector.search("高凯", 1, 20)
    collector.get_issuer("SZ-2024-0007")
    files = collector.list_files("SZ-2024-0007")
    payload = collector.download(files[0])

    assert len(seen) == 4
    assert {request.headers.get("Referer") for request in seen} == {SZSE_REFERER}
    assert {request.headers.get("X-Requested-With") for request in seen} == {SZSE_REQUESTED_WITH}
    assert payload == b"%PDF-1.7 synthetic"


def test_get_collector_returns_szse_adapter() -> None:
    assert isinstance(get_collector("szse"), SzseCollector)
