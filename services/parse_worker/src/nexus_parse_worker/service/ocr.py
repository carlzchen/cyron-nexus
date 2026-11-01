"""Scanned-page OCR chain: MinerU OCR mode -> Docling + EasyOCR (spec US-03 AC2-AC4).

Only pages without a text layer (or with fewer than :data:`MIN_TEXT_CHARS` characters) that still contain an
image are OCR candidates. The result of every attempt is kept so the caller can write one ``ocr_runs`` row per
attempt and store the final chain on ``pages.ocr_chain`` (planning/data-model-m2m4.md#ocr_runs).

Boundary condition 20 (spec section 7): the table structure of OCR output is validated by column-count
consistency; a ragged table makes the page ``low_confidence`` even when the OCR confidence is high.
"""

from __future__ import annotations

import html
import tempfile
import time
from dataclasses import dataclass, field
from functools import lru_cache
from html.parser import HTMLParser
from typing import Any, Literal

import httpx
import pymupdf
from loguru import logger

from nexus_common.config import get_settings
from nexus_common.errors import NexusError
from nexus_common.resilience import call_with_breaker
from nexus_parse_worker.service import mineru_cloud
from nexus_parse_worker.service.parsers import (
    ParsedDoc,
    ParsedPage,
    ParsedTable,
    _parse_with_mineru_v1,
    content_item_text,
)

OcrEngine = Literal["mineru", "easyocr"]
PageStatus = Literal["ok", "low_confidence", "needs_manual"]
RunStatus = Literal["ok", "failed", "skipped"]

#: Keep in sync with ``parsers.MIN_TEXT_CHARS``: below this a page is treated as having no usable text layer.
MIN_TEXT_CHARS = 20
#: MinerU does not always report per-block scores; assume good quality instead of flagging every page.
UNSCORED_CONFIDENCE = 0.95
#: Rendering scale for OCR (2x gives ~144 dpi, enough for EasyOCR on prospectus tables).
OCR_ZOOM = 2.0


@dataclass(slots=True)
class EnginePage:
    """Text/tables plus average confidence produced by one OCR engine for one page."""

    page_no: int
    text: str
    tables: list[ParsedTable]
    confidence: float


@dataclass(slots=True)
class OcrAttempt:
    """One OCR attempt, written verbatim to ``ocr_runs``."""

    page_no: int
    engine: OcrEngine
    status: RunStatus
    confidence: float | None
    duration_ms: int
    table_structure_ok: bool | None
    error: str | None = None

    def chain_entry(self) -> dict[str, Any]:
        """Shape stored in ``pages.ocr_chain`` (planning/data-model-m2m4.md#pages)."""
        return {
            "engine": self.engine,
            "status": self.status,
            "confidence": self.confidence,
            "duration_ms": self.duration_ms,
        }


@dataclass(slots=True)
class OcrPageResult:
    """Final OCR outcome for one candidate page."""

    page_no: int
    status: PageStatus
    engine: OcrEngine | None = None
    confidence: float | None = None
    structure_ok: bool | None = None
    text: str = ""
    tables: list[ParsedTable] = field(default_factory=list)
    attempts: list[OcrAttempt] = field(default_factory=list)

    @property
    def chain(self) -> list[dict[str, Any]]:
        return [attempt.chain_entry() for attempt in self.attempts]


@dataclass(slots=True)
class OcrOutcome:
    """All OCR work done for one document."""

    candidates: set[int] = field(default_factory=set)
    pages: dict[int, OcrPageResult] = field(default_factory=dict)

    @property
    def attempts(self) -> list[OcrAttempt]:
        return [attempt for page in self.pages.values() for attempt in page.attempts]


def is_ocr_candidate(text: str, has_image: bool) -> bool:
    """A page needs OCR when it has an image and less than :data:`MIN_TEXT_CHARS` of text.

    A short cover page without an image is deliberately left alone (edge case: it has a text layer).
    """
    return has_image and len(text.strip()) < MIN_TEXT_CHARS


