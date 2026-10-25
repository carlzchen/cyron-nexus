"""抽取切片规划（spec 11.3；chunks 只存检索切片，抽取切片运行时现切）。

规则：按章节 kind 路由；按段落边界切；相邻切片重叠约 10%；**表格永远不从中间截断**，
超预算的长表按行切并每块重复表头；单个超长段落按句子切。
"""

from __future__ import annotations

import math
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, replace
from typing import Any, Protocol

__all__ = [
    "ExtractChunk",
    "PageLike",
    "SectionLike",
    "TableLike",
    "plan_extraction_chunks",
]

#: 相邻切片重叠比例（spec 11.3.4：约 10%）。
_OVERLAP_DIVISOR = 10
_SENTENCE_RE = re.compile(r"(?<=[。！？；;!?])|\n")
_PARAGRAPH_RE = re.compile(r"\n\s*\n")
#: 与 nexus_common.llm.count_tokens 的 M1 口径一致：CJK 一字 1 token，其余 4 字符 1 token 向上取整。
_CJK_RE = re.compile(r"[\u3040-\u30ff\u3400-\u4dbf\u4e00-\u9fff\uf900-\ufaff\uac00-\ud7af]")


class PageLike(Protocol):
    """pages 表一行（只用到页码与文本）。"""

    page_no: int
    text: str


class SectionLike(Protocol):
    """sections 表一行（SectionNode 的字段子集）。"""

    ordinal: int
    kind: str
    start_page: int
    end_page: int


class TableLike(Protocol):
    """doc_tables 表一行。"""

    page_start: int
    header_rows: int
    cells: Sequence[Sequence[str]]


@dataclass(slots=True, frozen=True)
class ExtractChunk:
    """一个抽取切片的输入；`ordinal` 在整份文档内递增。"""

    ordinal: int
    section_ordinal: int
    section_path: str
    section_kind: str
    page_start: int
    page_end: int
    is_table: bool
    text: str
    token_count: int
    table_ordinal: int | None = None
    row_start: int | None = None
    row_end: int | None = None


@dataclass(slots=True, frozen=True)
class _Block:
    page_no: int
    page_end: int
    text: str
    tokens: int
    is_table: bool = False
    table_ordinal: int | None = None
    row_start: int | None = None
    row_end: int | None = None


def plan_extraction_chunks(
    sections: Sequence[SectionLike],
    pages: Mapping[int, str] | Sequence[PageLike],
    tables: Sequence[TableLike],
    kind: str,
    budget: int,
) -> list[ExtractChunk]:
    """把 `kind` 章节按 `budget`（输入 token 预算）切成抽取切片。

    `kind` 可以是单个 section kind、逗号分隔的多个 kind，或 `"*"`/`"all"` 表示全部章节。
    """
    if budget < 1:
        raise ValueError("budget must be a positive token count")
    page_map = _page_map(pages)

    chunks: list[ExtractChunk] = []
    covered: set[int] = set()
    ordinal = 0
    for section in _select_sections(sections, kind):
        section_pages = [page for page in range(section.start_page, section.end_page + 1) if page in page_map]
        if section_pages and all(page in covered for page in section_pages):
            continue  # 父章节已覆盖的页码，避免子章节重复送模型
        covered.update(section_pages)

        section_path = _attr(section, "path", "") or _attr(section, "title", "")
        for group in _pack(_section_blocks(section, page_map, tables, budget), budget):
            text = "\n".join(block.text for block in group)
            table_block = group[0] if len(group) == 1 and group[0].is_table else None
            chunks.append(
                ExtractChunk(
                    ordinal=ordinal,
                    section_ordinal=section.ordinal,
                    section_path=str(section_path),
                    section_kind=str(_attr(section, "kind", "")),
                    page_start=min(block.page_no for block in group),
                    page_end=max(block.page_end for block in group),
                    is_table=table_block is not None,
                    text=text,
                    token_count=_tokens(text),
                    table_ordinal=table_block.table_ordinal if table_block else None,
                    row_start=table_block.row_start if table_block else None,
                    row_end=table_block.row_end if table_block else None,
                )
            )
            ordinal += 1
    return chunks


def _select_sections(sections: Sequence[SectionLike], kind: str) -> list[SectionLike]:
    wanted = {part.strip() for part in kind.split(",") if part.strip()}
    selected = [
        section
        for section in sections
        if not wanted or "*" in wanted or "all" in wanted or str(_attr(section, "kind", "")) in wanted
    ]
    return sorted(selected, key=lambda section: section.ordinal)


def _page_map(pages: Mapping[int, str] | Sequence[PageLike]) -> dict[int, str]:
    if isinstance(pages, Mapping):
        return {int(page_no): text for page_no, text in pages.items()}
    return {int(page.page_no): page.text for page in pages}


def _section_blocks(
    section: SectionLike,
    page_map: Mapping[int, str],
    tables: Sequence[TableLike],
    budget: int,
) -> list[_Block]:
    tables_by_page: dict[int, list[TableLike]] = {}
    for table in tables:
        section_ordinal = getattr(table, "section_ordinal", None)
        if section_ordinal is not None and int(section_ordinal) != section.ordinal:
            continue
        page_no = int(table.page_start)
        if section.start_page <= page_no <= section.end_page:
            tables_by_page.setdefault(page_no, []).append(table)

    blocks: list[_Block] = []
    for page_no in range(section.start_page, section.end_page + 1):
        text = page_map.get(page_no)
        if text:
            blocks.extend(_text_blocks(text, page_no, budget))
        for table in sorted(tables_by_page.pop(page_no, []), key=lambda item: getattr(item, "ordinal", 0)):
            blocks.extend(_table_blocks(table, budget))
    return blocks


