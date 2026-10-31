"""北交所采集器单测（T36 AC1–AC4 与边界条件）。

所有 HTTP 用 respx 模拟，响应体直接使用最终审查录制的 ``fixtures/bse/real_*.json``；
负例在测试里从真实样本深拷贝后删改字段构造（录制文件本身不修改）。真实响应包在
JSONP 外衣 ``null(...)`` 里；录制文件已剥掉外衣，测试里显式包回去，另有一个裸 JSON 用例。
"""

from __future__ import annotations

import copy
import datetime as dt
import json
import urllib.parse
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import httpx
import pytest
import respx

from nexus_common.config import get_settings
from nexus_common.errors import NexusError, TransientError
from nexus_ingest.adapters import BseCollector, RemoteFile, get_collector
from nexus_ingest.adapters.bse import (
    BSE_DETAIL_URL,
    BSE_REFERER,
    BSE_REQUESTED_WITH,
    BSE_SEARCH_URL,
)

FIXTURES = Path(__file__).resolve().parents[1] / "fixtures"


def load_json(exchange: str, name: str) -> Any:
    """真实录制样本；见 tests/fixtures/README.md。"""
    return json.loads((FIXTURES / exchange / name).read_text(encoding="utf-8"))


def jsonp(payload: Any) -> str:
    """Re-wrap the recorded body the way www.bse.cn actually returns it."""
    return "null(" + json.dumps(payload, ensure_ascii=False) + ")"


def form_body(request: httpx.Request) -> dict[str, list[str]]:
    return urllib.parse.parse_qs(request.content.decode("utf-8"))


@pytest.fixture
def http() -> Iterator[httpx.Client]:
    with httpx.Client() as client:
        yield client


@pytest.fixture
def collector(http: httpx.Client) -> BseCollector:
    return BseCollector(client=http)


def detail_payload(**changes: Any) -> list[Any]:
    """One real detail response with deliberate edits (negative cases)."""
    payload = copy.deepcopy(load_json("bse", "real_files_477.json"))
    for key, value in changes.items():
        payload[0][key] = value
    return payload


# -- AC1：项目列表（keyword / 0 起的 page / JSONP 外衣） ---------------------------------


@respx.mock
def test_search_from_recorded_response(collector: BseCollector) -> None:
    route = respx.post(BSE_SEARCH_URL).mock(
        return_value=httpx.Response(200, text=jsonp(load_json("bse", "real_search_wanda.json")))
    )

    page = collector.search("万达", 1, 5)

    assert (page.page, page.size, page.total) == (1, 5, 1)
    assert len(page.items) == 1
    candidate = page.items[0]
    assert candidate.name == "江苏万达特种轴承股份有限公司"
    assert candidate.external_ref == "GF2023110003"
    assert candidate.board.root == "bse"
    assert candidate.exchange.root == "bse"
    assert candidate.audit_status
    assert candidate.sponsor == "中信建投证券股份有限公司"
    assert candidate.accepted_on == dt.date(2023, 11, 6)
    assert candidate.updated_on == dt.date(2024, 5, 14)

    body = form_body(route.calls.last.request)
    assert body == {"page": ["0"], "pageSize": ["5"], "keyword": ["万达"]}


@respx.mock
def test_search_accepts_bare_json(collector: BseCollector) -> None:
    """A bare JSON body (not JSONP) must still work; recorded fixtures are stored bare."""
    respx.post(BSE_SEARCH_URL).mock(
        return_value=httpx.Response(200, json=load_json("bse", "real_search_wanda.json"))
    )

    page = collector.search("万达", 1, 5)

    assert len(page.items) == 1
    assert page.items[0].external_ref == "GF2023110003"


@respx.mock
def test_search_second_page_uses_zero_based_page(collector: BseCollector) -> None:
    route = respx.post(BSE_SEARCH_URL).mock(
        return_value=httpx.Response(200, json=load_json("bse", "real_search_wanda.json"))
    )

    collector.search("万达", 3, 10)

    body = form_body(route.calls.last.request)
    assert body["page"] == ["2"]
    assert body["pageSize"] == ["10"]


@respx.mock
def test_search_empty_page_returns_empty_items(collector: BseCollector) -> None:
    payload = copy.deepcopy(load_json("bse", "real_search_wanda.json"))
    payload[0]["listInfo"]["content"] = []
    payload[0]["listInfo"]["totalElements"] = 0
    respx.post(BSE_SEARCH_URL).mock(return_value=httpx.Response(200, text=jsonp(payload)))

    page = collector.search("不存在", 9, 20)

    assert page.items == []
    assert page.total == 0


# -- AC3：403 + HTML 与其它非 JSON 响应 --------------------------------------------------


