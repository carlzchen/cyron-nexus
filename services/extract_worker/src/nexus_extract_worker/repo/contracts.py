"""Access to the planner-owned contract assets (JSON schemas and prompt files)."""

from __future__ import annotations

import json
from functools import lru_cache
from pathlib import Path
from typing import Any

import yaml

from nexus_common import llm as common_llm

PROMPT_VERSION = "v2"  # v2 (X17): one call carries a batch of slices
DEFAULT_MODEL = "deepseek/deepseek-chat"
DEFAULT_CHUNK_BUDGET = 12000
DEFAULT_BATCH_INPUT_TOKENS = 4000
DEFAULT_BATCH_MAX_SLICES = 16


def repository_root() -> Path:
    """Locate the workspace root by walking up to the contract schema."""
    for parent in Path(__file__).resolve().parents:
        if (parent / "contracts" / "types" / "facts.schema.json").is_file():
            return parent
    raise RuntimeError("cannot locate contracts/types/facts.schema.json from extract worker")


@lru_cache(maxsize=1)
def facts_schema() -> dict[str, Any]:
    path = repository_root() / "contracts" / "types" / "facts.schema.json"
    with path.open(encoding="utf-8") as handle:
        document = json.load(handle)
    if not isinstance(document, dict):
        raise ValueError(f"invalid facts schema: {path}")
    return document


@lru_cache(maxsize=1)
def extraction_schema() -> dict[str, Any]:
    path = repository_root() / "contracts" / "types" / "llm" / "extraction.schema.json"
    with path.open(encoding="utf-8") as handle:
        document = json.load(handle)
    if not isinstance(document, dict):
        raise ValueError(f"invalid extraction schema: {path}")
    return document


def payload_schema(kind: str) -> dict[str, Any]:
    """The facts.schema.json subschema for one fact kind, with local $defs attached."""
    schema = facts_schema()
    definitions = schema.get("$defs")
    if not isinstance(definitions, dict) or kind not in definitions:
        raise ValueError(f"unknown fact kind in facts.schema.json: {kind!r}")
    return {
        "$schema": schema.get("$schema", "https://json-schema.org/draft/2020-12/schema"),
        "$defs": definitions,
        "$ref": f"#/$defs/{kind}",
    }


@lru_cache(maxsize=1)
def extract_route() -> tuple[str, int]:
    """Primary extract model and its input-token budget (planner-owned routes.yaml)."""
    routes_path = Path(common_llm.__file__).with_name("routes.yaml")
    try:
        with routes_path.open(encoding="utf-8") as handle:
            document = yaml.safe_load(handle)
        primary = document["purposes"]["extract"]["primary"]
        return str(primary["model"]), int(primary["chunk_budget_tokens"])
    except (OSError, KeyError, TypeError, ValueError):
        return DEFAULT_MODEL, DEFAULT_CHUNK_BUDGET


@lru_cache(maxsize=1)
def extract_batching() -> tuple[int, int]:
    """(input tokens, slice count) per extraction call from routes.yaml (X17)."""
    routes_path = Path(common_llm.__file__).with_name("routes.yaml")
    try:
        with routes_path.open(encoding="utf-8") as handle:
            primary = yaml.safe_load(handle)["purposes"]["extract"]["primary"]
        return int(primary["batch_input_tokens"]), int(primary["batch_max_slices"])
    except (OSError, KeyError, TypeError, ValueError):
        return DEFAULT_BATCH_INPUT_TOKENS, DEFAULT_BATCH_MAX_SLICES


def prompt_text(kind: str, version: str = PROMPT_VERSION) -> str:
    path = Path(__file__).resolve().parents[1] / "prompts" / "extract" / f"{kind}.{version}.md"
    return path.read_text(encoding="utf-8")
