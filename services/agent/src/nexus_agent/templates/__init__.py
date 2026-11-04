"""Registry of the four built-in bottom-working-paper templates.

Each template directory contains a ``template.docx`` (docxtpl placeholders) and a
``mapping.yaml``.  ``TEMPLATES`` is loaded lazily so that ``build.py`` can regenerate the docx
files before any of them exist.
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Any

from nexus_agent.templates.docx_utils import extract_placeholders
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

GLOBAL_PLACEHOLDERS: frozenset[str] = frozenset({"project.title", "manifest.template_version"})


class TemplateAssetError(ValueError):
    """Raised when a template asset (docx + mapping) is internally inconsistent."""


@dataclass(frozen=True)
class TemplateAsset:
    """A docx template together with its validated mapping."""

    code: str
    kind: str
    docx_path: Path
    mapping_path: Path
    placeholders: set[str]
    items: list[TemplateItem]


def load_asset(code: str, root: Path | None = None) -> TemplateAsset:
    """Load one template directory and verify docx placeholders against the mapping."""
    directory = (root or TEMPLATES_DIR) / code
    docx_path = directory / "template.docx"
    mapping_path = directory / "mapping.yaml"
    if not docx_path.is_file():
        raise TemplateAssetError(f"{code}: missing {docx_path.name}")
    mapping: TemplateMapping = load_mapping(mapping_path)
    if mapping.code != code:
        raise TemplateAssetError(f"{mapping_path}: code {mapping.code!r} does not match directory {code!r}")
    placeholders = extract_placeholders(docx_path)
    items = list(mapping.items)
    _check_placeholders(mapping_path, placeholders, items)
    return TemplateAsset(
        code=mapping.code,
        kind=mapping.kind,
        docx_path=docx_path,
        mapping_path=mapping_path,
        placeholders=placeholders,
        items=items,
    )


def load_templates(root: Path | None = None) -> dict[str, TemplateAsset]:
    """Load all built-in templates keyed by code."""
    return {code: load_asset(code, root) for code in BUILTIN_CODES}


def get_templates() -> dict[str, TemplateAsset]:
    """Return the singleton registry, loading it on first use."""
    global _TEMPLATES
    if _TEMPLATES is None:
        _TEMPLATES = load_templates()
    return _TEMPLATES


def _check_placeholders(mapping_path: Path, placeholders: set[str], items: list[TemplateItem]) -> None:
    expected = set(GLOBAL_PLACEHOLDERS)
    for item in items:
        expected.update({item.body, item.status_placeholder, item.reason_placeholder})
    missing = expected - placeholders
    unmapped = placeholders - expected
    if missing or unmapped:
        raise TemplateAssetError(
            f"{mapping_path}: docx placeholders do not match the mapping "
            f"(missing={sorted(missing)}, unmapped={sorted(unmapped)})"
        )


_TEMPLATES: dict[str, TemplateAsset] | None = None

TEMPLATES: dict[str, TemplateAsset]


def __getattr__(name: str) -> Any:
    if name == "TEMPLATES":
        return get_templates()
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


__all__ = [
    "BUILTIN_CODES",
    "GLOBAL_PLACEHOLDERS",
    "TEMPLATES",
    "TEMPLATES_DIR",
    "TemplateAsset",
    "TemplateAssetError",
    "TemplateItem",
    "get_templates",
    "load_asset",
    "load_templates",
]