@respx.mock
def test_403_html_raises_transient(collector: BseCollector) -> None:
    respx.post(BSE_SEARCH_URL).mock(
        return_value=httpx.Response(
            403,
            text="<html><head><title>403 Forbidden</title></head><body>nginx</body></html>",
        )
    )

    with pytest.raises(TransientError) as excinfo:
        collector.search("万达", 1, 5)

    assert "403" in str(excinfo.value)
    assert not isinstance(excinfo.value, json.JSONDecodeError)


@respx.mock
def test_200_html_raises_transient(collector: BseCollector) -> None:
    """Maintenance pages are HTML too; never a JSONDecodeError and never an empty page."""
    respx.post(BSE_SEARCH_URL).mock(
        return_value=httpx.Response(200, text="<html><body>系统维护中</body></html>")
    )

    with pytest.raises(TransientError):
        collector.search("万达", 1, 5)


@respx.mock
def test_upstream_5xx_is_retryable(collector: BseCollector) -> None:
    respx.post(BSE_SEARCH_URL).mock(return_value=httpx.Response(503))

    with pytest.raises(TransientError):
        collector.search("万达", 1, 5)


# -- AC2：文件列表（招股书各版本、问询函/回复、上市委会议结果） --------------------------


@respx.mock
def test_list_files_classifies_prospectus_and_inquiry(collector: BseCollector) -> None:
    search_route = respx.post(BSE_SEARCH_URL).mock(
        return_value=httpx.Response(200, text=jsonp(load_json("bse", "real_search_wanda.json")))
    )
    detail_route = respx.post(BSE_DETAIL_URL).mock(
        return_value=httpx.Response(200, text=jsonp(load_json("bse", "real_files_477.json")))
    )

    files = collector.list_files("GF2023110003")

    assert len(files) >= 5
    assert all(f.url.startswith("https://www.bse.cn/disclosure/") for f in files)
    # ``list_files`` resolves the GF number to the detail primary key and sends only ``id``.
    assert form_body(search_route.calls.last.request)["keyword"] == ["GF2023110003"]
    assert form_body(detail_route.calls.last.request) == {"id": ["477"]}

    filing = [f for f in files if f.doc_type == "prospectus_filing"]
    hearing = [f for f in files if f.doc_type == "prospectus_hearing"]
    registration = [f for f in files if f.doc_type == "prospectus_registration"]
    assert {f.title for f in filing} == {"万达轴承:招股说明书（申报稿）"}
    assert {f.title for f in hearing} == {"万达轴承:招股说明书（上会稿）"}
    assert {f.title for f in registration} == {"万达轴承:招股说明书（注册稿）"}
    assert len(registration) == 3
    # Only the prospectus itself is a prospectus; 发行保荐书（上会稿）等 must stay other.
    assert filing[0].published_at == dt.date(2023, 11, 6)
    assert hearing[0].published_at == dt.date(2024, 1, 12)
    assert max(f.published_at for f in registration if f.published_at) == dt.date(2024, 5, 14)

    letters = [f for f in files if f.doc_type == "inquiry_letter"]
    responses = [f for f in files if f.doc_type == "inquiry_response"]
    assert len(letters) == 1
    assert "审核问询函" in letters[0].title
    assert letters[0].inquiry_round is None
    assert len(responses) == 2
    assert {f.inquiry_round for f in responses} == {1}
    assert all("第一轮" in f.title for f in responses)
    assert responses[0].published_at == dt.date(2023, 12, 26)

    announcements = [f for f in files if f.doc_type == "announcement"]
    assert len(announcements) == 2
    assert any("上市委员会" in f.title and "结果公告" in f.title for f in announcements)
    assert all(f.inquiry_round is None for f in announcements)


@respx.mock
def test_list_files_by_numeric_id_skips_the_search_lookup(collector: BseCollector) -> None:
    route = respx.post(BSE_DETAIL_URL).mock(
        return_value=httpx.Response(200, json=load_json("bse", "real_files_477.json"))
    )

    files = collector.list_files("477")

    assert files
    assert form_body(route.calls.last.request) == {"id": ["477"]}


@respx.mock
def test_detail_empty_object_is_issuer_not_found(collector: BseCollector) -> None:
    """Sending itemNo to infoDetailResult.do returns ``[{}]``, not 404."""
    respx.post(BSE_SEARCH_URL).mock(
        return_value=httpx.Response(200, json=load_json("bse", "real_search_wanda.json"))
    )
    respx.post(BSE_DETAIL_URL).mock(return_value=httpx.Response(200, text=jsonp([{}])))

    with pytest.raises(NexusError) as excinfo:
        collector.list_files("GF2023110003")

    assert excinfo.value.code == "ISSUER_NOT_FOUND"


