"""深交所采集器单测（T29 AC3、AC4 与边界条件）。

所有 HTTP 用 respx 模拟，响应体直接使用最终审查录制的 ``fixtures/szse/real_*.json``；
负例在测试里从真实样本深拷贝后删改字段构造（录制文件本身不修改）。
"""

from __future__ import annotations

import copy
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
from nexus_ingest.adapters.szse import SZSE_API, SZSE_REFERER, SZSE_REQUESTED_WITH

FIXTURES = Path(__file__).resolve().parents[1] / "fixtures"


def load_json(exchange: str, name: str) -> Any:
    """真实录制样本；见 tests/fixtures/README.md。"""
    return json.loads((FIXTURES / exchange / name).read_text(encoding="utf-8"))


class _Delete:
    pass


_DELETE = _Delete()


def search_payload(**changes: Any) -> dict[str, Any]:
    payload = copy.deepcopy(load_json("szse", "real_search_page1.json"))
    row = payload["data"][0]
    for key, value in changes.items():
        if value is _DELETE:
            row.pop(key, None)
        else:
            row[key] = value
    return payload


@pytest.fixture
def http() -> Iterator[httpx.Client]:
    with httpx.Client() as client:
        yield client


@pytest.fixture
def collector(http: httpx.Client) -> SzseCollector:
    return SzseCollector(client=http)


# -- AC3：搜索项目（keywords / pageIndex 从 0 开始 / totalSize） -------------------------


@respx.mock
def test_search_maps_real_szse_rows(collector: SzseCollector) -> None:
    route = respx.get(f"{SZSE_API}/query").mock(
        return_value=httpx.Response(200, json=load_json("szse", "real_search_page1.json"))
    )

    page = collector.search("微容", 1, 5)

    assert (page.page, page.size, page.total) == (1, 5, 1461)
    assert len(page.items) == 5
    first = page.items[0]
    assert first.external_ref == "1004348"
    assert first.name == "广东微容电子科技股份有限公司"
    assert first.board.root == "chinext"
    assert first.exchange.root == "szse"
    assert first.audit_status == "已问询"
    assert first.sponsor == "华泰联合证券有限责任公司"
    assert first.accepted_on == dt.date(2026, 4, 28)
    assert first.updated_on == dt.date(2026, 10, 22)

    request = route.calls.last.request
    assert request.url.params["keywords"] == "微容"
    assert "keyword" not in request.url.params
    assert request.url.params["pageIndex"] == "0"
    assert request.url.params["pageSize"] == "5"


@respx.mock
def test_search_second_page_uses_zero_based_page_index(collector: SzseCollector) -> None:
    route = respx.get(f"{SZSE_API}/query").mock(
        return_value=httpx.Response(200, json=load_json("szse", "real_search_page1.json"))
    )

    collector.search("微容", 2, 5)

    assert route.calls.last.request.url.params["pageIndex"] == "1"


@respx.mock
def test_unknown_board_code_is_upstream_unavailable(collector: SzseCollector) -> None:
    respx.get(f"{SZSE_API}/query").mock(return_value=httpx.Response(200, json=search_payload(boardCode="99")))

    with pytest.raises(NexusError) as excinfo:
        collector.search("微容", 1, 5)

    assert excinfo.value.code == "UPSTREAM_UNAVAILABLE"
    assert "boardCode" in excinfo.value.detail


@respx.mock
def test_search_missing_company_name_raises_upstream_unavailable(collector: SzseCollector) -> None:
    respx.get(f"{SZSE_API}/query").mock(return_value=httpx.Response(200, json=search_payload(cmpnm=_DELETE)))

    with pytest.raises(NexusError) as excinfo:
        collector.search("微容", 1, 5)

    assert excinfo.value.code == "UPSTREAM_UNAVAILABLE"
    assert "cmpnm" in excinfo.value.detail


# -- AC4：文件列表（disclosureMaterials / 问询回复 / 其他 Attachment） -------------------


