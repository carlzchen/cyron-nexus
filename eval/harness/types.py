"""Shared value objects for the evaluation harness (T61).

The harness is deliberately framework-free: every suite runner is a pure function over
``EvalCase`` objects plus an injected :class:`EvalPorts`. Nothing here opens a database,
calls an LLM or touches the network, which is what lets CI score the checked-in datasets
without a stack.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from datetime import UTC, datetime
from decimal import Decimal
from typing import Any, Literal, TypedDict
from uuid import UUID


@dataclass(frozen=True)
class EvalCase:
    """One line of ``eval/datasets/<suite>/<version>/cases.jsonl``."""

    case_key: str
    input: dict[str, Any]
    expected: dict[str, Any] | None
    negative: bool
    tags: tuple[str, ...] = ()
    pending: bool = False
    note: str | None = None

    @property
    def scored(self) -> bool:
        """Pending cases are structural shells and never enter a metric."""
        return not self.pending

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> EvalCase:
        missing = {"case_key", "input", "expected", "negative", "tags"} - set(raw)
        if missing:
            raise ValueError(f"case is missing keys {sorted(missing)}")
        case_key = raw["case_key"]
        if not isinstance(case_key, str) or not case_key:
            raise ValueError("case_key must be a non-empty string")
        payload = raw["input"]
        if not isinstance(payload, dict):
            raise ValueError(f"{case_key}: input must be an object")
        tags = raw["tags"]
        if not isinstance(tags, list) or not all(isinstance(tag, str) for tag in tags):
            raise ValueError(f"{case_key}: tags must be a list of strings")
        pending = bool(raw.get("pending", False))
        expected = raw["expected"]
        if pending:
            if expected is not None:
                raise ValueError(f"{case_key}: a pending case must not carry a fake expected value")
        elif not isinstance(expected, dict) or not expected:
            raise ValueError(f"{case_key}: an annotated case needs a non-empty expected object")
        return cls(
            case_key=case_key,
            input=payload,
            expected=expected,
            negative=bool(raw["negative"]),
            tags=tuple(tags),
            pending=pending,
            note=raw.get("note"),
        )


@dataclass(frozen=True)
class CaseResult:
    """One row destined for ``eval_cases`` (also used by the JSON report)."""

    case_key: str
    expected: dict[str, Any] | None
    actual: dict[str, Any] | None
    passed: bool
    note: str | None = None

    def as_dict(self) -> dict[str, Any]:
        return {
            "case_key": self.case_key,
            "expected": self.expected,
            "actual": jsonable(self.actual),
            "passed": self.passed,
            "note": self.note,
        }


SuiteStatus = Literal["scored", "skipped"]


class EvalRunResult(TypedDict):
    """Return shape of ``nexus_agent.eval_runner.run_suite`` (a plain dict for Celery JSON)."""

    run_id: str
    suite: str
    status: str
    metrics: dict[str, Any]
    cases: int


@dataclass
class SuiteResult:
    """What a suite runner returns: metrics, per-case verdicts and human notes."""

    suite: str
    status: SuiteStatus
    metrics: dict[str, Any] = field(default_factory=dict)
    cases: list[CaseResult] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)

    @property
    def annotated_count(self) -> int:
        return len(self.cases)


def jsonable(value: Any) -> Any:
    """Convert Decimal/UUID/datetime to JSON-safe values before writing JSONB."""
    if isinstance(value, Decimal):
        return str(value)
    if isinstance(value, datetime):
        return value.astimezone(UTC).isoformat()
    if isinstance(value, dict):
        return {str(key): jsonable(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [jsonable(item) for item in value]
    if isinstance(value, UUID):
        return str(value)
    return value


def case_results_for_storage(results: list[CaseResult]) -> list[dict[str, Any]]:
    """Serialise case results once so the DB store and the CLI report agree."""
    return [result.as_dict() for result in results]


def dump_json(value: Any, *, indent: int | None = None) -> str:
    return json.dumps(jsonable(value), ensure_ascii=False, indent=indent, sort_keys=False)