@respx.mock
def test_missing_dest_file_path_is_skipped_and_recorded(collector: BseCollector) -> None:
    payload = copy.deepcopy(load_json("bse", "real_files_477.json"))
    skipped_title = payload[0]["xxgkInfo"]["GPFXSMS"]["SBG"][0]["disclosureTitle"]
    payload[0]["xxgkInfo"]["GPFXSMS"]["SBG"][0]["destFilePath"] = ""
    respx.post(BSE_DETAIL_URL).mock(return_value=httpx.Response(200, text=jsonp(payload)))

    files = collector.list_files("477")

    assert all(f.title != skipped_title for f in files)
    assert all(f.url for f in files)
    assert collector.missing == [{"title": skipped_title, "url": None, "reason": "unsupported_type"}]


@respx.mock
def test_title_without_round_has_none_round(collector: BseCollector) -> None:
    payload = copy.deepcopy(load_json("bse", "real_files_477.json"))
    row = payload[0]["wxhfhInfo"][2]
    row["disclosureTitle"] = "万达轴承:关于本次审核问询的回复"
    respx.post(BSE_DETAIL_URL).mock(return_value=httpx.Response(200, text=jsonp(payload)))

    files = collector.list_files("477")

    target = next(f for f in files if f.title == row["disclosureTitle"])
    assert target.doc_type == "inquiry_response"
    assert target.inquiry_round is None


@respx.mock
def test_file_date_falls_back_to_pub_date_milliseconds(collector: BseCollector) -> None:
    payload = copy.deepcopy(load_json("bse", "real_files_477.json"))
    row = payload[0]["xxgkInfo"]["GPFXSMS"]["SBG"][0]
    row["publishDate"] = None
    # 2024-01-12 12:00 UTC: the contract says a pubDate timestamp is converted to UTC.
    row["pubDate"] = {"time": 1705060800000}
    respx.post(BSE_DETAIL_URL).mock(return_value=httpx.Response(200, text=jsonp(payload)))

    files = collector.list_files("477")

    target = next(f for f in files if f.title == row["disclosureTitle"])
    assert target.published_at == dt.date(2024, 1, 12)


@respx.mock
def test_file_date_falls_back_to_pub_date_components(collector: BseCollector) -> None:
    """The recorded pubDate keeps Jackson's local wall-clock components (month is 0-based)."""
    payload = copy.deepcopy(load_json("bse", "real_files_477.json"))
    row = payload[0]["xxgkInfo"]["GPFXSMS"]["SBG"][0]
    row["publishDate"] = None
    respx.post(BSE_DETAIL_URL).mock(return_value=httpx.Response(200, text=jsonp(payload)))

    files = collector.list_files("477")

    target = next(f for f in files if f.title == row["disclosureTitle"])
    assert target.published_at == dt.date(2023, 11, 6)


# -- get_issuer -------------------------------------------------------------------------


@respx.mock
def test_item_no_lookup(collector: BseCollector) -> None:
    route = respx.post(BSE_SEARCH_URL).mock(
        return_value=httpx.Response(200, text=jsonp(load_json("bse", "real_search_wanda.json")))
    )

    candidate = collector.get_issuer("GF2023110003")

    assert candidate.external_ref == "GF2023110003"
    assert candidate.name == "江苏万达特种轴承股份有限公司"
    assert candidate.board.root == "bse"
    assert form_body(route.calls.last.request)["keyword"] == ["GF2023110003"]


@respx.mock
def test_get_issuer_by_numeric_id(collector: BseCollector) -> None:
    respx.post(BSE_SEARCH_URL).mock(
        return_value=httpx.Response(200, json=load_json("bse", "real_search_wanda.json"))
    )

    candidate = collector.get_issuer("477")

    assert candidate.external_ref == "GF2023110003"


@respx.mock
def test_item_no_lookup_falls_back_to_full_list_scan(collector: BseCollector) -> None:
    """The keyword search may only match company names; the bounded full scan still finds a GF no."""
    empty = copy.deepcopy(load_json("bse", "real_search_wanda.json"))
    empty[0]["listInfo"]["content"] = []
    empty[0]["listInfo"]["totalElements"] = 0

    def handle(request: httpx.Request) -> httpx.Response:
        keyword = form_body(request).get("keyword", [""])[0]
        if keyword == "GF2023110003":
            return httpx.Response(200, text=jsonp(empty))
        return httpx.Response(200, text=jsonp(load_json("bse", "real_search_wanda.json")))

    route = respx.post(BSE_SEARCH_URL).mock(side_effect=handle)

    candidate = collector.get_issuer("GF2023110003")

    assert candidate.external_ref == "GF2023110003"
    assert route.call_count == 2


