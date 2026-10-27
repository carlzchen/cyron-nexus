"""OCR chain service tests: MinerU OCR, confidence thresholds, table structure and skip rules (T55)."""

from __future__ import annotations

import httpx
import pymupdf
import pytest

from nexus_parse_worker.service import ocr
from nexus_parse_worker.service.parsers import ParsedDoc, ParsedPage, ParsedTable


def _image_pdf(additional_text: str = "第一页有足够多的正文文字，不属于扫描页。") -> bytes:
    document = pymupdf.open()
    text_page = document.new_page()
    if additional_text:
        text_page.insert_text((72, 72), additional_text, fontsize=12, fontname="china-s")
    image_page = document.new_page()
    pixmap = pymupdf.Pixmap(pymupdf.csRGB, pymupdf.IRect(0, 0, 40, 40), 0)
    pixmap.set_rect(pixmap.irect, (210, 210, 210))
    image_page.insert_image(pymupdf.Rect(50, 50, 250, 250), pixmap=pixmap)
    return document.tobytes()


def _scan_pages() -> list[ParsedPage]:
    return [
        ParsedPage(page_no=1, text="第一页有足够多的正文文字，不属于扫描页。", parser="pymupdf"),
        ParsedPage(page_no=2, text="", parser="pymupdf", status="needs_manual"),
    ]


def test_ac1_scan_page_uses_mineru_ocr_and_is_ok(monkeypatch: pytest.MonkeyPatch) -> None:
    """AC1: text-less page with an image -> MinerU OCR, text_source=ocr, ocr_engine=mineru, status=ok."""
    pdf = _image_pdf()
    pages = _scan_pages()
    parsed = ParsedDoc(pages=pages)
    monkeypatch.setattr(
        ocr,
        "_call_mineru_ocr",
        lambda _data: {
            2: ocr.EnginePage(page_no=2, text="扫描页识别出的正文内容。", tables=[], confidence=0.93)
        },
    )

    outcome = ocr.run_ocr_chain(pdf, pages, threshold=0.80)
    ocr.apply_ocr(parsed, outcome)

    page = parsed.pages[1]
    assert outcome.candidates == {2}
    assert page.status == "ok"
    assert page.parser == "mineru"
    assert page.text == "扫描页识别出的正文内容。"
    result = outcome.pages[2]
    assert result.engine == "mineru"
    assert result.confidence == pytest.approx(0.93)
    assert [(attempt.engine, attempt.status) for attempt in result.attempts] == [("mineru", "ok")]
    assert ocr.ocr_result_fields(outcome) == {
        "ocr_pages": 1,
        "ocr_low_confidence": 0,
        "ocr_failed": 0,
    }


def test_ac3_confidence_below_threshold_marks_low_confidence(monkeypatch: pytest.MonkeyPatch) -> None:
    """AC3: average OCR confidence 0.62 -> low_confidence and counted in ocr_low_confidence."""
    pdf = _image_pdf()
    pages = _scan_pages()
    parsed = ParsedDoc(pages=pages)
    monkeypatch.setattr(
        ocr,
        "_call_mineru_ocr",
        lambda _data: {
            2: ocr.EnginePage(page_no=2, text="置信度不高的识别文本。", tables=[], confidence=0.62)
        },
    )

    outcome = ocr.run_ocr_chain(pdf, pages, threshold=0.80)
    ocr.apply_ocr(parsed, outcome)

    assert parsed.pages[1].status == "low_confidence"
    assert parsed.pages[1].text == "置信度不高的识别文本。"
    assert ocr.ocr_result_fields(outcome)["ocr_low_confidence"] == 1


def test_ac5_ragged_ocr_table_is_low_confidence(monkeypatch: pytest.MonkeyPatch) -> None:
    """AC5 / boundary condition 20: inconsistent column counts -> structure_ok=false and low_confidence."""
    pdf = _image_pdf()
    pages = _scan_pages()
    parsed = ParsedDoc(pages=pages)
    ragged = ParsedTable(page_no=2, cells=[["股东", "持股比例"], ["甲", "10%", "多余列"]])
    monkeypatch.setattr(
        ocr,
        "_call_mineru_ocr",
        lambda _data: {2: ocr.EnginePage(page_no=2, text="表格文本", tables=[ragged], confidence=0.97)},
    )

    outcome = ocr.run_ocr_chain(pdf, pages, threshold=0.80)
    ocr.apply_ocr(parsed, outcome)

    assert outcome.pages[2].structure_ok is False
    assert outcome.pages[2].attempts[0].table_structure_ok is False
    assert parsed.pages[1].status == "low_confidence"


