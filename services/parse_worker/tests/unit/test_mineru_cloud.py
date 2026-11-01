"""mineru.net cloud API: split long PDFs, restore page numbers, fail closed, never see private files."""

import io
import json
import zipfile

import httpx
import pymupdf
import pytest
import respx

from nexus_common.config import get_settings
from nexus_parse_worker.service import mineru_cloud
from nexus_parse_worker.service.parsers import parse_pdf

BASE = "https://mineru.test"


@pytest.fixture(autouse=True)
def cloud_settings(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("NEXUS_MINERU_PROTOCOL", "cloud")
    monkeypatch.setenv("NEXUS_MINERU_API_KEY", "test-token")
    monkeypatch.setenv("NEXUS_MINERU_CLOUD_URL", BASE)
    monkeypatch.setenv("NEXUS_MINERU_CLOUD_MAX_PAGES", "2")
    monkeypatch.setenv("NEXUS_MINERU_CLOUD_POLL_S", "0.01")
    get_settings.cache_clear()
    yield
    get_settings.cache_clear()


def pdf(pages: int) -> bytes:
    document = pymupdf.open()
    for _ in range(pages):
        document.new_page()
    return document.tobytes()


def result_zip(items: list[dict]) -> bytes:
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        archive.writestr("full.md", "")
        archive.writestr("abc_content_list.json", json.dumps(items, ensure_ascii=False))
    return buffer.getvalue()


def mock_batch(states: list[dict]) -> respx.Route:
    respx.post(f"{BASE}/api/v4/file-urls/batch").mock(
        return_value=httpx.Response(
            200,
            json={
                "code": 0,
                "data": {"batch_id": "b1", "file_urls": ["https://oss.test/p0", "https://oss.test/p1"]},
            },
        )
    )
    respx.put(url__startswith="https://oss.test/").mock(return_value=httpx.Response(200))
    return respx.get(f"{BASE}/api/v4/extract-results/batch/b1").mock(
        side_effect=[
            httpx.Response(200, json={"code": 0, "data": {"extract_result": rows}}) for rows in states
        ]
    )


@respx.mock
def test_long_pdf_is_split_and_page_numbers_are_restored() -> None:
    running = [
        {"file_name": "part-000.pdf", "state": "running"},
        {"file_name": "part-001.pdf", "state": "pending"},
    ]
    done = [
        {"file_name": "part-000.pdf", "state": "done", "full_zip_url": "https://cdn.test/0.zip"},
        {"file_name": "part-001.pdf", "state": "done", "full_zip_url": "https://cdn.test/1.zip"},
    ]
    poll = mock_batch([running, done])
    respx.get("https://cdn.test/0.zip").mock(
        return_value=httpx.Response(
            200, content=result_zip([{"type": "text", "text": "第一页", "page_idx": 0}])
        )
    )
    respx.get("https://cdn.test/1.zip").mock(
        return_value=httpx.Response(
            200,
            content=result_zip(
                [
                    {"type": "text", "text": "第三页 控股股东", "page_idx": 0},
                    {
                        "type": "table",
                        "table_body": "<table><tr><td>客户</td><td>金额</td></tr></table>",
                        "page_idx": 0,
                    },
                ]
            ),
        )
    )

    parsed = parse_pdf(pdf(3))

    assert poll.call_count == 2
    upload = json.loads(respx.calls[0].request.content)
    assert [entry["name"] for entry in upload["files"]] == ["part-000.pdf", "part-001.pdf"]
    assert respx.calls[0].request.headers["Authorization"] == "Bearer test-token"
    assert parsed.pages[0].text == "第一页"
    assert parsed.pages[0].parser == "mineru"
    assert parsed.pages[2].text == "第三页 控股股东"
    assert parsed.pages[2].tables[0].cells[0] == ["客户", "金额"]


@respx.mock
def test_failed_part_raises_instead_of_returning_partial_pages() -> None:
    mock_batch(
        [
            [
                {"file_name": "part-000.pdf", "state": "done", "full_zip_url": "https://cdn.test/0.zip"},
                {"file_name": "part-001.pdf", "state": "failed", "err_msg": "文件页数超过限制"},
            ]
        ]
    )
    with pytest.raises(mineru_cloud.MinerUCloudError, match="文件页数超过限制"):
        mineru_cloud.parse_content_list(pdf(3))


@respx.mock(assert_all_called=False)
def test_private_documents_never_reach_the_cloud() -> None:
    upload = respx.post(f"{BASE}/api/v4/file-urls/batch")

    parsed = parse_pdf(pdf(1), allow_remote=False)

    assert upload.call_count == 0
    assert parsed.pages[0].parser != "mineru"


def test_missing_token_fails_closed(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("NEXUS_MINERU_API_KEY", "")
    get_settings.cache_clear()
    with pytest.raises(mineru_cloud.MinerUCloudError, match="NEXUS_MINERU_API_KEY"):
        mineru_cloud.parse_content_list(pdf(1))


def test_headings_in_table_footnotes_and_lists_are_kept_but_page_numbers_dropped() -> None:
    """颖泰生物审议稿第 79 页：VLM 把「八、 董事、监事、高级管理人员」挂在表格的 table_footnote 上。"""
    from nexus_parse_worker.service.parsers import content_item_text

    table = {
        "type": "table",
        "table_body": "<table></table>",
        "table_caption": [],
        "table_footnote": ["八、 董事、监事、高级管理人员"],
    }
    assert content_item_text(table) == "八、 董事、监事、高级管理人员"
    assert (
        content_item_text({"type": "list", "list_items": ["（一）控股股东", "（二）其他主要股东"]})
        == "（一）控股股东\n（二）其他主要股东"
    )
    assert content_item_text({"type": "page_number", "text": "79"}) == ""
    assert content_item_text({"type": "text", "text": " 发行人 "}) == "发行人"
