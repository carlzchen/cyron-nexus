"""Parser fallback chain and page-number offset (T10 AC1, AC4 and edge cases)."""

from __future__ import annotations

import httpx
import pymupdf
import respx

from nexus_common.config import get_settings
from nexus_parse_worker.service import parsers
from nexus_parse_worker.service.pageno import printed_page_offset


def _text_pdf(page_texts: list[str], footers: list[str | None] | None = None) -> bytes:
    doc = pymupdf.open()
    for index, text in enumerate(page_texts):
        page = doc.new_page()
        for line_no, line in enumerate(text.splitlines()):
            page.insert_text((72, 72 + line_no * 18), line, fontsize=12, fontname="china-s")
        if footers and footers[index]:
            page.insert_text((72, 780), footers[index], fontsize=9, fontname="china-s")
    return doc.tobytes()


def _image_pdf() -> bytes:
    doc = pymupdf.open()
    text_page = doc.new_page()
    text_page.insert_text(
        (72, 72),
        "这一页有足够多的正文文字用于抽取，属于普通文本层页面。",
        fontsize=12,
        fontname="china-s",
    )
    image_page = doc.new_page()
    pixmap = pymupdf.Pixmap(pymupdf.csRGB, pymupdf.IRect(0, 0, 20, 20), 0)
    pixmap.set_rect(pixmap.irect, (210, 210, 210))
    image_page.insert_image(pymupdf.Rect(50, 50, 250, 250), pixmap=pixmap)
    return doc.tobytes()


def _empty_pdf() -> bytes:
    # A valid PDF with an empty page tree: MuPDF opens it with page_count == 0.
    objects = [
        b"<< /Type /Catalog /Pages 2 0 R >>",
        b"<< /Type /Pages /Count 0 /Kids [] >>",
    ]
    payload = bytearray(b"%PDF-1.4\n")
    offsets = [0]
    for number, body in enumerate(objects, start=1):
        offsets.append(len(payload))
        payload += f"{number} 0 obj\n".encode() + body + b"\nendobj\n"
    xref_offset = len(payload)
    payload += f"xref\n0 {len(objects) + 1}\n".encode()
    payload += b"0000000000 65535 f \n"
    for offset in offsets[1:]:
        payload += f"{offset:010d} 00000 n \n".encode()
    payload += (
        f"trailer\n<< /Size {len(objects) + 1} /Root 1 0 R >>\nstartxref\n{xref_offset}\n%%EOF\n".encode()
    )
    return bytes(payload)


def _mineru_url() -> str:
    return f"{get_settings().mineru_url.rstrip('/')}/file_parse"


def _raise_docling(_data: bytes, _page_count: int) -> list[parsers.ParsedPage]:
    raise RuntimeError("docling unavailable in this test")


@respx.mock
def test_mineru_503_falls_back_to_pymupdf(monkeypatch) -> None:
    data = _text_pdf(["第一页正文。", "第二页正文。"])
    route = respx.post(_mineru_url()).mock(return_value=httpx.Response(503))
    monkeypatch.setattr(parsers, "_parse_with_docling", _raise_docling)

    parsed = parsers.parse_pdf(data)

    assert route.called
    assert len(parsed.pages) == 2
    assert {page.parser for page in parsed.pages} == {"pymupdf"}
    assert {page.parser for page in parsed.pages} <= {"docling", "pymupdf"}


@respx.mock
def test_mineru_503_falls_back_to_docling(monkeypatch) -> None:
    data = _text_pdf(["第一页正文。", "第二页正文。"])

    def fake_docling(_data: bytes, page_count: int) -> list[parsers.ParsedPage]:
        return [
            parsers.ParsedPage(
                page_no=page_no,
                text=f"docling page {page_no}",
                parser="docling",
                status="ok",
            )
            for page_no in range(1, page_count + 1)
        ]

    route = respx.post(_mineru_url()).mock(return_value=httpx.Response(503))
    monkeypatch.setattr(parsers, "_parse_with_docling", fake_docling)

    parsed = parsers.parse_pdf(data)

    assert route.called
    assert [page.parser for page in parsed.pages] == ["docling", "docling"]


@respx.mock
def test_mineru_success_records_mineru_parser() -> None:
    data = _text_pdf(["封面"])
    payload = {
        "results": {
            "document.pdf": {
                "content_list": [
                    {"type": "text", "text": "MinerU 解析出的正文。", "page_idx": 0},
                ]
            }
        }
    }
    respx.post(_mineru_url()).mock(return_value=httpx.Response(200, json=payload))
    parsed = parsers.parse_pdf(data)

    assert len(parsed.pages) == 1
    assert parsed.pages[0].parser == "mineru"
    assert "MinerU" in parsed.pages[0].text


def test_textless_image_page_is_needs_manual(monkeypatch) -> None:
    data = _image_pdf()
    monkeypatch.setattr(parsers, "_parse_with_mineru", lambda _data: _raise_runtime())
    monkeypatch.setattr(parsers, "_parse_with_docling", _raise_docling)

    parsed = parsers.parse_pdf(data)

    assert len(parsed.pages) == 2
    assert parsed.pages[0].status == "ok"
    assert parsed.pages[1].status == "needs_manual"


def test_empty_pdf_returns_empty_result() -> None:
    parsed = parsers.parse_pdf(_empty_pdf())

    assert parsed.pages == []
    assert parsed.outline == []


def test_printed_page_offset_is_minus_four(monkeypatch) -> None:
    pages = [f"正文第 {number} 页" for number in range(1, 10)]
    footers = [f"第 {number - 4} 页" if number >= 5 else None for number in range(1, 10)]
    data = _text_pdf(pages, footers)
    monkeypatch.setattr(parsers, "_parse_with_mineru", lambda _data: _raise_runtime())
    monkeypatch.setattr(parsers, "_parse_with_docling", _raise_docling)

    parsed = parsers.parse_pdf(data)

    assert printed_page_offset(parsed) == -4


def test_printed_page_offset_is_none_without_footer_numbers(monkeypatch) -> None:
    data = _text_pdf(["没有页码的正文。"])
    monkeypatch.setattr(parsers, "_parse_with_mineru", lambda _data: _raise_runtime())
    monkeypatch.setattr(parsers, "_parse_with_docling", _raise_docling)

    parsed = parsers.parse_pdf(data)

    assert printed_page_offset(parsed) is None


def test_printed_page_offset_zero_is_kept(monkeypatch) -> None:
    data = _text_pdf(["正文一", "正文二"], ["1", "2"])
    monkeypatch.setattr(parsers, "_parse_with_mineru", lambda _data: _raise_runtime())
    monkeypatch.setattr(parsers, "_parse_with_docling", _raise_docling)

    parsed = parsers.parse_pdf(data)

    assert printed_page_offset(parsed) == 0


def _raise_runtime() -> list[parsers.ParsedPage]:
    raise RuntimeError("mineru unavailable in this test")
