"""Retrieval chunks: about 500 tokens, paragraph boundaries, tables never cut mid-row (plan.md T10)."""

from __future__ import annotations

import re
from dataclasses import dataclass, field

import jieba

from nexus_common.llm import count_tokens
from nexus_parse_worker.service.parsers import ParsedDoc, ParsedTable
from nexus_parse_worker.service.sections import SectionNode

RETRIEVAL_TOKEN_BUDGET = 500
_COUNT_MODEL_NAME = "deepseek-flash"
_SENTENCE_SPLIT_RE = re.compile(r"(?<=[。！？!?；;])")


@dataclass(slots=True)
class ChunkSpec:
    ordinal: int
    section_ordinal: int | None
    page_start: int
    page_end: int
    is_table: bool
    text: str
    token_count: int
    bm25_tokens: str


@dataclass(slots=True)
class _DraftChunk:
    section_ordinal: int | None
    page_start: int
    page_end: int
    is_table: bool
    text: str = ""
    parts: list[str] = field(default_factory=list)

    def text_for_size(self) -> str:
        return "\n\n".join(self.parts)


def make_retrieval_chunks(parsed: ParsedDoc, sections: list[SectionNode]) -> list[ChunkSpec]:
    """Split a parsed document into retrieval chunks for BM25 + bge-m3.

    Text is packed by paragraph up to ``RETRIEVAL_TOKEN_BUDGET``. Tables are separate chunks; a table
    that exceeds the budget is split by data row, repeating its header in every piece. Pages marked
    ``needs_manual`` produce no chunks at all.
    """
    if not parsed.pages:
        return []

    page_section = _page_section_map(sections)
    drafts: list[_DraftChunk] = []
    current: _DraftChunk | None = None

    def flush() -> None:
        nonlocal current
        if current is not None and current.parts:
            current.text = "\n\n".join(current.parts).strip()
            if current.text:
                drafts.append(current)
        current = None

    for page in sorted(parsed.pages, key=lambda item: item.page_no):
        if page.status == "needs_manual":
            flush()
            continue

        section_ordinal = page_section.get(page.page_no)
        if current is not None and current.section_ordinal != section_ordinal:
            flush()

        for unit in _text_units(page.text):
            unit_tokens = _count_tokens(unit)
            if current is not None and _count_tokens(current.text_for_size()) + unit_tokens > (
                RETRIEVAL_TOKEN_BUDGET
            ):
                flush()
            if current is None:
                current = _DraftChunk(
                    section_ordinal=section_ordinal,
                    page_start=page.page_no,
                    page_end=page.page_no,
                    is_table=False,
                )
            current.parts.append(unit)
            current.page_end = page.page_no

        if page.tables:
            flush()
            for table in page.tables:
                drafts.extend(_table_drafts(table, section_ordinal))

    flush()
    return [
        ChunkSpec(
            ordinal=index,
            section_ordinal=draft.section_ordinal,
            page_start=draft.page_start,
            page_end=draft.page_end,
            is_table=draft.is_table,
            text=draft.text,
            token_count=_count_tokens(draft.text),
            bm25_tokens=_bm25_tokens(draft.text),
        )
        for index, draft in enumerate(drafts)
    ]


def _page_section_map(sections: list[SectionNode]) -> dict[int, int]:
    mapping: dict[int, int] = {}
    for section in sorted(sections, key=lambda item: item.ordinal):
        for page_no in range(section.start_page, section.end_page + 1):
            mapping[page_no] = section.ordinal
    return mapping


def _text_units(text: str) -> list[str]:
    units: list[str] = []
    for block in re.split(r"\n{2,}", text):
        block = block.strip()
        if not block:
            continue
        if _count_tokens(block) <= RETRIEVAL_TOKEN_BUDGET:
            units.append(block)
        else:
            units.extend(_split_oversized(block))
    return units


def _split_oversized(text: str) -> list[str]:
    pieces: list[str] = []
    buffer = ""
    for sentence in _SENTENCE_SPLIT_RE.split(text):
        if not sentence:
            continue
        if _count_tokens(sentence) > RETRIEVAL_TOKEN_BUDGET:
            if buffer:
                pieces.append(buffer)
                buffer = ""
            pieces.extend(_split_by_chars(sentence))
        elif buffer and _count_tokens(buffer + sentence) > RETRIEVAL_TOKEN_BUDGET:
            pieces.append(buffer)
            buffer = sentence
        else:
            buffer += sentence
    if buffer:
        pieces.append(buffer)
    return pieces


def _split_by_chars(text: str) -> list[str]:
    pieces: list[str] = []
    buffer = ""
    for char in text:
        if buffer and _count_tokens(buffer + char) > RETRIEVAL_TOKEN_BUDGET:
            pieces.append(buffer)
            buffer = char
        else:
            buffer += char
    if buffer:
        pieces.append(buffer)
    return pieces


def _table_drafts(table: ParsedTable, section_ordinal: int | None) -> list[_DraftChunk]:
    rows = _rectangular_rows(table.cells)
    if not rows:
        return []
    header_rows = max(1, min(table.header_rows, len(rows)))
    header = rows[:header_rows]
    body = rows[header_rows:]
    page_end = table.page_end or table.page_no

    def draft(row_group: list[list[str]]) -> _DraftChunk:
        text = _render_table(header, row_group)
        return _DraftChunk(
            section_ordinal=section_ordinal,
            page_start=table.page_no,
            page_end=page_end,
            is_table=True,
            text=text,
            parts=[text],
        )

    full = draft(body)
    if _count_tokens(full.text) <= RETRIEVAL_TOKEN_BUDGET or not body:
        return [full]

    drafts: list[_DraftChunk] = []
    group: list[list[str]] = []
    for row in body:
        candidate = [*group, row]
        if group and _count_tokens(_render_table(header, candidate)) > RETRIEVAL_TOKEN_BUDGET:
            drafts.append(draft(group))
            group = [row]
        else:
            group = candidate
    if group:
        drafts.append(draft(group))
    return drafts


def _rectangular_rows(cells: list[list[str]]) -> list[list[str]]:
    rows = [[_clean_cell(cell) for cell in row] for row in cells if row]
    if not rows:
        return []
    width = max(len(row) for row in rows)
    return [row + [""] * (width - len(row)) for row in rows]


def _render_table(header: list[list[str]], body: list[list[str]]) -> str:
    lines: list[str] = []
    for index, row in enumerate(header):
        lines.append(_markdown_row(row))
        if index == len(header) - 1:
            lines.append(_markdown_row(["---"] * len(row)))
    for row in body:
        lines.append(_markdown_row(row))
    return "\n".join(lines)


def _markdown_row(row: list[str]) -> str:
    return "| " + " | ".join(cell.replace("|", "\\|") for cell in row) + " |"


def _clean_cell(value: object) -> str:
    return " ".join(str(value or "").split())


def _count_tokens(text: str) -> int:
    if not text:
        return 0
    try:
        return int(count_tokens(text, _COUNT_MODEL_NAME))
    except NotImplementedError:
        # nexus_common.llm is a parallel wave-1 task; its documented M1 formula is used until then.
        return _estimate_tokens(text)


def _estimate_tokens(text: str) -> int:
    cjk = 0
    other = 0
    for char in text:
        code = ord(char)
        if 0x3400 <= code <= 0x4DBF or 0x4E00 <= code <= 0x9FFF or 0xF900 <= code <= 0xFAFF:
            cjk += 1
        else:
            other += 1
    return cjk + (other + 3) // 4


def _bm25_tokens(text: str) -> str:
    return " ".join(token for token in jieba.lcut(text) if token.strip())
