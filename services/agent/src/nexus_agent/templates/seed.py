"""Seed the four built-in working-paper templates into ``dd_templates`` (T98 / real-data F6).

The template assets under ``nexus_agent/templates/<code>/`` used to exist only on disk: nothing
wrote them to the database, so ``GET /templates`` always returned an empty page and the export
flow had no template to build.  ``seed_builtin_templates`` is called once from
``nexus_common.bootstrap`` (the compose ``migrate`` service) after migrations.

Rules:

* Built-in rows are platform rows: ``org_id IS NULL``.  ``GET /templates`` derives
  ``is_builtin=true`` from that (``services/gateway/src/nexus_gateway/routers/templates.py``).
* One row per ``(code, version)``, matching ``dd_templates_builtin_uq``.  Re-running the seed
  updates the row in place; a template version bump inserts a new row and leaves the old one
  alone, because exports reference immutable versions (``planning/data-model.md``).
* ``dd_templates.version`` is an ``integer`` column while ``mapping.yaml`` carries semver
  strings (``"1.0.0"``), so :func:`packed_version` packs the three components into one integer.
  Every semver component change therefore changes the stored version.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

from nexus_agent.templates import TemplateAsset, load_templates
from nexus_agent.templates.mapping import load_mapping
from nexus_common.context import task_context
from nexus_common.db import Repository, session_scope
from nexus_common.models import DdTemplate

ACTOR = "svc:bootstrap"
SOURCE_FILENAME = "template.docx"

#: Predicate of the partial unique index ``dd_templates_builtin_uq``; PostgreSQL only infers the
#: index for ``ON CONFLICT`` when the WHERE expressions match.
_BUILTIN_INDEX_WHERE = "org_id IS NULL AND is_deleted = 0"


class _TemplateRepository(Repository[DdTemplate]):
    model = DdTemplate


def packed_version(version: str) -> int:
    """Pack ``major.minor.patch`` into the integer ``dd_templates.version``.

    ``major * 10_000 + minor * 100 + patch``: each component gets two decimal digits, so any
    component bump produces a different integer (``1.0.0 -> 10000``, ``1.1.0 -> 10100``).
    """
    parts = version.split(".")
    if len(parts) != 3 or not all(part.isdigit() for part in parts):
        raise ValueError(f"template version must be semver X.Y.Z, got {version!r}")
    major, minor, patch = (int(part) for part in parts)
    if major > 99 or minor > 99 or patch > 99:
        raise ValueError(f"template version component must be 0..99, got {version!r}")
    packed = major * 10_000 + minor * 100 + patch
    if packed < 1:
        raise ValueError(f"template version must be at least 0.0.1, got {version!r}")
    return packed


def _object_key(code: str) -> str:
    """Built-ins have no MinIO object: the export builder renders them from the package assets."""
    return f"builtin/{code}/{SOURCE_FILENAME}"


def _values(asset: TemplateAsset) -> dict[str, Any]:
    mapping = load_mapping(asset.mapping_path)
    return {
        "org_id": None,
        "code": mapping.code,
        "kind": mapping.kind,
        "name": mapping.name,
        "version": packed_version(mapping.version),
        "docx_object_key": _object_key(mapping.code),
        "mapping_yaml": asset.mapping_path.read_text(encoding="utf-8"),
        "validation": {"ok": True, "errors": []},
        "placeholders": sorted(asset.placeholders),
        "status": "validated",
        "source_filename": SOURCE_FILENAME,
        "created_by": ACTOR,
        "updated_by": ACTOR,
    }


def seed_builtin_templates(root: Path | None = None) -> list[str]:
    """Upsert every built-in template; return ``["<code>@<version>", ...]``.

    ``root`` overrides the assets directory (used by the version-bump test); by default the
    registry under ``nexus_agent/templates/`` is used.  The function is idempotent: running it
    twice with the same assets leaves exactly one row per ``(code, version)``.
    """
    templates = load_templates(root)
    seeded: list[str] = []
    with task_context(None, ACTOR), session_scope(None) as session:
        repository = _TemplateRepository(session)
        for code in sorted(templates):
            values = _values(templates[code])
            repository.upsert(
                ["code", "version"],
                values,
                index_where=_BUILTIN_INDEX_WHERE,
                update_fields=[
                    "kind",
                    "name",
                    "docx_object_key",
                    "mapping_yaml",
                    "validation",
                    "placeholders",
                    "status",
                    "source_filename",
                    "updated_by",
                ],
            )
            seeded.append(f"{values['code']}@{values['version']}")
    return seeded


__all__ = ["ACTOR", "packed_version", "seed_builtin_templates"]
