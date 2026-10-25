"""Section tree from PDF bookmarks, falling back to chapter-title detection (plan.md T10)."""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Literal

from nexus_parse_worker.service.parsers import OutlineEntry, ParsedDoc

SectionKind = Literal[
    "definitions",
    "shareholders",
    "officers",
    "subsidiaries",
    "related_parties",
    "customers_suppliers",
    "related_transactions",
    "cornerstone",
    "connected_transactions",
    "inquiry_question",
    "history_restructuring",
    "other",
]


@dataclass(slots=True)
class SectionNode:
    ordinal: int
    level: int
    title: str
    path: str
    kind: SectionKind
    start_page: int
    end_page: int
    parent_ordinal: int | None = None


# The chapter label itself is enough for the M1 heading detector. Arabic digits include full-width
# forms because Python's ``\d`` is Unicode-aware; Chinese numerals are listed explicitly.
_CHAPTER_RE = re.compile(
    r"^第\s*(?:[0-9０-９]+|[一二三四五六七八九十百千万零〇两]+)\s*(?:节|章|篇|部分)"
    r"\s*[、.．:：]?\s*(.*)$"
)
_DOT_LEADER_RE = re.compile(r"[.．·…]{3,}\s*\d+\s*$")
_CJK_NUMERALS = "零〇一二三四五六七八九十百千万两"


def classify_section(title: str) -> SectionKind:
    """Map a section title to the routing kind used by extract_worker."""
    text = title.strip()
    if re.search(rf"问题\s*(?:[0-9０-９]+|[{_CJK_NUMERALS}]+)", text):
        return "inquiry_question"
    if "释义" in text:
        return "definitions"
    if "关连交易" in text:
        return "connected_transactions"
    if "关联交易" in text:
        return "related_transactions"
    if "关联方" in text:
        return "related_parties"
    if "股本" in text or "股东" in text:
        return "shareholders"
    if "董事" in text or "监事" in text or "高级管理人员" in text:
        return "officers"
    if "客户" in text or "供应商" in text:
        return "customers_suppliers"
    if "子公司" in text:
        return "subsidiaries"
    if "基石" in text:
        return "cornerstone"
    if "历史沿革" in text or "重组" in text:
        return "history_restructuring"
    return "other"


def build_sections(parsed: ParsedDoc) -> list[SectionNode]:
    """Build the pre-order section tree, preferring the PDF outline over title scanning."""
    if parsed.outline:
        nodes = _sections_from_outline(parsed.outline)
    else:
        nodes = _sections_from_titles(parsed)
    if not nodes:
        return []
    page_count = max(len(parsed.pages), max(node.start_page for node in nodes))
    _fill_end_pages(nodes, page_count)
    return nodes


def _sections_from_outline(outline: list[OutlineEntry]) -> list[SectionNode]:
    nodes: list[SectionNode] = []
    stack: list[SectionNode] = []
    for entry in outline:
        while stack and stack[-1].level >= entry.level:
            stack.pop()
        parent = stack[-1] if stack else None
        path = f"{parent.path}/{entry.title}" if parent else entry.title
        node = SectionNode(
            ordinal=len(nodes),
            level=entry.level,
            title=entry.title,
            path=path,
            kind=classify_section(entry.title),
            start_page=entry.page_no,
            end_page=entry.page_no,
            parent_ordinal=parent.ordinal if parent else None,
        )
        nodes.append(node)
        stack.append(node)
    return nodes


def _sections_from_titles(parsed: ParsedDoc) -> list[SectionNode]:
    nodes: list[SectionNode] = []
    for page in sorted(parsed.pages, key=lambda item: item.page_no):
        for raw_line in page.text.splitlines():
            title = _DOT_LEADER_RE.sub("", raw_line.strip()).strip()
            if not title or len(title) > 120:
                continue
            match = _CHAPTER_RE.match(title)
            if not match:
                continue
            nodes.append(
                SectionNode(
                    ordinal=len(nodes),
                    level=1,
                    title=title,
                    path=title,
                    kind=classify_section(title),
                    start_page=page.page_no,
                    end_page=page.page_no,
                    parent_ordinal=None,
                )
            )
    return nodes


def _fill_end_pages(nodes: list[SectionNode], page_count: int) -> None:
    for index, node in enumerate(nodes):
        next_start = page_count + 1
        for following in nodes[index + 1 :]:
            if following.level <= node.level:
                next_start = following.start_page
                break
        node.end_page = max(node.start_page, min(page_count, next_start - 1))
