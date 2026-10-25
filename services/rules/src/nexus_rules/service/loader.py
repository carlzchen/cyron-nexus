"""Rule set loading and schema validation (plan.md T12).

The definition format lives in ``contracts/types/ruleset.schema.json``; semantics live in
``services/rules/README.md``. Loading is a pure function: parse YAML, validate, convert to
immutable ``RuleSet``/``Rule`` objects. No database access here.
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Mapping
from dataclasses import dataclass, field
from decimal import Decimal, InvalidOperation
from functools import lru_cache
from pathlib import Path
from types import MappingProxyType
from typing import Any

import yaml
from jsonschema import Draft202012Validator
from jsonschema.exceptions import SchemaError, ValidationError

_SCHEMA_RELATIVE = Path("contracts/types/ruleset.schema.json")


@dataclass(frozen=True)
class Rule:
    """One rule from the rule set YAML."""

    id: str
    title: str
    explanation: str
    severity: str
    sac_refs: tuple[str, ...]
    executor: str
    params: Mapping[str, Any]
    requires_all: tuple[str, ...] = ()
    requires_any: tuple[str, ...] = ()
    allow_empty: tuple[str, ...] = ()


@dataclass(frozen=True)
class RuleSet:
    """A validated rule set definition."""

    code: str
    version: str
    jurisdiction: str
    description: str | None
    thresholds: Mapping[str, Decimal]
    rules: tuple[Rule, ...]
    sha256: str = field(default="", compare=False)

    def rule(self, rule_id: str) -> Rule:
        for r in self.rules:
            if r.id == rule_id:
                return r
        raise KeyError(rule_id)


def _find_schema_path() -> Path:
    """Locate the planner-owned schema file from the installed package.

    In the repository the package lives under ``services/rules/src``; the Docker image copies
    the repository to ``/app`` and installs the workspace packages editable, so walking the
    parents of this module finds ``contracts/types/ruleset.schema.json`` in both layouts.
    """
    for parent in Path(__file__).resolve().parents:
        candidate = parent / _SCHEMA_RELATIVE
        if candidate.is_file():
            return candidate
    raise ValueError(f"cannot locate {_SCHEMA_RELATIVE} above {Path(__file__).resolve()}")


@lru_cache(maxsize=1)
def _schema() -> dict[str, Any]:
    raw = json.loads(_find_schema_path().read_text(encoding="utf-8"))
    try:
        Draft202012Validator.check_schema(raw)
    except SchemaError as exc:  # pragma: no cover - the planner-owned schema is valid
        raise ValueError(f"invalid ruleset schema: {exc.message}") from exc
    return raw


def _to_decimal(value: Any) -> Decimal:
    if isinstance(value, Decimal):
        return value
    try:
        return Decimal(str(value))
    except (InvalidOperation, ValueError) as exc:
        raise ValueError(f"threshold is not a decimal: {value!r}") from exc


def _parse_rule(data: Mapping[str, Any]) -> Rule:
    return Rule(
        id=str(data["id"]),
        title=str(data["title"]),
        explanation=str(data["explanation"]),
        severity=str(data["severity"]),
        sac_refs=tuple(str(x) for x in data["sac_refs"]),
        executor=str(data["executor"]),
        params=MappingProxyType(dict(data["params"])),
        requires_all=tuple(str(x) for x in data.get("requires_all", [])),
        requires_any=tuple(str(x) for x in data.get("requires_any", [])),
        allow_empty=tuple(str(x) for x in data.get("allow_empty", [])),
    )


def load_ruleset(definition_yaml: str) -> RuleSet:
    """Parse, validate and convert a rule set YAML document.

    Raises ``ValueError`` for malformed YAML, schema violations and non-decimal thresholds.
    """
    try:
        data = yaml.safe_load(definition_yaml)
    except yaml.YAMLError as exc:
        raise ValueError(f"invalid ruleset YAML: {exc}") from exc
    if not isinstance(data, dict):
        raise ValueError("invalid ruleset: document must be a mapping")

    try:
        _schema_validator().validate(data)
    except ValidationError as exc:
        path = "/".join(str(p) for p in exc.absolute_path) or "<root>"
        raise ValueError(f"invalid ruleset at {path}: {exc.message}") from exc

    thresholds = {str(key): _to_decimal(value) for key, value in (data.get("thresholds") or {}).items()}
    return RuleSet(
        code=str(data["code"]),
        version=str(data["version"]),
        jurisdiction=str(data["jurisdiction"]),
        description=data.get("description"),
        thresholds=MappingProxyType(thresholds),
        rules=tuple(_parse_rule(raw) for raw in data["rules"]),
        sha256=hashlib.sha256(definition_yaml.encode("utf-8")).hexdigest(),
    )


def _schema_validator() -> Draft202012Validator:
    return Draft202012Validator(_schema())


def merge_thresholds(
    rule_set: RuleSet, overrides: Mapping[str, Decimal | str] | None = None
) -> dict[str, Decimal]:
    """Rule set thresholds overridden by ``org_settings.rule_threshold_overrides``."""
    merged = dict(rule_set.thresholds)
    for key, value in (overrides or {}).items():
        merged[str(key)] = _to_decimal(value)
    return merged
