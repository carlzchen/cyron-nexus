"""Bounded, read-only text preview of generated DOCX/XLSX export items."""

from __future__ import annotations

import hashlib
from io import BytesIO
from xml.etree.ElementTree import Element, ParseError
from zipfile import BadZipFile, ZipFile

from defusedxml import ElementTree as ET
from defusedxml.common import DefusedXmlException

from nexus_common.errors import NexusError

MAX_ARCHIVE = 30 * 1024 * 1024
MAX_ITEM = 8 * 1024 * 1024
MAX_XML = 4 * 1024 * 1024
MAX_TEXT = 120_000
W = "{http://schemas.openxmlformats.org/wordprocessingml/2006/main}"
X = "{http://schemas.openxmlformats.org/spreadsheetml/2006/main}"


def _read(zipfile: ZipFile, name: str, limit: int) -> bytes:
    matches = [entry for entry in zipfile.infolist() if entry.filename == name]
    if len(matches) != 1 or matches[0].file_size > limit:
        raise NexusError("VALIDATION_ERROR", "preview file missing, ambiguous or too large")
    return zipfile.read(matches[0])


def _xml(data: bytes) -> Element:
    # Reject document type declarations and entities before XML parsing.
    upper = data.upper()
    if b"<!DOCTYPE" in upper or b"<!ENTITY" in upper:
        raise NexusError("VALIDATION_ERROR", "unsupported XML declaration in preview")
    try:
        return ET.fromstring(data)
    except (ParseError, DefusedXmlException) as exc:
        raise NexusError("VALIDATION_ERROR", "invalid preview document") from exc


def preview_item(archive: bytes, key: str, expected_sha256: str) -> tuple[str, bool, bool]:
    """Return (text, truncated, images_omitted); only the manifest-selected item is read."""
    if len(archive) > MAX_ARCHIVE:
        raise NexusError("VALIDATION_ERROR", "export archive too large to preview")
    try:
        with ZipFile(BytesIO(archive)) as outer:
            item = _read(outer, key, MAX_ITEM)
        if hashlib.sha256(item).hexdigest() != expected_sha256:
            raise NexusError("VALIDATION_ERROR", "preview item checksum mismatch")
        with ZipFile(BytesIO(item)) as document:
            if key.lower().endswith(".docx"):
                root = _xml(_read(document, "word/document.xml", MAX_XML))
                lines = [
                    "".join(node.text or "" for node in para.iter(W + "t")) for para in root.iter(W + "p")
                ]
                images = any(name.startswith("word/media/") for name in document.namelist())
            elif key.lower().endswith(".xlsx"):
                shared: list[str] = []
                if "xl/sharedStrings.xml" in document.namelist():
                    shared_root = _xml(_read(document, "xl/sharedStrings.xml", MAX_XML))
                    shared = [
                        "".join(node.text or "" for node in entry.iter(X + "t"))
                        for entry in shared_root.iter(X + "si")
                    ]
                sheets = sorted(
                    name
                    for name in document.namelist()
                    if name.startswith("xl/worksheets/sheet") and name.endswith(".xml")
                )
                if len(sheets) != 1:
                    raise NexusError("VALIDATION_ERROR", "only single-sheet workbook previews are supported")
                root = _xml(_read(document, sheets[0], MAX_XML))
                lines = []
                for row in root.iter(X + "row"):
                    cells = []
                    for cell in row.iter(X + "c"):
                        kind = cell.get("t")
                        value = cell.findtext(X + "v") or ""
                        if kind == "s":
                            try:
                                value = shared[int(value)]
                            except (ValueError, IndexError):
                                raise NexusError(
                                    "VALIDATION_ERROR", "invalid shared string in preview"
                                ) from None
                        elif kind == "inlineStr":
                            value = "".join(node.text or "" for node in cell.iter(X + "t"))
                        cells.append(value)
                    lines.append(" | ".join(cells))
                images = any(name.startswith("xl/media/") for name in document.namelist())
            else:
                raise NexusError("VALIDATION_ERROR", "unsupported preview file type")
    except (BadZipFile, KeyError, RuntimeError) as exc:
        raise NexusError("VALIDATION_ERROR", "invalid export archive") from exc
    text = "\n".join(line for line in lines if line)
    return text[:MAX_TEXT], len(text) > MAX_TEXT, images
