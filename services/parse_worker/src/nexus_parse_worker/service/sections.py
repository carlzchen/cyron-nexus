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
# Sub-headings under a chapter: 「四、 发行人股东及实际控制人情况」 and 「（一）控股股东」.
_LEVEL2_RE = re.compile(r"^([一二三四五六七八九十]{1,3})、\s*(\S.*)$")
_LEVEL3_RE = re.compile(r"^[（(]([一二三四五六七八九十]{1,3})[）)]\s*(\S.*)$")
_HEADING_MAX_LEN = 40
_SENTENCE_END = ("。", "；", "，", ";", ",")
_DIGITS = {"一": 1, "二": 2, "三": 3, "四": 4, "五": 5, "六": 6, "七": 7, "八": 8, "九": 9}


def _cn_ordinal(text: str) -> int | None:
    """一..九十九 as written in heading numbers; anything else (六六六) is not an ordinal."""
    if text == "十":
        return 10
    if "十" not in text:
        return _DIGITS.get(text) if len(text) == 1 else None
    tens, _, ones = text.partition("十")
    tens_value = 1 if tens == "" else _DIGITS.get(tens)
    ones_value = 0 if ones == "" else _DIGITS.get(ones)
    if tens_value is None or ones_value is None or len(tens) > 1 or len(ones) > 1:
        return None
    return tens_value * 10 + ones_value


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
    """Chapters (第X节) plus their 一、 / （一） sub-headings when the PDF has no bookmarks.

    Sub-headings must be numbered in sequence inside their parent; numbered body text such as
    commitment letters (「四、自本承诺函出具日起…」) breaks the sequence and is ignored.
    """
    nodes: list[SectionNode] = []
    chapter: SectionNode | None = None
    level2: SectionNode | None = None
    next_level2 = 1
    next_level3 = 1

    def add(level: int, title: str, page_no: int, parent: SectionNode | None) -> SectionNode:
        node = SectionNode(
            ordinal=len(nodes),
            level=level,
            title=title,
            path=f"{parent.path}/{title}" if parent else title,
            kind=classify_section(title),
            start_page=page_no,
            end_page=page_no,
            parent_ordinal=parent.ordinal if parent else None,
        )
        nodes.append(node)
        return node

    for page in sorted(parsed.pages, key=lambda item: item.page_no):
        for raw_line in page.text.splitlines():
            title = _DOT_LEADER_RE.sub("", raw_line.strip()).strip()
            if not title or len(title) > 120:
                continue
            if _CHAPTER_RE.match(title):
                chapter = add(1, title, page.page_no, None)
                level2, next_level2, next_level3 = None, 1, 1
                continue
            if chapter is None or len(title) > _HEADING_MAX_LEN or title.endswith(_SENTENCE_END):
                continue
            match = _LEVEL2_RE.match(title)
            if match and _cn_ordinal(match.group(1)) == next_level2:
                level2 = add(2, title, page.page_no, chapter)
                next_level2 += 1
                next_level3 = 1
                continue
            match = _LEVEL3_RE.match(title)
            if match and level2 is not None and _cn_ordinal(match.group(1)) == next_level3:
                add(3, title, page.page_no, level2)
                next_level3 += 1
    return nodes


def _fill_end_pages(nodes: list[SectionNode], page_count: int) -> None:
    for index, node in enumerate(nodes):
        next_start = page_count + 1
        for following in nodes[index + 1 :]:
            if following.level <= node.level:
                next_start = following.start_page
                break
        node.end_page = max(node.start_page, min(page_count, next_start - 1))
