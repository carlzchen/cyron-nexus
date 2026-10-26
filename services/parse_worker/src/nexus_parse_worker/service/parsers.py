"""PDF parsing with the MinerU -> Docling -> PyMuPDF fallback chain (plan.md T10)."""

from __future__ import annotations

import html
import tempfile
from dataclasses import dataclass, field
from html.parser import HTMLParser
from typing import Any, Literal

import httpx
import pymupdf
from loguru import logger

from nexus_common.config import get_settings
from nexus_common.resilience import call_with_breaker

ParserName = Literal["mineru", "docling", "pymupdf", "none"]
PageStatus = Literal["ok", "low_confidence", "needs_manual"]

MIN_TEXT_CHARS = 20


@dataclass(slots=True)
class ParsedTable:
    """A table as a rectangular list of cell strings, plus the number of header rows."""

    page_no: int
    cells: list[list[str]]
    header_rows: int = 1
    page_end: int | None = None


@dataclass(slots=True)
class ParsedPage:
    page_no: int
    text: str
    tables: list[ParsedTable] = field(default_factory=list)
    parser: ParserName = "none"
    status: PageStatus = "ok"


@dataclass(slots=True)
class OutlineEntry:
    level: int
    title: str
    page_no: int


@dataclass(slots=True)
class ParsedDoc:
    pages: list[ParsedPage] = field(default_factory=list)
    outline: list[OutlineEntry] = field(default_factory=list)


def parse_pdf(data: bytes) -> ParsedDoc:
    """Parse one PDF, recording the parser actually used for every page.

    MinerU is tried first, then Docling, then PyMuPDF. A text-less page that still contains an image
    is marked ``needs_manual`` (M1 has no OCR chain yet) and is not chunked later.
    """
    with pymupdf.open(stream=data, filetype="pdf") as doc:
        page_count = doc.page_count
        if page_count <= 0:
            return ParsedDoc()
        outline = _read_outline(doc)
        image_pages = {index for index, page in enumerate(doc, start=1) if page.get_images(full=True)}
        pages = _parse_with_fallback(data, doc, page_count)

    by_page = {page.page_no: page for page in pages if 1 <= page.page_no <= page_count}
    normalized: list[ParsedPage] = []
    for page_no in range(1, page_count + 1):
        page = by_page.get(page_no) or ParsedPage(page_no=page_no, text="", parser=pages_parser(pages))
        status: PageStatus = page.status
        if len(page.text.strip()) < MIN_TEXT_CHARS and page_no in image_pages:
            status = "needs_manual"
        normalized.append(
            ParsedPage(
                page_no=page.page_no,
                text=page.text,
                tables=page.tables,
                parser=page.parser,
                status=status,
            )
        )
    return ParsedDoc(pages=normalized, outline=outline)


def pages_parser(pages: list[ParsedPage]) -> ParserName:
    """The parser used by a non-empty result (used to fill in pages missing from a parser response)."""
    return pages[0].parser if pages else "none"


def _parse_with_fallback(data: bytes, doc: Any, page_count: int) -> list[ParsedPage]:
    try:
        pages = _call_mineru(data)
        if pages:
            return pages
        raise ValueError("MinerU returned no pages")
    except Exception as exc:  # any MinerU failure degrades to the next parser
        logger.warning("mineru parser unavailable: {}", type(exc).__name__)

    try:
        pages = _parse_with_docling(data, page_count)
        if pages:
            return pages
        raise ValueError("Docling returned no pages")
    except Exception as exc:  # any Docling failure degrades to PyMuPDF
        logger.warning("docling parser unavailable: {}", type(exc).__name__)

    return _parse_with_pymupdf(doc)


def _call_mineru(data: bytes) -> list[ParsedPage]:
    return call_with_breaker("mineru", _parse_with_mineru, data)


