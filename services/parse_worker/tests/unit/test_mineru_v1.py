"""MinerU V1 structured output must preserve pages and tables, or fail closed."""

import httpx
import pymupdf
import pytest
import respx

from nexus_parse_worker.service.parsers import _parse_with_mineru_v1

URL = "http://mineru.test/v1/file_parse"


def pdf() -> bytes:
    document = pymupdf.open()
    document.new_page()
    document.new_page()
    return document.tobytes()


def response(pages: list[dict]) -> dict:
    return {
        "status": "completed",
        "files": [{"status": "completed", "content": {"structured_content": {"pages": pages}}}],
    }


@respx.mock
def test_v1_preserves_pages_text_and_table() -> None:
    payload = response(
        [
            {"page_idx": 0, "blocks": [{"type": "text", "content": "发行人"}]},
            {
                "page_idx": 1,
                "blocks": [
                    {"type": "table", "content": "| 项目 | 金额 |\n| --- | --- |\n| 收入 | 1,234.56 |"}
                ],
            },
        ]
    )
    route = respx.post(URL).mock(return_value=httpx.Response(200, json=payload))
    pages = _parse_with_mineru_v1(pdf(), "http://mineru.test", "basic")
    assert [page.page_no for page in pages] == [1, 2]
    assert pages[0].text == "发行人"
    assert pages[1].tables[0].cells == [["项目", "金额"], ["收入", "1,234.56"]]
    assert route.calls.last.request.url.params["tier"] == "basic"


@pytest.mark.parametrize(
    "payload",
    [
        {"status": "partial", "files": []},
        response([{"page_idx": 0, "blocks": []}]),
    ],
)
@respx.mock
def test_v1_rejects_incomplete_or_ambiguous_results(payload: dict) -> None:
    respx.post(URL).mock(return_value=httpx.Response(200, json=payload))
    with pytest.raises(ValueError, match="MinerU V1"):
        _parse_with_mineru_v1(pdf(), "http://mineru.test", "basic")


def test_v1_html_table_preserves_merged_cell_positions() -> None:
    from nexus_parse_worker.service.parsers import _v1_table_cells

    value = '<table><tr><th colspan="2">报表</th></tr><tr><td rowspan="2">收入</td><td>1,234.56</td></tr><tr><td>98.76</td></tr></table>'
    assert _v1_table_cells(value) == [["报表", ""], ["收入", "1,234.56"], ["", "98.76"]]


@respx.mock
def test_v1_ambiguous_table_is_retained_and_marked_for_review() -> None:
    payload = response(
        [
            {"page_idx": 0, "blocks": []},
            {"page_idx": 1, "blocks": [{"type": "table", "content": "| a | b |\n| 1 | 2 | 3 |"}]},
        ]
    )
    respx.post(URL).mock(return_value=httpx.Response(200, json=payload))
    pages = _parse_with_mineru_v1(pdf(), "http://mineru.test", "basic")
    assert pages[1].status == "needs_manual"
    assert "| 1 | 2 | 3 |" in pages[1].text
    assert pages[1].tables == []


@respx.mock
def test_v1_ocr_uses_basic_and_does_not_accept_ambiguous_tables(monkeypatch: pytest.MonkeyPatch) -> None:
    from types import SimpleNamespace

    from nexus_parse_worker.service import ocr

    monkeypatch.setattr(
        ocr, "get_settings", lambda: SimpleNamespace(mineru_protocol="v1", mineru_url="http://mineru.test")
    )
    payload = response(
        [
            {"page_idx": 0, "blocks": [{"type": "text", "content": "扫描文字"}]},
            {"page_idx": 1, "blocks": [{"type": "table", "content": "| a | b |\n| 1 | 2 | 3 |"}]},
        ]
    )
    route = respx.post(URL).mock(return_value=httpx.Response(200, json=payload))
    pages = ocr._mineru_ocr_request(pdf())
    assert pages[1].text == "扫描文字"
    assert 2 not in pages
    assert route.calls.last.request.url.params["tier"] == "basic"
