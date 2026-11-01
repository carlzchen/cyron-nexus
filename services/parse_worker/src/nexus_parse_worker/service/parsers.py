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
from nexus_parse_worker.service import mineru_cloud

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


def parse_pdf(data: bytes, *, allow_remote: bool = True) -> ParsedDoc:
    """Parse one PDF, recording the parser actually used for every page.

    Digital PDFs (a text layer on most pages) are read with PyMuPDF; otherwise MinerU is tried
    first, then Docling, then PyMuPDF. A text-less page that still contains an image
    is marked ``needs_manual`` (M1 has no OCR chain yet) and is not chunked later.
    ``allow_remote=False`` (private documents) skips MinerU when it is the mineru.net cloud API.
    """
    with pymupdf.open(stream=data, filetype="pdf") as doc:
        page_count = doc.page_count
        if page_count <= 0:
            return ParsedDoc()
        outline = _read_outline(doc)
        image_pages = {index for index, page in enumerate(doc, start=1) if page.get_images(full=True)}
        pages = _parse_with_fallback(data, doc, page_count, allow_remote=allow_remote)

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


#: A page "has a text layer" with at least this many characters; when most pages do, the PDF is
#: digital and PyMuPDF's text is exact. Layout models (MinerU VLM) reflow it, drop headings into
#: table footnotes and differ run to run, so they are kept for scans (and the OCR chain).
_TEXT_LAYER_MIN_CHARS = 50
_TEXT_LAYER_MIN_RATIO = 0.8


def has_text_layer(doc: Any) -> bool:
    pages = doc.page_count
    with_text = sum(1 for page in doc if len(page.get_text("text").strip()) >= _TEXT_LAYER_MIN_CHARS)
    return pages > 0 and with_text >= _TEXT_LAYER_MIN_RATIO * pages


def _parse_with_fallback(
    data: bytes, doc: Any, page_count: int, *, allow_remote: bool = True
) -> list[ParsedPage]:
    if has_text_layer(doc):
        return _parse_with_pymupdf(doc)
    try:
        if not allow_remote and get_settings().mineru_protocol == "cloud":
            raise PermissionError("private document: cloud MinerU not allowed")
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


#: Layout furniture, not content: repeating it would break heading detection and quote checks.
_MINERU_SKIP_TYPES = frozenset({"page_number", "header", "footer", "page_footnote", "aside_text"})


def content_item_text(item: dict[str, Any]) -> str:
    """Readable text of one MinerU content_list item.

    The VLM backend often attaches nearby headings to a table or image (``table_footnote`` /
    ``table_caption``), e.g. 「八、 董事、监事、高级管理人员」 above the officer table, and emits
    bullet blocks as ``list_items``; reading only ``text`` silently dropped them.
    """
    if str(item.get("type", "text")) in _MINERU_SKIP_TYPES:
        return ""
    parts: list[str] = []
    for key in ("table_caption", "image_caption", "text", "list_items", "table_footnote", "image_footnote"):
        value = item.get(key)
        values = value if isinstance(value, list) else [value]
        parts.extend(str(entry).strip() for entry in values if isinstance(entry, str) and entry.strip())
    return "\n".join(parts)


def _call_mineru(data: bytes) -> list[ParsedPage]:
    return call_with_breaker("mineru", _parse_with_mineru, data)


def _parse_with_mineru(data: bytes) -> list[ParsedPage]:
    settings = get_settings()
    if settings.mineru_protocol == "v1":
        return _parse_with_mineru_v1(data, settings.mineru_url, settings.mineru_tier)
    payload: Any
    if settings.mineru_protocol == "cloud":
        payload = {"content_list": mineru_cloud.parse_content_list(data)}
    else:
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
        text = content_item_text(item)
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