def _parse_with_mineru(data: bytes) -> list[ParsedPage]:
    settings = get_settings()
    url = f"{settings.mineru_url.rstrip('/')}/file_parse"
    timeout = httpx.Timeout(settings.http_read_timeout_s, connect=settings.http_connect_timeout_s)
    with httpx.Client(timeout=timeout) as client:
        response = client.post(
            url,
            files={"files": ("document.pdf", data, "application/pdf")},
            data={"backend": "pipeline", "return_content_list": "true"},
        )
        response.raise_for_status()
        payload = response.json()

    content_list = _mineru_content_list(payload)
    if not content_list:
        raise ValueError("MinerU response has no content_list")

    texts: dict[int, list[str]] = {}
    tables: dict[int, list[ParsedTable]] = {}
    for item in content_list:
        if not isinstance(item, dict):
            continue
        page_no = max(1, int(item.get("page_idx", 0) or 0) + 1)
        item_type = str(item.get("type", "text"))
        if item_type == "table":
            cells = _html_table_to_cells(str(item.get("table_body", "")))
            if cells:
                tables.setdefault(page_no, []).append(
                    ParsedTable(page_no=page_no, cells=cells, header_rows=1)
                )
            continue
        text = str(item.get("text", "") or "").strip()
        if text:
            texts.setdefault(page_no, []).append(text)

    page_numbers = sorted(set(texts) | set(tables))
    return [
        ParsedPage(
            page_no=page_no,
            text="\n".join(texts.get(page_no, [])),
            tables=tables.get(page_no, []),
            parser="mineru",
            status="ok",
        )
        for page_no in page_numbers
    ]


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


def _parse_with_docling(data: bytes, page_count: int) -> list[ParsedPage]:
    from docling.document_converter import DocumentConverter

    with tempfile.NamedTemporaryFile(suffix=".pdf") as handle:
        handle.write(data)
        handle.flush()
        result = DocumentConverter().convert(handle.name)

    document = result.document
    texts: dict[int, list[str]] = {}
    tables: dict[int, list[ParsedTable]] = {}
    for item, _level in document.iterate_items():
        page_no = 1
        provenance = getattr(item, "prov", None) or []
        if provenance:
            page_no = max(1, int(getattr(provenance[0], "page_no", 1) or 1))
        text = str(getattr(item, "text", "") or "").strip()
        if text:
            texts.setdefault(page_no, []).append(text)
        if str(getattr(item, "label", "")) == "table":
            export = getattr(item, "export_to_markdown", None)
            try:
                markdown = str(export(document)) if callable(export) else ""
            except Exception:  # table export must not kill the page
                markdown = ""
            cells = _markdown_table_to_cells(str(markdown))
            if cells:
                tables.setdefault(page_no, []).append(
                    ParsedTable(page_no=page_no, cells=cells, header_rows=1)
                )

    return [
        ParsedPage(
            page_no=page_no,
            text="\n".join(texts.get(page_no, [])),
            tables=tables.get(page_no, []),
            parser="docling",
            status="ok",
        )
        for page_no in range(1, page_count + 1)
    ]


def _parse_with_pymupdf(doc: Any) -> list[ParsedPage]:
    pages: list[ParsedPage] = []
    for page_no, page in enumerate(doc, start=1):
        tables, table_rects = _tables_from_page(page, page_no)
        pages.append(
            ParsedPage(
                page_no=page_no,
                text=_text_excluding_tables(page, table_rects),
                tables=tables,
                parser="pymupdf",
                status="ok",
            )
        )
    return pages


def _tables_from_page(page: Any, page_no: int) -> tuple[list[ParsedTable], list[Any]]:
    try:
        finder = page.find_tables()
    except Exception:  # table detection is best-effort
        return [], []
    tables: list[ParsedTable] = []
    rects: list[Any] = []
    found = list(getattr(finder, "tables", []))
    words = page.get_text("words") if found else []
    for table in found:
        try:
            extracted = _table_rows(page, table, words)
        except Exception as exc:  # one broken table must not drop the rest
            logger.warning("table extraction failed: {}", type(exc).__name__)
            continue
        cells = _rectangular_cells(extracted)
        if not cells:
            continue
        header_rows = max(1, int(getattr(table, "header_rows", 0) or 0))
        tables.append(ParsedTable(page_no=page_no, cells=cells, header_rows=header_rows))
        rects.append(pymupdf.Rect(table.bbox))
    return tables, rects