def run_ocr_chain(
    pdf_bytes: bytes, pages: list[ParsedPage], *, threshold: float | None = None, allow_mineru: bool = True
) -> OcrOutcome:
    """Run MinerU OCR for the whole document, then Docling + EasyOCR per page that MinerU could not read."""
    if threshold is None:
        threshold = get_settings().ocr_confidence_threshold

    image_pages = _image_page_numbers(pdf_bytes)
    candidates = {page.page_no for page in pages if is_ocr_candidate(page.text, page.page_no in image_pages)}
    outcome = OcrOutcome(candidates=candidates)
    if not candidates:
        return outcome

    started = time.monotonic()
    mineru_pages: dict[int, EnginePage] = {}
    mineru_error: str | None = None
    try:
        if allow_mineru:
            mineru_pages = _call_mineru_ocr(pdf_bytes)
        else:
            mineru_error = "private_local_only"
    except Exception as exc:  # any MinerU failure degrades to Docling + EasyOCR
        mineru_error = _error_code(exc)
        logger.warning("mineru OCR unavailable: {}", mineru_error)
    mineru_duration = _elapsed_ms(started)

    for page_no in sorted(candidates):
        result = OcrPageResult(page_no=page_no, status="needs_manual")
        engine_page = mineru_pages.get(page_no)
        if engine_page is not None:
            structure_ok = table_structure_ok(engine_page.tables)
            result.attempts.append(
                OcrAttempt(
                    page_no=page_no,
                    engine="mineru",
                    status="ok",
                    confidence=engine_page.confidence,
                    duration_ms=mineru_duration,
                    table_structure_ok=structure_ok,
                )
            )
            _apply_engine_page(result, engine_page, "mineru", structure_ok, threshold)
            outcome.pages[page_no] = result
            continue

        result.attempts.append(
            OcrAttempt(
                page_no=page_no,
                engine="mineru",
                status="failed" if allow_mineru else "skipped",
                confidence=None,
                duration_ms=mineru_duration,
                table_structure_ok=None,
                error=mineru_error or "no_text",
            )
        )
        started = time.monotonic()
        try:
            engine_page = _easyocr_page(pdf_bytes, page_no)
        except Exception as exc:  # both engines failed -> the page needs a human
            result.attempts.append(
                OcrAttempt(
                    page_no=page_no,
                    engine="easyocr",
                    status="failed",
                    confidence=None,
                    duration_ms=_elapsed_ms(started),
                    table_structure_ok=None,
                    error=_error_code(exc),
                )
            )
            logger.warning("OCR chain failed on page {}: {}", page_no, _error_code(exc))
        else:
            structure_ok = table_structure_ok(engine_page.tables)
            result.attempts.append(
                OcrAttempt(
                    page_no=page_no,
                    engine="easyocr",
                    status="ok",
                    confidence=engine_page.confidence,
                    duration_ms=_elapsed_ms(started),
                    table_structure_ok=structure_ok,
                )
            )
            _apply_engine_page(result, engine_page, "easyocr", structure_ok, threshold)
        outcome.pages[page_no] = result

    return outcome


def apply_ocr(parsed: ParsedDoc, outcome: OcrOutcome) -> None:
    """Copy successful OCR output onto the parsed pages before sections/tables/chunks are built."""
    by_page = {page.page_no: page for page in parsed.pages}
    for page_no, result in outcome.pages.items():
        page = by_page.get(page_no)
        if page is None:  # pragma: no cover - the outcome is built from these pages
            continue
        page.status = result.status
        if result.status == "needs_manual":
            continue
        page.text = result.text
        page.tables = result.tables
        page.parser = "mineru" if result.engine == "mineru" else "docling"


def ocr_result_fields(outcome: OcrOutcome) -> dict[str, int]:
    """Optional ``parse.parse_document`` return fields; omitted entirely when no page needed OCR."""
    if not outcome.candidates:
        return {}
    return {
        "ocr_pages": len(outcome.candidates),
        "ocr_low_confidence": sum(1 for page in outcome.pages.values() if page.status == "low_confidence"),
        "ocr_failed": sum(1 for page in outcome.pages.values() if page.status == "needs_manual"),
    }


def table_structure_ok(tables: list[ParsedTable]) -> bool:
    """Every row of every OCR table must have the same number of columns (boundary condition 20)."""
    for table in tables:
        widths = {len(row) for row in table.cells if row}
        if len(widths) > 1:
            return False
    return True


def _apply_engine_page(
    result: OcrPageResult,
    engine_page: EnginePage,
    engine: OcrEngine,
    structure_ok: bool,
    threshold: float,
) -> None:
    result.engine = engine
    result.text = engine_page.text
    result.tables = engine_page.tables
    result.confidence = engine_page.confidence
    result.structure_ok = structure_ok
    result.status = _final_status(engine_page.confidence, structure_ok, threshold)


def _final_status(confidence: float, structure_ok: bool, threshold: float) -> PageStatus:
    if confidence < threshold or not structure_ok:
        return "low_confidence"
    return "ok"


def _elapsed_ms(started: float) -> int:
    return max(0, int((time.monotonic() - started) * 1000))


