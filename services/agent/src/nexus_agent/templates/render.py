"""Render a built-in template with a context (preview + tests).

Production export assembly (T56) can call :func:`render_docx` or use docxtpl directly; the
placeholder grammar is standard Jinja, so both work.  Table bodies are generated programmatically
from ``mapping.yaml`` column defaults — they never come from the LLM (spec §15).

Placeholder grammar::

    {{ project.title }}
    {{ manifest.template_version }}
    {{ item["<code>"].body }}
    {{ item["<code>"].status }}
    {{ item["<code>"].reason }}

Bracket notation is used for item codes because SAC numbers contain hyphens and start with a digit;
``item.5-12-14-1.body`` is not a legal Jinja expression.
"""

from __future__ import annotations

import re
from collections.abc import Iterator, Mapping
from io import BytesIO
from typing import Any

from docx import Document
from docx.text.paragraph import Paragraph

from nexus_agent.templates.docx_utils import (
    PLACEHOLDER_RE,
    find_table_by_header,
    iter_paragraphs,
)
from nexus_agent.templates.mapping import TemplateMapping, load_mapping

_ITEM_PLACEHOLDER_RE = re.compile(r'^item\["([0-9a-z-]+)"\]\.(body|status|reason)$')

GLOBAL_PLACEHOLDERS = frozenset({"project.title", "manifest.template_version"})


class RenderError(ValueError):
    """Raised when the context does not satisfy the template mapping."""


def render_docx(template: Any, context: Mapping[str, Any]) -> bytes:
    """Render ``template`` (a ``TemplateAsset`` or a docx path) and return the docx bytes."""
    docx_path = getattr(template, "docx_path", template)
    mapping_path = getattr(template, "mapping_path", None)
    if mapping_path is None:
        raise RenderError("render_docx needs a TemplateAsset (docx_path + mapping_path)")
    mapping = load_mapping(mapping_path)
    return render_mapping(docx_path, mapping, context)


def render_mapping(docx_path: Any, mapping: TemplateMapping, context: Mapping[str, Any]) -> bytes:
    """Render a docx that is described by ``mapping`` with the given ``context``."""
    document = Document(str(docx_path))
    ctx = _prepare_context(mapping, context)

    for paragraph in _all_paragraphs(document):
        _fill_paragraph(paragraph, ctx)

    for item in mapping.items:
        if item.table is not None:
            _fill_table(document, item, ctx)

    buffer = BytesIO()
    document.save(buffer)
    return buffer.getvalue()


def render_text(text: str, context: Mapping[str, Any]) -> str:
    """Render placeholders inside a plain string (used by table cells and tests)."""

    def replace(match: re.Match[str]) -> str:
        return _resolve(match.group(1).strip(), context)

    return PLACEHOLDER_RE.sub(replace, text)


def _prepare_context(mapping: TemplateMapping, context: Mapping[str, Any]) -> dict[str, Any]:
    """Copy the context and apply mapping column defaults to table rows."""
    ctx: dict[str, Any] = dict(context)
    provided_items = context.get("item") or {}
    if not isinstance(provided_items, Mapping):
        raise RenderError("context['item'] must be a mapping")

    items: dict[str, dict[str, Any]] = {}
    for item in mapping.items:
        entry = provided_items.get(item.code) or {}
        if not isinstance(entry, Mapping):
            raise RenderError(f"context['item'][{item.code!r}] must be a mapping")
        normalised = dict(entry)
        if item.table is not None:
            normalised["rows"] = _normalise_rows(item, entry.get("rows"))
        items[item.code] = normalised
    ctx["item"] = items
    return ctx


def _normalise_rows(item: Any, rows: Any) -> list[dict[str, str]]:
    if rows is None:
        rows = []
    if not isinstance(rows, list):
        raise RenderError(f"context['item'][{item.code!r}]['rows'] must be a list")
    normalised: list[dict[str, str]] = []
    for row in rows:
        if not isinstance(row, Mapping):
            raise RenderError(f"context['item'][{item.code!r}]['rows'] entries must be mappings")
        values = {key: ("" if value is None else str(value)) for key, value in row.items()}
        for column in item.table.columns:
            if not values.get(column.key):
                values[column.key] = column.default or ""
        normalised.append(values)
    return normalised


def _resolve(placeholder: str, context: Mapping[str, Any]) -> str:
    if placeholder in GLOBAL_PLACEHOLDERS:
        section, field = placeholder.split(".", 1)
        block = context.get(section)
        if not isinstance(block, Mapping) or block.get(field) is None:
            raise RenderError(f"missing context value for {placeholder!r}")
        return str(block[field])

    match = _ITEM_PLACEHOLDER_RE.match(placeholder)
    if match is None:
        raise RenderError(f"unknown placeholder {placeholder!r}")
    code, field = match.groups()
    items = context.get("item")
    if not isinstance(items, Mapping) or code not in items:
        raise RenderError(f"missing context value for item {code!r}")
    entry = items[code]
    if not isinstance(entry, Mapping) or entry.get(field) is None:
        raise RenderError(f"missing context value for {placeholder!r}")
    return str(entry[field])


def _fill_paragraph(paragraph: Paragraph, context: Mapping[str, Any]) -> None:
    text = paragraph.text
    if "{{" not in text:
        return
    rendered = render_text(text, context)
    if paragraph.runs:
        paragraph.runs[0].text = rendered
        for run in paragraph.runs[1:]:
            run.text = ""
    else:  # pragma: no cover - generated templates always have runs
        paragraph.add_run(rendered)


def _fill_table(document: Any, item: Any, context: Mapping[str, Any]) -> None:
    table = find_table_by_header(document, item.table.labels)
    if table is None:
        raise RenderError(f"docx is missing the table for item {item.code!r} (header {item.table.labels!r})")
    rows = context["item"][item.code]["rows"]
    for values in rows:
        cells = table.add_row().cells
        for index, column in enumerate(item.table.columns):
            cells[index].text = values.get(column.key, "")


def _all_paragraphs(document: Any) -> Iterator[Paragraph]:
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


__all__ = ["GLOBAL_PLACEHOLDERS", "RenderError", "render_docx", "render_mapping", "render_text"]