def _table_rows(page: Any, table: Any, words: list[Any] | None = None) -> list[list[Any]]:
    """Cell text rebuilt from the page's words in reading order, assigned to cells by bbox.

    ``Table.extract()`` re-sorts characters and, on real prospectuses, moves every punctuation mark to the end
    of the cell ("1,500.00" -> "150000 , ."), corrupting amounts and ratios (X18). ``get_text("words")`` keeps
    each word intact; it is read once per page (clipping per cell re-processed the whole page for every cell
    and made a 400-page prospectus take hours). Falls back to ``extract()`` without cell geometry.
    """
    rows = getattr(table, "rows", None)
    if not rows:
        return list(table.extract())
    if words is None:
        words = page.get_text("words")
    out: list[list[Any]] = []
    for row in rows:
        cells: list[Any] = []
        for cell in row.cells:
            if not cell:
                cells.append(None)
                continue
            x0, y0, x1, y1 = cell
            inside = [w for w in words if x0 <= (w[0] + w[2]) / 2 <= x1 and y0 <= (w[1] + w[3]) / 2 <= y1]
            inside.sort(key=lambda w: (w[5], w[6], w[7]))  # block, line, word number = reading order
            cells.append(" ".join(str(w[4]) for w in inside))
        out.append(cells)
    return out


def _rectangular_cells(rows: list[list[Any]]) -> list[list[str]]:
    """Normalise a table and drop all-empty rows/columns (line detection can emit zero-width columns)."""
    cleaned = [[_clean_cell(cell) for cell in row] for row in rows if row]
    cleaned = [row for row in cleaned if any(row)]
    if not cleaned:
        return []
    width = max(len(row) for row in cleaned)
    padded = [row + [""] * (width - len(row)) for row in cleaned]
    keep = [index for index in range(width) if any(row[index] for row in padded)]
    return [[row[index] for index in keep] for row in padded]


def _text_excluding_tables(page: Any, table_rects: list[Any]) -> str:
    if not table_rects:
        return str(page.get_text("text") or "")
    parts: list[str] = []
    for block in page.get_text("blocks"):
        if len(block) < 7 or int(block[6]) != 0:
            continue
        block_rect = pymupdf.Rect(block[0], block[1], block[2], block[3])
        if any(block_rect.intersects(rect) for rect in table_rects):
            continue
        text = str(block[4]).strip()
        if text:
            parts.append(text)
    return "\n".join(parts)


def _read_outline(doc: Any) -> list[OutlineEntry]:
    try:
        toc = doc.get_toc(simple=True)
    except Exception:  # a broken outline must not break parsing
        return []
    entries: list[OutlineEntry] = []
    for row in toc:
        if len(row) < 3:
            continue
        level, title, page_no = int(row[0]), str(row[1]).strip(), int(row[2])
        if page_no < 1 or not title:
            continue
        entries.append(OutlineEntry(level=max(1, min(level, 6)), title=title, page_no=page_no))
    return entries


def _clean_cell(value: Any) -> str:
    if value is None:
        return ""
    return " ".join(str(value).split())


class _TableHTMLParser(HTMLParser):
    def __init__(self) -> None:
        super().__init__()
        self.rows: list[list[str]] = []
        self._row: list[str] | None = None
        self._cell: list[str] | None = None

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag == "tr":
            self._row = []
        elif tag in {"td", "th"}:
            self._cell = []

    def handle_data(self, data: str) -> None:
        if self._cell is not None:
            self._cell.append(data)

    def handle_endtag(self, tag: str) -> None:
        if tag in {"td", "th"} and self._row is not None and self._cell is not None:
            self._row.append(_clean_cell(html.unescape("".join(self._cell))))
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
    parser.close()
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