def _image_page_numbers(pdf_bytes: bytes) -> set[int]:
    with pymupdf.open(stream=pdf_bytes, filetype="pdf") as document:
        return {index for index, page in enumerate(document, start=1) if page.get_images(full=True)}


# ----------------------------------------------------------------------------------------------- MinerU


def _call_mineru_ocr(pdf_bytes: bytes) -> dict[int, EnginePage]:
    return call_with_breaker("mineru", _mineru_ocr_request, pdf_bytes)


def _mineru_ocr_request(pdf_bytes: bytes) -> dict[int, EnginePage]:
    """POST the document to MinerU in OCR mode and normalise its content list per page."""
    settings = get_settings()
    if settings.mineru_protocol == "cloud":
        return _mineru_pages({"content_list": mineru_cloud.parse_content_list(pdf_bytes, ocr=True)})
    if settings.mineru_protocol == "v1":
        # OCR requires the basic tier even if normal text-layer parsing uses flash.
        # Unsupported tables must not become successful OCR results.
        pages = _parse_with_mineru_v1(pdf_bytes, settings.mineru_url, "basic")
        return {
            page.page_no: EnginePage(
                page_no=page.page_no, text=page.text, tables=page.tables, confidence=UNSCORED_CONFIDENCE
            )
            for page in pages
            if page.status == "ok" and (page.text or page.tables)
        }
    url = f"{settings.mineru_url.rstrip('/')}/file_parse"
    timeout = httpx.Timeout(settings.http_read_timeout_s, connect=settings.http_connect_timeout_s)
    with httpx.Client(timeout=timeout) as client:
        response = client.post(
            url,
            files={"files": ("document.pdf", pdf_bytes, "application/pdf")},
            data={
                "backend": "pipeline",
                "return_content_list": "true",
                "ocr": "true",
                "parse_method": "ocr",
            },
        )
        response.raise_for_status()
        payload = response.json()
    return _mineru_pages(payload)


def _mineru_pages(payload: Any) -> dict[int, EnginePage]:
    content_list = _mineru_content_list(payload)
    if not content_list:
        raise ValueError("MinerU OCR response has no content_list")

    texts: dict[int, list[str]] = {}
    tables: dict[int, list[ParsedTable]] = {}
    scores: dict[int, list[float]] = {}
    for item in content_list:
        if not isinstance(item, dict):
            continue
        page_no = max(1, int(item.get("page_idx", 0) or 0) + 1)
        if str(item.get("type", "text")) == "table":
            cells = _html_table_to_cells(str(item.get("table_body", "")))
            if cells:
                tables.setdefault(page_no, []).append(
                    ParsedTable(page_no=page_no, cells=cells, header_rows=1)
                )
        text = content_item_text(item)
        if not text:
            continue
        texts.setdefault(page_no, []).append(text)
        confidence = _item_confidence(item)
        if confidence is not None:
            scores.setdefault(page_no, []).append(confidence)

    pages: dict[int, EnginePage] = {}
    for page_no in sorted(set(texts) | set(tables)):
        page_scores = scores.get(page_no, [])
        confidence = sum(page_scores) / len(page_scores) if page_scores else UNSCORED_CONFIDENCE
        pages[page_no] = EnginePage(
            page_no=page_no,
            text="\n".join(texts.get(page_no, [])),
            tables=tables.get(page_no, []),
            confidence=confidence,
        )
    return pages


def _mineru_content_list(payload: Any) -> list[Any]:
    if not isinstance(payload, dict):
        return []
    direct = payload.get("content_list")
    if isinstance(direct, list):
        return direct
    results = payload.get("results")
    if isinstance(results, dict):
        for result in results.values():
            if isinstance(result, dict) and isinstance(result.get("content_list"), list):
                return list(result["content_list"])
    return []


def _item_confidence(item: dict[str, Any]) -> float | None:
    for key in ("confidence", "score", "prob"):
        value = item.get(key)
        if value is None:
            continue
        try:
            return _normalise_confidence(float(value))
        except (TypeError, ValueError):
            continue
    return None


def _normalise_confidence(value: float) -> float:
    if 1.0 < value <= 100.0:
        value /= 100.0
    return min(max(value, 0.0), 1.0)


# --------------------------------------------------------------------------------------- EasyOCR + Docling


def _easyocr_page(pdf_bytes: bytes, page_no: int) -> EnginePage:
    """OCR one page: EasyOCR supplies the text and confidence, Docling the table structure."""
    image_bytes = _render_page(pdf_bytes, page_no)
    text, confidence = _easyocr_read(image_bytes)
    tables = _docling_tables(image_bytes, page_no)
    return EnginePage(page_no=page_no, text=text, tables=tables, confidence=confidence)