@respx.mock
def test_list_files_maps_real_szse_details(collector: SzseCollector) -> None:
    respx.get(f"{SZSE_API}/details").mock(
        return_value=httpx.Response(200, json=load_json("szse", "real_details_1004348.json"))
    )

    files = collector.list_files("1004348")

    assert files
    assert all(f.url.startswith("https://reportdocs.static.szse.cn/UpFiles/") for f in files)
    assert all(".pdf" not in f.title for f in files)

    prospectuses = [f for f in files if f.doc_type == "prospectus_filing"]
    assert prospectuses
    assert {f.title for f in prospectuses} == {"1-1 招股说明书"}

    responses = [f for f in files if f.doc_type == "inquiry_response"]
    assert len(responses) == 3
    assert [f.inquiry_round for f in responses] == [2, None, None]
    assert "第二轮" in responses[0].title
    assert any("落实函" in f.title for f in responses)
    assert responses[0].url == (
        "https://reportdocs.static.szse.cn/UpFiles/rasinfodisc1/202609/"
        "RAS_202609_2816302EAB57EB570F4E5E8A1F6EF1874EC9E1.pdf"
    )
    assert responses[0].published_at == dt.date(2026, 9, 28)

    # 其余 *Attachment 分组按标题分类：审议会议公告 → announcement。
    announcements = [f for f in files if f.doc_type == "announcement"]
    assert len(announcements) == 1
    assert announcements[0].title == "深圳证券交易所上市审核委员会2026年第59次审议会议公告"
    assert announcements[0].published_at == dt.date(2026, 10, 22)


@respx.mock
def test_list_files_missing_path_raises_upstream_unavailable(collector: SzseCollector) -> None:
    payload = copy.deepcopy(load_json("szse", "real_details_1004348.json"))
    payload["data"]["disclosureMaterials"][0].pop("dfpth")
    respx.get(f"{SZSE_API}/details").mock(return_value=httpx.Response(200, json=payload))

    with pytest.raises(NexusError) as excinfo:
        collector.list_files("1004348")

    assert excinfo.value.code == "UPSTREAM_UNAVAILABLE"
    assert "dfpth" in excinfo.value.detail


@respx.mock
def test_get_issuer_reads_details(collector: SzseCollector) -> None:
    respx.get(f"{SZSE_API}/details").mock(
        return_value=httpx.Response(200, json=load_json("szse", "real_details_1004348.json"))
    )

    candidate = collector.get_issuer("1004348")

    assert candidate.external_ref == "1004348"
    assert candidate.name == "广东微容电子科技股份有限公司"
    assert candidate.board.root == "chinext"
    assert candidate.audit_status == "已问询"
    assert candidate.sponsor == "华泰联合证券有限责任公司"
    assert candidate.accepted_on == dt.date(2026, 4, 28)
    assert candidate.updated_on == dt.date(2026, 10, 22)


@respx.mock
def test_get_issuer_unknown_ref_raises_issuer_not_found(collector: SzseCollector) -> None:
    respx.get(f"{SZSE_API}/details").mock(return_value=httpx.Response(200, json={"data": None}))

    with pytest.raises(NexusError) as excinfo:
        collector.get_issuer("9999999")

    assert excinfo.value.code == "ISSUER_NOT_FOUND"


# -- 请求头 -----------------------------------------------------------------------------


@respx.mock
def test_every_request_carries_referer_and_requested_with(collector: SzseCollector) -> None:
    seen: list[httpx.Request] = []

    def handle(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        if request.url.host == "reportdocs.static.szse.cn":
            return httpx.Response(200, content=b"%PDF-1.7 recorded sample")
        if request.url.path.endswith("/details"):
            return httpx.Response(200, json=load_json("szse", "real_details_1004348.json"))
        return httpx.Response(200, json=load_json("szse", "real_search_page1.json"))

    respx.get(url__regex=r"https://www\.szse\.cn/api/ras/projectrends/.*").mock(side_effect=handle)
    respx.get(url__regex=r"https://reportdocs\.static\.szse\.cn/.*").mock(side_effect=handle)

    collector.search("微容", 1, 5)
    collector.get_issuer("1004348")
    files = collector.list_files("1004348")
    payload = collector.download(files[0])

    assert len(seen) == 4
    assert {request.headers.get("Referer") for request in seen} == {SZSE_REFERER}
    assert {request.headers.get("X-Requested-With") for request in seen} == {SZSE_REQUESTED_WITH}
    assert payload == b"%PDF-1.7 recorded sample"


def test_get_collector_returns_szse_adapter() -> None:
    assert isinstance(get_collector("szse"), SzseCollector)