def _text_blocks(text: str, page_no: int, budget: int) -> list[_Block]:
    blocks: list[_Block] = []
    for paragraph in _PARAGRAPH_RE.split(text):
        paragraph = paragraph.strip()
        if not paragraph:
            continue
        block = _Block(page_no=page_no, page_end=page_no, text=paragraph, tokens=_tokens(paragraph))
        blocks.extend(_split_text_block(block, budget))
    return blocks


def _split_text_block(block: _Block, budget: int) -> list[_Block]:
    """超预算段落按句子切；单句仍超预算时按字符硬切（只对文本，绝不对表格）。"""
    if block.tokens <= budget:
        return [block]

    pieces: list[_Block] = []
    buffer = ""
    for sentence in (part for part in _SENTENCE_RE.split(block.text) if part and part.strip()):
        if buffer and _tokens(buffer + sentence) > budget:
            pieces.append(replace(block, text=buffer, tokens=_tokens(buffer)))
            buffer = sentence
        else:
            buffer += sentence
    if buffer:
        pieces.append(replace(block, text=buffer, tokens=_tokens(buffer)))

    result: list[_Block] = []
    for piece in pieces:
        if piece.tokens <= budget:
            result.append(piece)
        else:
            result.extend(_hard_split(piece, budget))
    return result or [block]


def _hard_split(block: _Block, budget: int) -> list[_Block]:
    pieces: list[_Block] = []
    buffer = ""
    for char in block.text:
        if buffer and _tokens(buffer + char) > budget:
            pieces.append(replace(block, text=buffer, tokens=_tokens(buffer)))
            buffer = char
        else:
            buffer += char
    if buffer:
        pieces.append(replace(block, text=buffer, tokens=_tokens(buffer)))
    return pieces


def _table_blocks(table: TableLike, budget: int) -> list[_Block]:
    """表格整块入切片；超预算按行切，每块重复表头，行永远不被截断。"""
    cells = [
        [str(cell).replace("\n", " ").strip() for cell in row] for row in getattr(table, "cells", ()) or ()
    ]
    header_rows = int(getattr(table, "header_rows", 1) or 0)
    if cells:
        header = [" | ".join(row) for row in cells[:header_rows]]
        rows = [" | ".join(row) for row in cells[header_rows:]]
    else:
        markdown = str(getattr(table, "markdown", "") or "")
        header = []
        rows = [line.rstrip() for line in markdown.splitlines() if line.strip()]
    if not rows:
        return []

    page_start = int(table.page_start)
    page_end = int(getattr(table, "page_end", page_start) or page_start)
    ordinal = getattr(table, "ordinal", None)

    blocks: list[_Block] = []
    start = 0
    while start < len(rows):
        end = start
        while end < len(rows):
            candidate = "\n".join([*header, *rows[start : end + 1]])
            if end > start and _tokens(candidate) > budget:
                break
            end += 1
        text = "\n".join([*header, *rows[start:end]])
        blocks.append(
            _Block(
                page_no=page_start,
                page_end=page_end,
                text=text,
                tokens=_tokens(text),
                is_table=True,
                table_ordinal=int(ordinal) if ordinal is not None else None,
                row_start=start,
                row_end=end,
            )
        )
        start = end
    return blocks


def _pack(blocks: Sequence[_Block], budget: int) -> list[list[_Block]]:
    """贪心装片；表格块独占切片（避免和正文混在一起被误切）。"""
    groups: list[list[_Block]] = []
    current: list[_Block] = []
    current_tokens = 0
    for block in blocks:
        if block.is_table:
            if current:
                groups.append(current)
                current, current_tokens = [], 0
            groups.append([block])
            continue
        if current and current_tokens + block.tokens > budget:
            groups.append(current)
            tail = _overlap_tail(current, budget)
            if tail and sum(item.tokens for item in tail) + block.tokens <= budget:
                current = list(tail)
                current_tokens = sum(item.tokens for item in current)
            else:
                current, current_tokens = [], 0
        current.append(block)
        current_tokens += block.tokens
    if current:
        groups.append(current)
    return groups


def _overlap_tail(blocks: Sequence[_Block], budget: int) -> list[_Block]:
    """上一片末尾的正文块作为下一片的上下文重叠（约 10% 预算，至少带上最后一段）。

    表格不重叠（行会被重复抽取）；整片只有一块时不重复，否则会把整片原样再送一次。
    """
    if len(blocks) < 2:
        return []
    overlap_budget = max(1, budget // _OVERLAP_DIVISOR)
    tail: list[_Block] = []
    for block in reversed(blocks):
        if block.is_table:
            break
        tail.insert(0, block)
        if sum(item.tokens for item in tail) >= overlap_budget:
            break
    return tail


def _tokens(text: str) -> int:
    """M1 的估算口径（与 `nexus_common.llm.count_tokens` 相同）。

    这里自己算而不是调 nexus-common：抽取核心必须是纯函数，且不依赖其它任务的模块是否已实现。
    """
    cjk = len(_CJK_RE.findall(text))
    return cjk + math.ceil((len(text) - cjk) / 4)


def _attr(obj: Any, name: str, default: Any) -> Any:
    return getattr(obj, name, default)
