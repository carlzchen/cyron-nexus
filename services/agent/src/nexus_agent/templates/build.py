"""Deterministic builder for the four built-in bottom-working-paper docx templates.

Run ``python -m nexus_agent.templates.build`` from the repo root (or ``python build.py`` from this
directory) to regenerate ``<code>/template.docx`` from ``<code>/mapping.yaml``.  The mapping is the
single source of truth: titles, placeholders and table headers are all derived from it, so a docx
cannot drift away from its mapping.

The generated docx only contains placeholders and headers.  No default conclusion text (in
particular no "未发现") is baked in: an empty rule result is written by the renderer as
"经核查未发现" (spec §7 edge case 11).
"""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path

from docx import Document
from docx.document import Document as DocumentType

from nexus_agent.templates.docx_utils import repeat_table_header
from nexus_agent.templates.mapping import TemplateItem, TemplateMapping, load_mapping

TEMPLATES_DIR = Path(__file__).resolve().parent
BUILTIN_CODES: tuple[str, ...] = (
    "sac_ipo",
    "cicpa_1323",
    "kyb_ubo",
    "generic_dd",
    "wolfsberg_kyc",
    "big4_kyc",
)
_FIXED_TIMESTAMP = datetime(2026, 1, 1, tzinfo=UTC)


def build_all(out_root: Path | None = None) -> list[Path]:
    """Build every built-in template into ``out_root`` and return the written docx paths."""
    target_root = out_root if out_root is not None else TEMPLATES_DIR
    written: list[Path] = []
    for code in BUILTIN_CODES:
        mapping = load_mapping(TEMPLATES_DIR / code / "mapping.yaml")
        target = target_root / code / "template.docx"
        target.parent.mkdir(parents=True, exist_ok=True)
        _build_document(mapping, target)
        written.append(target)
    return written


def _build_document(mapping: TemplateMapping, target: Path) -> None:
    document = Document()
    properties = document.core_properties
    properties.title = mapping.name
    properties.subject = f"{mapping.code} {mapping.version}"
    properties.author = "Cyron Nexus"
    properties.created = _FIXED_TIMESTAMP
    properties.modified = _FIXED_TIMESTAMP

    document.add_heading(mapping.name, level=0)
    document.add_paragraph("项目：{{ project.title }}")
    document.add_paragraph(f"模板编码：{mapping.code}　　模板版本：{{{{ manifest.template_version }}}}")
    if mapping.description:
        document.add_paragraph(mapping.description)

    for item in sorted(mapping.items, key=lambda entry: entry.sort_order):
        _append_item(document, item)

    document.save(str(target))


def _append_item(document: DocumentType, item: TemplateItem) -> None:
    document.add_heading(f"{item.code}　{item.title}", level=2)
    document.add_paragraph(f"{{{{ {item.body} }}}}")
    document.add_paragraph(
        f"状态：{{{{ {item.status_placeholder} }}}}　　缺失处理：{{{{ {item.reason_placeholder} }}}}"
    )
    if item.table is not None:
        table = document.add_table(rows=1, cols=len(item.table.columns))
        table.style = "Table Grid"
        header = table.rows[0]
        for index, column in enumerate(item.table.columns):
            header.cells[index].text = column.label
        repeat_table_header(header)


if __name__ == "__main__":
    for path in build_all():
        print(path)
