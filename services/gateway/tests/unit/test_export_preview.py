"""Preview verifies item hashes and bounds before parsing generated Office files."""

import hashlib
from io import BytesIO
from zipfile import ZipFile

import pytest
from docx import Document
from openpyxl import Workbook

from nexus_common.errors import NexusError
from nexus_gateway.export_preview import preview_item


def wrap(name: str, payload: bytes) -> tuple[bytes, str]:
    buffer = BytesIO()
    with ZipFile(buffer, "w") as archive:
        archive.writestr(name, payload)
    return buffer.getvalue(), hashlib.sha256(payload).hexdigest()


def test_docx_preview_includes_paragraphs_and_table() -> None:
    doc = Document()
    doc.add_paragraph("这是未批准的草稿内容")
    table = doc.add_table(rows=1, cols=2)
    table.cell(0, 0).text = "股东"
    table.cell(0, 1).text = "35%"
    data = BytesIO()
    doc.save(data)
    archive, sha = wrap("item.docx", data.getvalue())
    text, truncated, images = preview_item(archive, "item.docx", sha)
    assert "这是未批准的草稿内容" in text
    assert "股东" in text
    assert "35%" in text
    assert not truncated
    assert not images


def test_xlsx_preview_includes_cells() -> None:
    workbook = Workbook()
    workbook.active.append(["名称", "数值"])
    workbook.active.append(["股东甲", 35])
    data = BytesIO()
    workbook.save(data)
    archive, sha = wrap("item.xlsx", data.getvalue())
    text, _, _ = preview_item(archive, "item.xlsx", sha)
    assert "名称 | 数值" in text
    assert "股东甲 | 35" in text


def test_preview_rejects_wrong_hash_and_duplicate_files() -> None:
    archive, _ = wrap("item.docx", b"fake")
    with pytest.raises(NexusError, match="checksum"):
        preview_item(archive, "item.docx", "0" * 64)
    buffer = BytesIO()
    with ZipFile(buffer, "w") as outer:
        outer.writestr("item.docx", b"a")
        with pytest.warns(UserWarning, match="Duplicate name"):
            outer.writestr("item.docx", b"b")
    with pytest.raises(NexusError, match="ambiguous"):
        preview_item(buffer.getvalue(), "item.docx", "0" * 64)


def test_preview_rejects_xml_entity_declarations() -> None:
    document = BytesIO()
    with ZipFile(document, "w") as inner:
        inner.writestr("word/document.xml", b'<!DOCTYPE x [<!ENTITY x "bad">]><x>&x;</x>')
    archive, sha = wrap("item.docx", document.getvalue())
    with pytest.raises(NexusError, match="unsupported XML"):
        preview_item(archive, "item.docx", sha)