def test_short_text_page_without_image_skips_ocr(monkeypatch: pytest.MonkeyPatch) -> None:
    """Edge case: a short text-layer cover page without images must not enter the OCR chain."""
    document = pymupdf.open()
    page = document.new_page()
    page.insert_text((72, 72), "封面页", fontsize=12, fontname="china-s")
    pdf = document.tobytes()
    pages = [ParsedPage(page_no=1, text="封面页", parser="pymupdf")]

    def _must_not_call(_data: bytes) -> dict[int, ocr.EnginePage]:
        raise AssertionError("MinerU must not be called for a text-only short page")

    monkeypatch.setattr(ocr, "_call_mineru_ocr", _must_not_call)

    outcome = ocr.run_ocr_chain(pdf, pages, threshold=0.80)

    assert outcome.candidates == set()
    assert outcome.pages == {}
    assert outcome.attempts == []
    assert ocr.ocr_result_fields(outcome) == {}


def test_mineru_timeout_is_recorded_then_falls_back(monkeypatch: pytest.MonkeyPatch) -> None:
    """Edge case: MinerU read timeout -> ocr_runs(error=timeout), then Docling + EasyOCR is tried."""
    pdf = _image_pdf()
    pages = _scan_pages()

    def _timeout(_data: bytes) -> dict[int, ocr.EnginePage]:
        raise httpx.ReadTimeout("read timed out", request=httpx.Request("POST", "http://mineru"))

    monkeypatch.setattr(ocr, "_call_mineru_ocr", _timeout)
    monkeypatch.setattr(
        ocr,
        "_easyocr_page",
        lambda _data, page_no: ocr.EnginePage(
            page_no=page_no, text="EasyOCR 兜底文本。", tables=[], confidence=0.88
        ),
    )

    outcome = ocr.run_ocr_chain(pdf, pages, threshold=0.80)

    result = outcome.pages[2]
    assert result.attempts[0].engine == "mineru"
    assert result.attempts[0].status == "failed"
    assert result.attempts[0].error == "timeout"
    assert result.attempts[1].engine == "easyocr"
    assert result.attempts[1].status == "ok"
    assert result.engine == "easyocr"


def test_mineru_payload_confidence_and_table_are_normalised() -> None:
    """MinerU OCR mode returns a content list; scores of 0-100 are normalised to 0-1."""
    payload = {
        "results": {
            "document.pdf": {
                "content_list": [
                    {"type": "text", "text": "扫描正文", "page_idx": 1, "score": 92},
                    {
                        "type": "table",
                        "page_idx": 1,
                        "table_body": "<table><tr><td>甲</td><td>10</td></tr></table>",
                    },
                ]
            }
        }
    }

    pages = ocr._mineru_pages(payload)

    assert set(pages) == {2}
    assert pages[2].text == "扫描正文"
    assert pages[2].confidence == pytest.approx(0.92)
    assert pages[2].tables[0].cells == [["甲", "10"]]


def test_private_ocr_never_sends_document_to_mineru(monkeypatch: pytest.MonkeyPatch) -> None:
    def no_external(_data: bytes) -> dict[int, ocr.EnginePage]:
        pytest.fail("private PDF must not be sent to MinerU")

    monkeypatch.setattr(ocr, "_call_mineru_ocr", no_external)
    monkeypatch.setattr(
        ocr,
        "_easyocr_page",
        lambda _data, page: ocr.EnginePage(page_no=page, text="local text", tables=[], confidence=0.95),
    )
    result = ocr.run_ocr_chain(_image_pdf(), _scan_pages(), allow_mineru=False)
    assert result.pages[2].engine == "easyocr"
    assert result.pages[2].text == "local text"
