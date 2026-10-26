"""港交所（HKEXnews）采集器单测（T60 AC1–AC4 与边界条件）。

所有 HTTP 用 respx 模拟，响应体直接使用 T30 录制的 ``fixtures/hkex/real_*.json``；负例在
测试里从真实样本深拷贝后删改字段构造（录制文件本身不修改）。``prefix.do`` 的真实响应是
JSONP，录制文件已剥外衣，测试里显式包回调再返回。

titleSearchServlet 只录到空结果（fixture README），所以只断言请求参数与空结果处理，不伪造
公告样本。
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

from nexus_ingest.adapters.hkex import (
    HKEX_APPACTIVE_URL,
    HKEX_PREFIX_URL,
    HKEX_TITLE_SEARCH_URL,
    HkexCollector,
)

FIXTURES = Path(__file__).resolve().parents[1] / "fixtures"


def load_json(exchange: str, name: str) -> Any:
    """真实录制样本；见 tests/fixtures/README.md。"""
    return json.loads((FIXTURES / exchange / name).read_text(encoding="utf-8"))


def applicants() -> dict[str, Any]:
    return copy.deepcopy(load_json("hkex", "real_appactive_sehk_c.json"))


def prefix_body() -> str:
    """Re-wrap the recorded prefix.do payload in the real JSONP callback."""
    return "callback(" + json.dumps(load_json("hkex", "real_prefix_02513.json"), ensure_ascii=False) + ");"


def applicant(**changes: Any) -> dict[str, Any]:
    row: dict[str, Any] = {
        "id": 999001,
        "d": "01/01/2026",
        "a": "測試發行人股份有限公司",
        "s": "A",
        "ls": [],
        "hasPhip": False,
    }
    row.update(changes)
    return row


def entry(nf: str, date: str, *, path: str) -> dict[str, Any]:
    return {"d": date, "nF": nf, "nS1": "全文檔案", "u1": path}


@pytest.fixture
def http() -> Iterator[httpx.Client]:
    with httpx.Client() as client:
        yield client


@pytest.fixture
def collector(http: httpx.Client) -> HkexCollector:
    return HkexCollector(client=http)


# -- AC1：全量列表 + 本地过滤分页 --------------------------------------------------------


@respx.mock
def test_search_filters_locally(collector: HkexCollector) -> None:
    route = respx.get(HKEX_APPACTIVE_URL).mock(return_value=httpx.Response(200, json=applicants()))

    page = collector.search("思卓", 1, 10)

    assert (page.page, page.size, page.total) == (1, 10, 1)
    assert len(page.items) == 1
    candidate = page.items[0]
    assert candidate.external_ref == "107796"
    assert candidate.name == "思卓基礎設施私募資本開放式基金公司"
    assert candidate.exchange.root == "hkex"
    assert candidate.board.root == "hk_main"
    assert "申請版本" in candidate.audit_status
    assert candidate.accepted_on == dt.date(2025, 10, 17)
    assert candidate.updated_on == dt.date(2025, 10, 17)
    # The interface has no search parameter: one full download, filtering is local.
    assert route.call_count == 1


@respx.mock
def test_search_paginates_the_full_local_list(collector: HkexCollector) -> None:
    respx.get(HKEX_APPACTIVE_URL).mock(return_value=httpx.Response(200, json=applicants()))

    page = collector.search("", 2, 5)

    assert page.total == 343
    assert len(page.items) == 5
    assert [item.external_ref for item in page.items] == [
        "108266",
        "108255",
        "108290",
        "108259",
        "108306",
    ]


@respx.mock
def test_get_issuer_by_internal_id(collector: HkexCollector) -> None:
    respx.get(HKEX_APPACTIVE_URL).mock(return_value=httpx.Response(200, json=applicants()))

    candidate = collector.get_issuer("107796")

    assert candidate.name == "思卓基礎設施私募資本開放式基金公司"
    assert candidate.board.root == "hk_main"


# -- AC2：ls[] → RemoteFile -------------------------------------------------------------


@respx.mock
def test_list_files_from_ls(collector: HkexCollector) -> None:
    respx.get(HKEX_APPACTIVE_URL).mock(return_value=httpx.Response(200, json=applicants()))

    files = collector.list_files("107796")

    assert len(files) == 2
    assert all(f.url.startswith("https://www1.hkexnews.hk/app/sehk/2025/107796/documents/") for f in files)
    titles = " ".join(f.title for f in files)
    assert "整體協調人公告－委任" in titles
    assert "申請版本（第一次呈交）" in titles
    assert {f.doc_type for f in files} == {"announcement", "phip"}
    assert all(f.published_at == dt.date(2025, 10, 17) for f in files)
    assert collector.missing == []


# -- AC3：代码 → 内部 stockId ------------------------------------------------------------


@respx.mock
def test_resolve_stock_id_exact_code(collector: HkexCollector) -> None:
    route = respx.get(HKEX_PREFIX_URL).mock(return_value=httpx.Response(200, text=prefix_body()))

    stock_id = collector.resolve_stock_id("02513")

    assert stock_id == 1000286748
    params = route.calls.last.request.url.params
    assert params["callback"] == "callback"
    assert params["lang"] == "EN"
    assert params["type"] == "A"
    assert params["name"] == "02513"
    assert params["market"] == "SEHK"


@respx.mock
def test_resolve_stock_id_unknown_code_is_none(collector: HkexCollector) -> None:
    respx.get(HKEX_PREFIX_URL).mock(return_value=httpx.Response(200, text=prefix_body()))

    assert collector.resolve_stock_id("09999") is None


# -- AC4：titleSearchServlet 空结果 = 不适用，不是失败 -----------------------------------


@respx.mock
def test_empty_title_search_is_not_applicable(collector: HkexCollector) -> None:
    respx.get(HKEX_PREFIX_URL).mock(return_value=httpx.Response(200, text=prefix_body()))
    route = respx.get(HKEX_TITLE_SEARCH_URL).mock(
        return_value=httpx.Response(
            200,
            json={"result": "[]", "recordCnt": 0, "hasNext": False, "totalRecordCnt": 0},
        )
    )

    results = collector.list_allotment_results(
        "02513", from_date=dt.date(2025, 1, 1), to_date=dt.date(2025, 12, 31)
    )

    assert results == []
    assert len(collector.skipped) == 1
    assert collector.skipped[0].reason == "not_applicable"

    params = route.calls.last.request.url.params
    assert params["stockId"] == "1000286748"
    assert params["documentType"] == "-1"
    assert params["t1code"] == "40000"
    assert params["market"] == "SEHK"
    assert params["Lang"] == "EN"
    assert params["from"] == "20250101"
    assert params["to"] == "20251231"
    assert params["RowRange"] == "100"


@respx.mock
def test_unknown_stock_code_skips_title_search(collector: HkexCollector) -> None:
    respx.get(HKEX_PREFIX_URL).mock(return_value=httpx.Response(200, text=prefix_body()))
    title_route = respx.get(HKEX_TITLE_SEARCH_URL).mock(
        return_value=httpx.Response(200, json={"result": "[]", "recordCnt": 0})
    )

    assert collector.list_announcements("09999") == []
    assert collector.skipped[0].reason == "not_applicable"
    assert title_route.call_count == 0


# -- 边界：缺 u1 只有多檔案索引 ----------------------------------------------------------


@respx.mock
def test_missing_u1_skipped(collector: HkexCollector) -> None:
    payload = applicants()
    first = next(row for row in payload["app"] if row["id"] == 107796)
    first["ls"][0].pop("u1")
    respx.get(HKEX_APPACTIVE_URL).mock(return_value=httpx.Response(200, json=payload))

    files = collector.list_files("107796")

    assert len(files) == 1
    assert all(f.url.startswith("https://www1.hkexnews.hk/app/") for f in files)
    assert collector.missing == [{"title": "整體協調人公告－委任", "url": None, "reason": "unsupported_type"}]


# -- 边界：多个呈交版本按 d 排序，最新的是 prospectus_hk ---------------------------------


@respx.mock
def test_later_application_versions_are_prospectus_hk(collector: HkexCollector) -> None:
    row = applicant(
        ls=[
            entry("申請版本（第一次呈交）", "01/01/2026", path="sehk/2026/999001/documents/v1.pdf"),
            entry("申請版本（第二次呈交）", "01/02/2026", path="sehk/2026/999001/documents/v2.pdf"),
            entry("申請版本（第三次呈交）", "01/03/2026", path="sehk/2026/999001/documents/v3.pdf"),
        ]
    )
    respx.get(HKEX_APPACTIVE_URL).mock(
        return_value=httpx.Response(200, json={"uDate": "26/10/2026", "app": [row]})
    )

    files = collector.list_files("999001")

    assert [f.doc_type for f in files] == ["phip", "prospectus_hk", "prospectus_hk"]
    assert [f.published_at for f in files] == [
        dt.date(2026, 1, 1),
        dt.date(2026, 2, 1),
        dt.date(2026, 3, 1),
    ]
    assert max(files, key=lambda f: f.published_at or dt.date.min).doc_type == "prospectus_hk"


@respx.mock
def test_revised_application_version_is_prospectus_hk(collector: HkexCollector) -> None:
    row = applicant(
        ls=[
            {
                "d": "11/05/2026",
                "nF": "申請版本（修訂版）",
                "nS1": "全文檔案",
                "u1": "sehk/2026/999001/documents/revised.pdf",
            }
        ]
    )
    respx.get(HKEX_APPACTIVE_URL).mock(return_value=httpx.Response(200, json={"app": [row]}))

    files = collector.list_files("999001")

    assert [f.doc_type for f in files] == ["prospectus_hk"]


# -- 边界：GEM 也映射 hk_main（契约只有一个港股板块） ------------------------------------


@respx.mock
def test_gem_applicant_uses_hk_main_board(collector: HkexCollector) -> None:
    payload = applicants()
    sia = next(row for row in payload["app"] if row["id"] == 107796)
    sia["s"] = "G"
    respx.get(HKEX_APPACTIVE_URL).mock(return_value=httpx.Response(200, json=payload))

    page = collector.search("思卓", 1, 10)

    assert len(page.items) == 1
    assert page.items[0].board.root == "hk_main"


# -- 边界：繁体 / 简体类别关键词都要认 ---------------------------------------------------


@respx.mock
def test_traditional_and_simplified_categories(collector: HkexCollector) -> None:
    row = applicant(
        ls=[
            entry("聆訊後資料集（第一次呈交）", "01/02/2026", path="sehk/2026/999001/documents/phip1.pdf"),
            entry("聆讯后数据集（第二次呈交）", "02/02/2026", path="sehk/2026/999001/documents/phip2.pdf"),
            entry("申请版本（第二次呈交）", "03/02/2026", path="sehk/2026/999001/documents/app2.pdf"),
            entry("配发结果公告", "04/02/2026", path="sehk/2026/999001/documents/allot.pdf"),
            {
                "d": "05/02/2026",
                "nS1": "整體協調人公告－委任",
                "u1": "sehk/2026/999001/documents/coord.pdf",
            },
        ]
    )
    respx.get(HKEX_APPACTIVE_URL).mock(return_value=httpx.Response(200, json={"app": [row]}))

    files = collector.list_files("999001")

    by_title = {f.title: f.doc_type for f in files}
    assert by_title["聆訊後資料集（第一次呈交）－全文檔案"] == "phip"
    assert by_title["聆讯后数据集（第二次呈交）－全文檔案"] == "phip"
    assert by_title["申请版本（第二次呈交）－全文檔案"] == "prospectus_hk"
    assert by_title["配发结果公告－全文檔案"] == "allotment_result"
    assert by_title["整體協調人公告－委任"] == "announcement"
