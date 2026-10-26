"""Spreadsheet readers for bank statements (csv / xlsx)."""

from __future__ import annotations

import csv
import io
import unicodedata
from dataclasses import dataclass
from typing import Any

from nexus_common.errors import NexusError

CSV_MIME_TYPES = frozenset({"text/csv", "application/csv", "text/plain"})
XLSX_MIME_TYPES = frozenset(
    {
        "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        "application/vnd.ms-excel",
    }
)
_CSV_EXTENSIONS = (".csv", ".txt")
_XLSX_EXTENSIONS = (".xlsx", ".xlsm")


@dataclass(frozen=True, slots=True)
class Sheet:
    rows: list[list[Any]]

    def is_empty(self) -> bool:
        return not any(any(cell not in (None, "") for cell in row) for row in self.rows)


def _kind(mime_type: str, filename: str) -> str:
    mime = (mime_type or "").split(";")[0].strip().lower()
    name = unicodedata.normalize("NFKC", filename or "").lower()
    if mime in CSV_MIME_TYPES or name.endswith(_CSV_EXTENSIONS):
        return "csv"
    if mime in XLSX_MIME_TYPES or name.endswith(_XLSX_EXTENSIONS):
        return "xlsx"
    raise NexusError(
        "UNSUPPORTED_FILE_TYPE",
        f"bank statements must be csv or xlsx, got {mime_type or filename or 'unknown'}",
    )


def read_sheet(data: bytes, *, mime_type: str = "", filename: str = "") -> Sheet:
    """Parse the first worksheet of a bank statement export."""
    kind = _kind(mime_type, filename)
    if kind == "csv":
        return Sheet(rows=_read_csv(data))
    return Sheet(rows=_read_xlsx(data))


def _decode(data: bytes) -> str:
    for encoding in ("utf-8-sig", "gb18030", "utf-16"):
        try:
            return data.decode(encoding)
        except UnicodeDecodeError:
            continue
    raise NexusError("UNSUPPORTED_FILE_TYPE", "cannot decode the statement: unknown text encoding")


def _read_csv(data: bytes) -> list[list[Any]]:
    text = _decode(data)
    rows: list[list[Any]] = []
    for row in csv.reader(io.StringIO(text)):
        rows.append(list(row))
    return rows


def _read_xlsx(data: bytes) -> list[list[Any]]:
    from openpyxl import load_workbook

    try:
        workbook = load_workbook(io.BytesIO(data), read_only=True, data_only=True)
    except Exception as exc:  # openpyxl raises a zoo of exceptions for corrupt files
        raise NexusError("UNSUPPORTED_FILE_TYPE", "cannot read the xlsx workbook") from exc
    try:
        if not workbook.worksheets:
            return []
        sheet = workbook.worksheets[0]
        return [list(row) for row in sheet.iter_rows(values_only=True)]
    finally:
        workbook.close()


__all__ = ["Sheet", "read_sheet"]