@respx.mock
def test_get_issuer_unknown_ref_raises_issuer_not_found(collector: BseCollector) -> None:
    payload = copy.deepcopy(load_json("bse", "real_search_wanda.json"))
    payload[0]["listInfo"]["content"] = []
    payload[0]["listInfo"]["totalElements"] = 0
    respx.post(BSE_SEARCH_URL).mock(return_value=httpx.Response(200, text=jsonp(payload)))

    with pytest.raises(NexusError) as excinfo:
        collector.get_issuer("GF9999999999")

    assert excinfo.value.code == "ISSUER_NOT_FOUND"


# -- AC4：必需请求头与并发上限 -----------------------------------------------------------


@respx.mock
def test_required_headers_sent(collector: BseCollector) -> None:
    seen: list[httpx.Request] = []

    def handle(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        if request.url.path.endswith("/infoDetailResult.do"):
            return httpx.Response(200, text=jsonp(load_json("bse", "real_files_477.json")))
        if request.url.host == "www.bse.cn" and request.url.path.startswith("/disclosure/"):
            return httpx.Response(200, content=b"%PDF-1.7 recorded sample")
        return httpx.Response(200, text=jsonp(load_json("bse", "real_search_wanda.json")))

    respx.post(BSE_SEARCH_URL).mock(side_effect=handle)
    respx.post(BSE_DETAIL_URL).mock(side_effect=handle)
    respx.get(url__regex=r"https://www\.bse\.cn/disclosure/.*").mock(side_effect=handle)

    collector.search("万达", 1, 5)
    collector.get_issuer("GF2023110003")
    files = collector.list_files("GF2023110003")
    data = collector.download(files[0])

    assert len(seen) == 5
    assert {request.headers.get("X-Requested-With") for request in seen} == {BSE_REQUESTED_WITH}
    assert {request.headers.get("Referer") for request in seen} == {BSE_REFERER}
    assert all(request.headers.get("User-Agent") for request in seen)
    assert data == b"%PDF-1.7 recorded sample"


def test_exchange_concurrency_respects_contract_cap() -> None:
    """The download pool in service/collect.py is capped by settings.exchange_concurrency."""
    settings = get_settings()
    assert 1 <= settings.exchange_concurrency <= 4


# -- 单文件 404 与非 BSE 交易所 ---------------------------------------------------------


@respx.mock
def test_download_404_is_a_missing_file_not_a_crash(collector: BseCollector) -> None:
    respx.get("https://www.bse.cn/disclosure/2024/2024-01-12/1705055529_532512.pdf").mock(
        return_value=httpx.Response(404)
    )

    with pytest.raises(NexusError) as excinfo:
        collector.download(
            RemoteFile(
                title="万达轴承:招股说明书（上会稿）",
                url="https://www.bse.cn/disclosure/2024/2024-01-12/1705055529_532512.pdf",
                doc_type="prospectus_hearing",
            )
        )

    assert excinfo.value.code == "UPSTREAM_UNAVAILABLE"


def test_get_collector_returns_bse_adapter_after_contract_update() -> None:
    """contracts/internal.yaml now supports bse, so the implemented adapter is enabled."""
    assert isinstance(get_collector("bse"), BseCollector)


def test_get_collector_returns_hkex_adapter() -> None:
    from nexus_ingest.adapters import HkexCollector

    assert isinstance(get_collector("hkex"), HkexCollector)


def test_get_collector_keeps_sse_and_szse_working() -> None:
    from nexus_ingest.adapters import SseCollector, SzseCollector

    assert isinstance(get_collector("sse"), SseCollector)
    assert isinstance(get_collector("szse"), SzseCollector)


def test_get_collector_rejects_unknown_exchange() -> None:
    with pytest.raises(NexusError) as excinfo:
        get_collector("nyse")

    assert excinfo.value.code == "VALIDATION_ERROR"


@pytest.mark.parametrize(
    ("title", "expected"),
    [
        ("颖泰生物:公开发行说明书（申报稿）", "prospectus_filing"),
        ("颖泰生物:公开发行说明书（审议稿）", "prospectus_hearing"),
        ("颖泰生物:法律意见书（审议稿）", "other"),
        ("颖泰生物:发行保荐书（申报稿）", "other"),
    ],
)
def test_neeq_public_offering_prospectus_is_a_prospectus(title: str, expected: str) -> None:
    """精选层/北交所的招股书叫「公开发行说明书」，审议稿相当于上会稿（2026-10-31 实跑全部被归为 other）。"""
    from nexus_ingest.adapters.bse import _doc_type_from_title

    assert _doc_type_from_title(title) == expected
