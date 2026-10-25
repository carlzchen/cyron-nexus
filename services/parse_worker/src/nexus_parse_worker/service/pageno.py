"""Printed page number vs PDF page number offset (plan.md T10, borrowed from Footnote)."""

from __future__ import annotations

import re
import unicodedata
from collections import Counter

from nexus_parse_worker.service.parsers import ParsedDoc

_PAGE_NUMBER_PATTERNS = (
    re.compile(r"^[-—–－]?\s*(\d{1,4})\s*[-—–－]?$"),
    re.compile(r"^第\s*(\d{1,4})\s*页(?:\s*[/／]?\s*共\s*\d{1,4}\s*页)?$"),
    re.compile(r"^page\s*(\d{1,4})(?:\s*(?:/|of)\s*\d{1,4})?$", re.IGNORECASE),
    re.compile(r"^(\d{1,4})\s*[/／]\s*\d{1,4}$"),
)


def printed_page_offset(parsed: ParsedDoc) -> int | None:
    """Return ``printed_page_no - pdf_page_no`` using the most common footer number.

    Returns None when no printed page number can be recognised (0 is a real offset). Only the bottom lines of each page are
    inspected so that body numbers do not win.
    """
    offsets: list[int] = []
    for page in parsed.pages:
        lines = [line.strip() for line in page.text.splitlines() if line.strip()]
        for line in reversed(lines[-4:]):
            printed = _printed_number(line)
            if printed is not None:
                offsets.append(printed - page.page_no)
                break
    if not offsets:
        return None
    return Counter(offsets).most_common(1)[0][0]


def _printed_number(line: str) -> int | None:
    normalized = unicodedata.normalize("NFKC", line).strip()
    for pattern in _PAGE_NUMBER_PATTERNS:
        match = pattern.match(normalized)
        if match:
            return int(match.group(1))
    return None