class _ExpandedTableHTMLParser(HTMLParser):
    """Convert HTML cells into a grid, preserving merged-cell positions as blanks."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.rows: list[list[str]] = []
        self._occupied: dict[tuple[int, int], str] = {}
        self._row = -1
        self._cell: list[str] | None = None
        self._span = (1, 1)

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag == "tr":
            self._row += 1
        elif tag in {"td", "th"} and self._row >= 0:
            attributes = dict(attrs)
            try:
                colspan, rowspan = int(attributes.get("colspan") or 1), int(attributes.get("rowspan") or 1)
            except ValueError as exc:
                raise ValueError("MinerU V1 table has invalid spans") from exc
            if not (1 <= colspan <= 100 and 1 <= rowspan <= 100):
                raise ValueError("MinerU V1 table spans are out of range")
            self._span = (colspan, rowspan)
            self._cell = []
        elif tag == "br" and self._cell is not None:
            self._cell.append(" ")

    def handle_data(self, data: str) -> None:
        if self._cell is not None:
            self._cell.append(data)

    def handle_endtag(self, tag: str) -> None:
        if tag not in {"td", "th"} or self._cell is None:
            return
        column = 0
        while (self._row, column) in self._occupied:
            column += 1
        colspan, rowspan = self._span
        for row in range(self._row, self._row + rowspan):
            for col in range(column, column + colspan):
                if (row, col) in self._occupied:
                    raise ValueError("MinerU V1 table has overlapping spans")
                self._occupied[row, col] = (
                    _clean_cell("".join(self._cell)) if (row, col) == (self._row, column) else ""
                )
        self._cell = None

    def grid(self) -> list[list[str]]:
        if not self._occupied:
            return []
        height = max(row for row, _ in self._occupied) + 1
        width = max(col for _, col in self._occupied) + 1
        if height > self._row + 1 or width > 500:
            raise ValueError("MinerU V1 table has invalid dimensions")
        return [[self._occupied.get((row, col), "") for col in range(width)] for row in range(height)]


def _v1_table_cells(value: str) -> list[list[str]]:
    if value.lstrip().lower().startswith("<table"):
        parser = _ExpandedTableHTMLParser()
        parser.feed(value)
        parser.close()
        return parser.grid()
    return _markdown_table_cells(value)


def _markdown_table_cells(value: str) -> list[list[str]]:
    """Read simple Markdown tables; reject ambiguous rows instead of inventing cells."""
    rows: list[list[str]] = []
    for line in value.splitlines():
        line = line.strip()
        if not line.startswith("|") or not line.endswith("|") or "\\|" in line:
            return []
        cells = [cell.strip() for cell in line[1:-1].split("|")]
        if len(cells) < 2:
            return []
        if all(cell and set(cell) <= set(":- ") for cell in cells):
            continue
        if rows and len(cells) != len(rows[0]):
            return []
        rows.append(cells)
    return rows


def _parse_with_mineru_v1(data: bytes, base_url: str, tier: str) -> list[ParsedPage]:
    """Consume the local MinerU 4 structured-content response without hiding partial jobs."""
    settings = get_settings()
    timeout = httpx.Timeout(max(settings.http_read_timeout_s, 1200), connect=settings.http_connect_timeout_s)
    with httpx.Client(timeout=timeout, trust_env=False) as client:
        response = client.post(
            f"{base_url.rstrip('/')}/v1/file_parse",
            params={
                "tier": tier,
                "ocr_mode": "txt" if tier == "flash" else "auto",
                "output_formats": "structured_content",
                "wait_timeout": 1200,
            },
            files={"files": ("document.pdf", data, "application/pdf")},
        )
        response.raise_for_status()
        payload = response.json()
    if response.status_code != 200 or not isinstance(payload, dict) or payload.get("status") != "completed":
        raise ValueError("MinerU V1 did not complete the document")
    files = payload.get("files")
    if (
        not isinstance(files, list)
        or len(files) != 1
        or not isinstance(files[0], dict)
        or files[0].get("status") != "completed"
    ):
        raise ValueError("MinerU V1 file result is missing or incomplete")
    content = files[0].get("content", {}).get("structured_content", {})
    pages = content.get("pages") if isinstance(content, dict) else None
    if not isinstance(pages, list):
        raise ValueError("MinerU V1 structured pages missing")
    parsed: list[ParsedPage] = []
    for page in pages:
        if not isinstance(page, dict) or not isinstance(page.get("page_idx"), int):
            raise ValueError("MinerU V1 page index missing")
        page_no = page["page_idx"] + 1
        blocks = page.get("blocks")
        if not isinstance(blocks, list):
            raise ValueError("MinerU V1 page blocks missing")
        texts: list[str] = []
        tables: list[ParsedTable] = []
        needs_manual = False
        for block in blocks:
            if not isinstance(block, dict):
                continue
            kind, value = block.get("type"), block.get("content")
            if not isinstance(value, str):
                continue
            if kind == "table":
                try:
                    cells = _v1_table_cells(value)
                except ValueError:
                    cells = []
                if cells:
                    tables.append(ParsedTable(page_no=page_no, cells=cells))
                else:
                    # Preserve the source text and mark the page for review, rather than silently
                    # guessing column boundaries or discarding an otherwise valid document.
                    texts.append(value)
                    needs_manual = True
            elif kind not in {"image", "discarded"} and value.strip():
                texts.append(value.strip())
        parsed.append(
            ParsedPage(
                page_no=page_no,
                text="\n".join(texts),
                tables=tables,
                parser="mineru",
                status="needs_manual" if needs_manual else "ok",
            )
        )
    with pymupdf.open(stream=data, filetype="pdf") as pdf:
        expected = set(range(1, pdf.page_count + 1))
    if len(parsed) != len(expected) or {page.page_no for page in parsed} != expected:
        raise ValueError("MinerU V1 did not return every document page")
    return parsed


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
