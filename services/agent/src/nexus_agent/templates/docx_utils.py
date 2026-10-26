"""Small python-docx helpers shared by the template builder, renderer and tests.

``extract_placeholders`` is the equivalent of docxtpl's
``DocxTemplate.get_undeclared_template_variables()`` for our placeholder grammar; docxtpl itself is
not a dependency of ``nexus-agent`` (see README.md), so we read the placeholders from the docx
paragraph text, which also handles a placeholder split over several runs.
"""

from __future__ import annotations

import re
from collections.abc import Iterator
from pathlib import Path
from typing import Any

from docx import Document
from docx.oxml import OxmlElement
from docx.oxml.ns import qn
from docx.table import Table
from docx.text.paragraph import Paragraph

PLACEHOLDER_RE = re.compile(r"\{\{\s*([^{}]+?)\s*\}\}")


def iter_paragraphs(container: Any) -> Iterator[Paragraph]:
    """Yield every paragraph, including paragraphs nested in tables and table cells."""
    yield from container.paragraphs
    for table in container.tables:
        for row in table.rows:
            for cell in row.cells:
                yield from iter_paragraphs(cell)


def iter_document_paragraphs(path: Path) -> Iterator[Paragraph]:
    """Yield body, header and footer paragraphs of a docx file."""
    document = Document(str(path))
    yield from iter_paragraphs(document)
    for section in document.sections:
        for part in (
            section.header,
            section.footer,
            section.first_page_header,
            section.first_page_footer,
            section.even_page_header,
            section.even_page_footer,
        ):
            yield from iter_paragraphs(part)


def extract_placeholders(path: Path) -> set[str]:
    """Return every ``{{ ... }}`` expression in the docx, without the braces."""
    found: set[str] = set()
    for paragraph in iter_document_paragraphs(path):
        for match in PLACEHOLDER_RE.finditer(paragraph.text):
            found.add(match.group(1).strip())
    return found


def document_text(path: Path) -> str:
    """Return the complete visible text of a docx (body + headers/footers)."""
    return "\n".join(paragraph.text for paragraph in iter_document_paragraphs(path))


def table_header_labels(table: Table) -> list[str]:
    """Header labels of a table as rendered by the builder (first row)."""
    if not table.rows:
        return []
    return [cell.text.strip() for cell in table.rows[0].cells]


def find_table_by_header(document: Any, labels: list[str]) -> Table | None:
    """Find the first table whose header row exactly matches ``labels``."""
    for table in document.tables:
        if table_header_labels(table) == labels:
            return table
    return None


def repeat_table_header(row: Any) -> None:
    """Mark a table row as a repeating header (Word ``w:tblHeader``).

    Word only repeats the header when the table breaks across a page and the first row carries
    this property; python-docx does not expose it, so the builder writes it straight into ``w:trPr``.
    """
    tr_pr = row._tr.get_or_add_trPr()
    if tr_pr.find(qn("w:tblHeader")) is None:
        tr_pr.append(OxmlElement("w:tblHeader"))


def cell_texts(row: Any) -> list[str]:
    """Cell texts of one table row (trimmed)."""
    return [cell.text.strip() for cell in row.cells]


__all__ = [
    "PLACEHOLDER_RE",
    "cell_texts",
    "document_text",
    "extract_placeholders",
    "find_table_by_header",
    "iter_document_paragraphs",
    "iter_paragraphs",
    "repeat_table_header",
    "table_header_labels",
]
