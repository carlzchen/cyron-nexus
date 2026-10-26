"""Locate planner-owned contract assets (JSON schemas, extraction prompts).

``scripts/`` is not a workspace package, so this module finds the repository root by walking up to
``contracts/types/facts.schema.json`` instead of importing service code.  This keeps the finetune scripts
runnable from a checkout where only ``uv sync --all-packages`` has been executed.
"""

from __future__ import annotations

import json
from functools import lru_cache
from pathlib import Path
from typing import Any

__all__ = [
    "PROMPT_VERSION",
    "extraction_schema",
    "facts_schema",
    "load_prompts",
    "payload_schema",
    "prompt_text",
    "repository_root",
]

#: Prompt files used by the extract worker (``<kind>.v2.md``, spec 11 / X17).
PROMPT_VERSION = "v2"
_PROMPT_DIR = Path("services/extract_worker/src/nexus_extract_worker/prompts/extract")


def repository_root(start: Path | None = None) -> Path:
    """Return the workspace root that contains ``contracts/types/facts.schema.json``."""
    current = (start or Path(__file__)).resolve()
    if current.is_file():
        current = current.parent
    for parent in (current, *current.parents):
        if (parent / "contracts" / "types" / "facts.schema.json").is_file():
            return parent
    raise FileNotFoundError(
        "cannot find contracts/types/facts.schema.json; run the script from inside the repository"
    )


def _read_json(path: Path) -> dict[str, Any]:
    with path.open(encoding="utf-8") as handle:
        document = json.load(handle)
    if not isinstance(document, dict):
        raise ValueError(f"schema is not a JSON object: {path}")
    return document


@lru_cache(maxsize=8)
def facts_schema(root: Path | None = None) -> dict[str, Any]:
    """``contracts/types/facts.schema.json`` (payload structures by kind)."""
    base = root or repository_root()
    return _read_json(base / "contracts" / "types" / "facts.schema.json")


@lru_cache(maxsize=8)
def extraction_schema(root: Path | None = None) -> dict[str, Any]:
    """``contracts/types/llm/extraction.schema.json`` (the one JSON object a model must return)."""
    base = root or repository_root()
    return _read_json(base / "contracts" / "types" / "llm" / "extraction.schema.json")


@lru_cache(maxsize=32)
def payload_schema(kind: str, root: Path | None = None) -> dict[str, Any]:
    """The facts payload schema for one kind, with local ``$defs`` attached."""
    schema = facts_schema(root)
    definitions = schema.get("$defs")
    if not isinstance(definitions, dict) or kind not in definitions:
        raise ValueError(f"unknown fact kind: {kind!r}")
    return {
        "$schema": schema.get("$schema", "https://json-schema.org/draft/2020-12/schema"),
        "$defs": definitions,
        "$ref": f"#/$defs/{kind}",
    }


def prompt_path(kind: str, version: str = PROMPT_VERSION, root: Path | None = None) -> Path:
    """Path of ``prompts/extract/<kind>.<version>.md`` for one fact kind."""
    if kind not in (facts_schema(root).get("$defs") or {}):
        raise ValueError(f"unknown fact kind: {kind!r}")
    return (root or repository_root()) / _PROMPT_DIR / f"{kind}.{version}.md"


def prompt_text(kind: str, version: str = PROMPT_VERSION, root: Path | None = None) -> str:
    path = prompt_path(kind, version, root)
    try:
        return path.read_text(encoding="utf-8")
    except FileNotFoundError as exc:  # pragma: no cover - packaging guard
        raise FileNotFoundError(f"missing extraction prompt for {kind!r}: {path}") from exc


def load_prompts(
    kinds: list[str] | tuple[str, ...] | set[str],
    version: str = PROMPT_VERSION,
    root: Path | None = None,
) -> dict[str, str]:
    """Load the system prompt for every kind that appears in the dataset."""
    return {kind: prompt_text(kind, version, root) for kind in sorted(set(kinds))}
