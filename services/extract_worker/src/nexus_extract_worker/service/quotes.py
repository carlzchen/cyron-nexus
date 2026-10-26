"""引用校验（spec 11.2；data-model.md#facts.verify_status）。

规范化（NFKC、去空白、统一引号）后在标注页逐字查找；允许跨相邻两页拼接。
文本层：逐字通过 → `verified`，否则 `unverified`（显示但不参与规则）。
OCR 页：逐字不通过但 `rapidfuzz.fuzz.partial_ratio ≥ 90` → `verified_fuzzy`（参与规则），
`similarity` 只在 fuzzy 时有值。
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import Any, Literal, NamedTuple

from rapidfuzz import fuzz

from nexus_extract_worker.service.normalize import normalize_text

__all__ = ["FUZZY_THRESHOLD", "QuoteCheck", "VerifyStatus", "pages_with_tables", "verify_quote"]

VerifyStatus = Literal["verified", "verified_fuzzy", "unverified"]

#: spec 11.2：OCR 页相似度阈值（0–1）。
FUZZY_THRESHOLD = 0.90


class QuoteCheck(NamedTuple):
    """校验结果；既可按 `status, similarity = ...` 解包，也可按属性读取。"""

    status: VerifyStatus
    similarity: float | None = None


def verify_quote(
    quote: str,
    pages: Mapping[int, str],
    page_start: int,
    page_end: int | None = None,
    ocr: bool = False,
) -> QuoteCheck:
    """校验引用是否出现在 `page_start`..`page_end` 的原文里。

    `page_end` 缺省等于 `page_start`；引用最多跨相邻两页（facts 表 CHECK
    `page_end - page_start <= 1`），更宽的页码范围只取前两页，不会跨过中间页拼接。
    `ocr` 只对该事实所在页为 OCR 页时为 True：此时逐字不通过才启用 fuzzy 兜底。
    """
    if page_end is None:
        page_end = page_start
    if page_end < page_start:
        page_start, page_end = page_end, page_start

    normalized_quote = normalize_text(quote or "")
    if not normalized_quote:
        return QuoteCheck("unverified", None)

    window = _window_text(pages, page_start, page_end)
    if not window:
        return QuoteCheck("unverified", None)

    if normalized_quote in window:
        return QuoteCheck("verified", None)
    if not ocr:
        return QuoteCheck("unverified", None)

    similarity = round(fuzz.partial_ratio(normalized_quote, window) / 100, 3)
    if similarity >= FUZZY_THRESHOLD:
        return QuoteCheck("verified_fuzzy", similarity)
    return QuoteCheck("unverified", None)


def _window_text(pages: Mapping[int, str], page_start: int, page_end: int) -> str:
    """拼接窗口内的页面文本（已规范化）；缺失页跳过，最多两页。"""
    last = min(page_end, page_start + 1)
    parts = [normalize_text(pages[page_no]) for page_no in range(page_start, last + 1) if page_no in pages]
    return "".join(parts)


def pages_with_tables(pages: Mapping[int, str], tables: Sequence[Any]) -> dict[int, str]:
    """Page text plus the text of the tables on that page, serialised like the extraction slices.

    The parser removes table regions from page text (they live in doc_tables), so a quote copied from a
    table slice (``cell | cell``) can only be verified against the table itself (X17).
    """
    out = dict(pages)
    for table in tables:
        cells = getattr(table, "cells", None) or []
        text = "\n".join(" | ".join(str(cell or "") for cell in row) for row in cells)
        if not text:
            continue
        start = int(table.page_start)
        end = int(getattr(table, "page_end", None) or start)
        for page_no in range(start, end + 1):
            out[page_no] = f"{out.get(page_no, '')}\n{text}"
    return out
