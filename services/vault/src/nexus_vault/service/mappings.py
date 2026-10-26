"""Built-in bank statement column mappings (``services/vault/src/nexus_vault/mappings/*.yaml``).

Each template is a YAML file with the column names of one bank export and the date formats it uses.
Templates are upserted into ``bank_statement_mappings`` with ``org_id IS NULL`` (builtin scope) on
first use, because ``bank_imports.mapping_id`` must point at a real row (contract
``BankImportResult.mapping_id``).
"""

from __future__ import annotations

import re
import unicodedata
import uuid
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path
from typing import Any

import yaml

from nexus_common.context import task_context
from nexus_common.db import session_scope
from nexus_vault.repo import BankStatementMappingRepo

TEMPLATES_DIR = Path(__file__).resolve().parents[1] / "mappings"
BUILTIN_ACTOR = "svc:vault"

#: Keys of ``columns`` that must be present for a mapping to be importable.
_AMOUNT_KEYS = ("amount", "direction_expr", "balance", "counterparty_name", "counterparty_account", "summary")
_WHITESPACE_RE = re.compile(r"\s+")


@dataclass(frozen=True, slots=True)
class MappingTemplate:
    bank_code: str
    name: str
    version: int
    mapping: dict[str, Any]


def header_text(value: Any) -> str:
    """Normalise one spreadsheet cell for header comparison (full-width -> ASCII, collapse spaces)."""
    if value is None:
        return ""
    text = unicodedata.normalize("NFKC", str(value))
    return _WHITESPACE_RE.sub("", text).strip().lower()


@lru_cache(maxsize=1)
def load_templates() -> tuple[MappingTemplate, ...]:
    """All built-in templates, sorted by bank_code so detection is deterministic."""
    templates: list[MappingTemplate] = []
    for path in sorted(TEMPLATES_DIR.glob("*.yaml")):
        with path.open(encoding="utf-8") as handle:
            document = yaml.safe_load(handle)
        if not isinstance(document, dict) or not isinstance(document.get("mapping"), dict):
            raise ValueError(f"invalid bank mapping template: {path}")
        templates.append(
            MappingTemplate(
                bank_code=str(document["bank_code"]),
                name=str(document["name"]),
                version=int(document.get("version", 1)),
                mapping=document["mapping"],
            )
        )
    return tuple(templates)


def template_by_code(bank_code: str) -> MappingTemplate | None:
    for template in load_templates():
        if template.bank_code == bank_code:
            return template
    return None


def required_headers(mapping: dict[str, Any]) -> list[str]:
    """Header names a sheet must contain for ``mapping`` to apply."""
    columns = mapping.get("columns")
    if not isinstance(columns, dict):
        return []
    names: list[str] = []
    for key, value in columns.items():
        if key in ("txn_at", *_AMOUNT_KEYS) and isinstance(value, str) and value.strip():
            names.append(value)
    debit_credit = mapping.get("debit_credit")
    if isinstance(debit_credit, dict):
        for value in debit_credit.values():
            if isinstance(value, str) and value.strip():
                names.append(value)
    return names


def _row_texts(row: list[Any]) -> set[str]:
    return {header_text(cell) for cell in row if header_text(cell)}


def find_header_row(rows: list[list[Any]], mapping: dict[str, Any], *, window: int = 5) -> int | None:
    """Index of the header row (skipping export title lines); the mapping's ``header_row`` is the start hint."""
    wanted = {header_text(name) for name in required_headers(mapping)}
    if not wanted:
        return None
    start = max(int(mapping.get("header_row", 1)) - 1, 0)
    for index in range(start, min(start + window, len(rows))):
        if wanted <= _row_texts(rows[index]):
            return index
    return None


def detect_template(rows: list[list[Any]]) -> tuple[MappingTemplate, int] | None:
    """Best matching built-in template and the header row it was found on, or None."""
    best: tuple[tuple[int, int], MappingTemplate, int] | None = None
    for order, template in enumerate(load_templates()):
        header = find_header_row(rows, template.mapping)
        if header is None:
            continue
        score = (len(required_headers(template.mapping)), -order)
        if best is None or score > best[0]:
            best = (score, template, header)
    if best is None:
        return None
    return best[1], best[2]


def ensure_builtin_mappings() -> dict[str, uuid.UUID]:
    """Upsert the built-in templates in a platform session (they are public rows) and return their ids."""
    ids: dict[str, uuid.UUID] = {}
    with task_context(None, BUILTIN_ACTOR), session_scope(None) as session:
        repo = BankStatementMappingRepo(session)
        for template in load_templates():
            row = repo.upsert(
                ["bank_code", "version"],
                {
                    "org_id": None,
                    "bank_code": template.bank_code,
                    "name": template.name,
                    "version": template.version,
                    "mapping": template.mapping,
                },
                index_where="org_id IS NULL AND is_deleted = 0",
            )
            ids[template.bank_code] = row.id
    return ids


def normalised_mapping(mapping: dict[str, Any]) -> dict[str, Any]:
    """Strip unknown keys so the JSON matches contracts/internal.yaml#BankColumnMappingIn."""
    allowed = {"header_row", "columns", "debit_credit", "date_formats", "amount_sign"}
    out: dict[str, Any] = {key: value for key, value in mapping.items() if key in allowed}
    if not isinstance(out.get("columns"), dict):
        out["columns"] = {}
    out.setdefault("header_row", 1)
    out.setdefault("amount_sign", "as_is")
    if out.get("debit_credit") in (None, {}):
        out.pop("debit_credit", None)
    return out


__all__ = [
    "BUILTIN_ACTOR",
    "MappingTemplate",
    "detect_template",
    "ensure_builtin_mappings",
    "find_header_row",
    "header_text",
    "load_templates",
    "normalised_mapping",
    "required_headers",
    "template_by_code",
]