def _render_page(pdf_bytes: bytes, page_no: int) -> bytes:
    with pymupdf.open(stream=pdf_bytes, filetype="pdf") as document:
        page = document[page_no - 1]
        pixmap = page.get_pixmap(matrix=pymupdf.Matrix(OCR_ZOOM, OCR_ZOOM), alpha=False)
        return pixmap.tobytes("png")


def _docling_tables(image_bytes: bytes, page_no: int) -> list[ParsedTable]:
    """Best effort: a Docling failure must still leave EasyOCR text usable."""
    try:
        from docling.document_converter import DocumentConverter

        with tempfile.NamedTemporaryFile(suffix=".png") as handle:
            handle.write(image_bytes)
            handle.flush()
            converted = DocumentConverter().convert(handle.name)
        tables: list[ParsedTable] = []
        document = converted.document
        for item, _level in document.iterate_items():
            if str(getattr(item, "label", "")) != "table":
                continue
            export = getattr(item, "export_to_markdown", None)
            try:
                markdown = str(export(document)) if callable(export) else ""
            except Exception:  # a broken table export must not drop the page text
                markdown = ""
            cells = _markdown_table_to_cells(markdown)
            if cells:
                tables.append(ParsedTable(page_no=page_no, cells=cells, header_rows=1))
        return tables
    except Exception as exc:
        logger.warning("docling table detection failed on page {}: {}", page_no, type(exc).__name__)
        return []


@lru_cache(maxsize=1)
def _easyocr_reader() -> Any:
    """Create the EasyOCR reader once per process (model loading takes seconds).

    EasyOCR has no Metal backend and the OCR fallback runs in the container, so CPU is the safe default;
    CUDA is used when it is available.
    """
    import easyocr
    import torch

    return easyocr.Reader(["ch_sim", "en"], gpu=torch.cuda.is_available(), verbose=False)


def _easyocr_read(image_bytes: bytes) -> tuple[str, float]:
    results = _easyocr_reader().readtext(image_bytes)
    lines: list[str] = []
    confidences: list[float] = []
    for _bbox, text, confidence in results:
        value = str(text).strip()
        if not value:
            continue
        lines.append(value)
        confidences.append(_normalise_confidence(float(confidence)))
    if not lines:
        raise ValueError("EasyOCR found no text on the page")
    return "\n".join(lines), sum(confidences) / len(confidences)


# ------------------------------------------------------------------------------------------------ helpers


def _error_code(exc: Exception) -> str:
    if isinstance(exc, (httpx.TimeoutException, TimeoutError)):
        return "timeout"
    if isinstance(exc, NexusError):
        if exc.code == "UPSTREAM_UNAVAILABLE":
            return "circuit_open"
        return "upstream_error"
    if isinstance(exc, httpx.HTTPStatusError):
        return f"http_{exc.response.status_code}"
    if isinstance(exc, httpx.HTTPError):
        return "http_error"
    return type(exc).__name__.lower()


class _TableHTMLParser(HTMLParser):
    """Small ``table_body`` (HTML) -> rows parser; OCR servers do not agree on a Markdown dialect."""

    def __init__(self) -> None:
        super().__init__()
        self.rows: list[list[str]] = []
        self._row: list[str] | None = None
        self._cell: list[str] | None = None

    def handle_starttag(self, tag: str, _attrs: list[tuple[str, str | None]]) -> None:
        if tag == "tr":
            self._row = []
        elif tag in {"td", "th"}:
            self._cell = []

    def handle_data(self, data: str) -> None:
        if self._cell is not None:
            self._cell.append(data)

    def handle_endtag(self, tag: str) -> None:
        if tag in {"td", "th"} and self._row is not None and self._cell is not None:
            self._row.append(html.unescape(" ".join("".join(self._cell).split())))
            self._cell = None
        elif tag == "tr" and self._row is not None:
            if any(self._row):
                self.rows.append(self._row)
            self._row = None


def _html_table_to_cells(value: str) -> list[list[str]]:
    if not value.strip():
        return []
    parser = _TableHTMLParser()
    parser.feed(value)
    return parser.rows


def _markdown_table_to_cells(value: str) -> list[list[str]]:
    rows: list[list[str]] = []
    for line in value.splitlines():
        line = line.strip()
        if not line.startswith("|"):
            continue
        cells = [cell.strip() for cell in line.strip("|").split("|")]
        if not cells or all(set(cell) <= {"-", ":", " "} for cell in cells):
            continue
        rows.append(cells)
    return rows
