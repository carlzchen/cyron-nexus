"""One pure runner per evaluation suite (E1–E10).

Each runner receives ``cases`` (pending shells included, filtered inside) and an injected
:class:`~eval.harness.ports.EvalPorts`, and returns a :class:`~eval.harness.types.SuiteResult`.
No runner opens a socket, a database or a real LLM.
"""

from __future__ import annotations

import csv
import io
import re
from collections import defaultdict
from collections.abc import Sequence
from decimal import Decimal
from typing import Any

from .metrics import Confusion, average, character_accuracy, decimal_str, ratio, to_decimal
from .ports import EvalPorts
from .types import CaseResult, EvalCase, SuiteResult

IGNORED_EXPECTED_KEYS = {"note", "reason", "absence_reason"}
_NUMBER_RE = re.compile(r"^-?\d+(?:\.\d+)?$")


# --------------------------------------------------------------------------- helpers


def _scored(cases: Sequence[EvalCase]) -> list[EvalCase]:
    return [case for case in cases if case.scored]


def _expected(case: EvalCase) -> dict[str, Any]:
    return case.expected or {}


def _safe_call(function: Any, *args: Any) -> tuple[dict[str, Any], str | None]:
    """Call a port; convert an exception into a failed case instead of aborting the suite."""
    try:
        result = function(*args)
    except Exception as exc:
        return {"error": f"{type(exc).__name__}: {exc}"}, f"{type(exc).__name__}: {exc}"
    if not isinstance(result, dict):
        return {"error": "port did not return an object"}, "port did not return an object"
    return result, None


def _numeric_equal(left: Any, right: Any) -> bool | None:
    if isinstance(left, str) and isinstance(right, str):
        if _NUMBER_RE.fullmatch(left) and _NUMBER_RE.fullmatch(right):
            left_decimal, right_decimal = to_decimal(left), to_decimal(right)
            if left_decimal is not None and right_decimal is not None:
                return left_decimal == right_decimal
    return None


def _values_equal(left: Any, right: Any) -> bool:
    numeric = _numeric_equal(left, right)
    if numeric is not None:
        return numeric
    if isinstance(left, dict) and isinstance(right, dict):
        return left.keys() == right.keys() and all(_values_equal(left[key], right[key]) for key in left)
    if isinstance(left, list) and isinstance(right, list):
        return len(left) == len(right) and all(_values_equal(a, b) for a, b in zip(left, right, strict=True))
    return left == right


def _matches(expected: Any, actual: Any) -> bool:
    """Expected-key subset match; list order is irrelevant (UBO paths, cornerstone rows)."""
    if isinstance(expected, dict):
        if not isinstance(actual, dict):
            return False
        return all(
            key in IGNORED_EXPECTED_KEYS or _matches(value, actual.get(key))
            for key, value in expected.items()
        )
    if isinstance(expected, list):
        if not isinstance(actual, list) or len(expected) != len(actual):
            return False
        remaining = list(actual)
        for item in expected:
            for index, candidate in enumerate(remaining):
                if _matches(item, candidate):
                    remaining.pop(index)
                    break
            else:
                return False
        return True
    return _values_equal(expected, actual)


def _quote_status(actual: dict[str, Any]) -> bool:
    verified = actual.get("quote_verified")
    if isinstance(verified, bool):
        return verified
    status = actual.get("quote_status")
    return status in {"verified", "verified_fuzzy"}


def _table_shapes(rows: Any) -> list[tuple[int, int]]:
    shapes: list[tuple[int, int]] = []
    if not isinstance(rows, list):
        return shapes
    for row in rows:
        if not isinstance(row, dict):
            return shapes
        try:
            shapes.append((int(row["rows"]), int(row["cols"])))
        except (KeyError, TypeError, ValueError):
            return shapes
    return shapes


def _result(
    suite: str,
    metrics: dict[str, Any],
    cases: list[CaseResult],
    notes: list[str],
) -> SuiteResult:
    metrics["notes"] = notes
    return SuiteResult(suite=suite, status="scored", metrics=metrics, cases=cases, notes=notes)


# --------------------------------------------------------------------------- E1


class E1Runner:
    """Related-party identification: binary precision/recall against inquiry replies (SC-1)."""

    suite = "E1"

    def __init__(self, meta: dict[str, Any], config: dict[str, Any]) -> None:
        self.meta = meta
        self.config = config

    def run(self, cases: Sequence[EvalCase], ports: EvalPorts) -> SuiteResult:
        identify = ports.require("related_party")
        counts = Confusion()
        results: list[CaseResult] = []
        notes: list[str] = []
        for case in _scored(cases):
            expected = _expected(case)
            actual, error = _safe_call(identify, case)
            expected_related = bool(expected.get("related_party"))
            actual_related = bool(actual.get("related_party"))
            counts.add_binary(expected_related, actual_related)
            passed = expected_related == actual_related
            results.append(
                CaseResult(
                    case_key=case.case_key,
                    expected=expected,
                    actual=actual,
                    passed=passed,
                    note=error,
                )
            )
        metrics: dict[str, Any] = {
            "precision": None,
            "recall": None,
            "f1": None,
            **counts.metrics(notes),
            "confusion": counts.as_dict(),
            "scored_cases": len(results),
        }
        return _result(self.suite, metrics, results, notes)


# --------------------------------------------------------------------------- E2


class E2Runner:
    """Field-level extraction: P/R/F1 plus quote verification pass rate (SC-2, SC-3)."""

    suite = "E2"

    def __init__(self, meta: dict[str, Any], config: dict[str, Any]) -> None:
        self.meta = meta
        self.config = config

    def run(self, cases: Sequence[EvalCase], ports: EvalPorts) -> SuiteResult:
        extract = ports.require("extract")
        counts = Confusion()
        results: list[CaseResult] = []
        notes: list[str] = []
        quotes = 0
        verified_quotes = 0
        passed_cases = 0
        for case in _scored(cases):
            expected = _expected(case)
            actual, error = _safe_call(extract, case)
            expected_value = expected.get("value")
            actual_value = actual.get("value")
            matched = (
                actual_value is None
                if expected_value is None
                else _values_equal(expected_value, actual_value)
            )
            counts.add(
                expected_positive=expected_value is not None,
                actual_positive=actual_value is not None,
                correct=matched,
            )
            quote = actual.get("quote")
            if quote:
                quotes += 1
                if _quote_status(actual):
                    verified_quotes += 1
            if matched:
                passed_cases += 1
            results.append(
                CaseResult(
                    case_key=case.case_key,
                    expected=expected,
                    actual=actual,
                    passed=matched,
                    note=error,
                )
            )
        confusion_metrics = counts.metrics(notes)
        metrics: dict[str, Any] = {
            "precision": confusion_metrics["precision"],
            "recall": confusion_metrics["recall"],
            "f1": confusion_metrics["f1"],
            # The dataset/README names the same values field_*; keep both spellings stable.
            "field_precision": confusion_metrics["precision"],
            "field_recall": confusion_metrics["recall"],
            "field_f1": confusion_metrics["f1"],
            "quote_pass_rate": ratio(verified_quotes, quotes, key="quote_pass_rate", notes=notes),
            "accuracy": ratio(passed_cases, len(results), key="accuracy", notes=notes),
            "confusion": counts.as_dict(),
            "scored_cases": len(results),
            "pending_cases": len(cases) - len(results),
        }
        return _result(self.suite, metrics, results, notes)


# --------------------------------------------------------------------------- E3


class E3Runner:
    """Pairwise entity resolution over 100 pairs: pairwise precision/recall."""

    suite = "E3"

    def __init__(self, meta: dict[str, Any], config: dict[str, Any]) -> None:
        self.meta = meta
        self.config = config

    def run(self, cases: Sequence[EvalCase], ports: EvalPorts) -> SuiteResult:
        resolve = ports.require("resolve")
        counts = Confusion()
        results: list[CaseResult] = []
        notes: list[str] = []
        for case in _scored(cases):
            expected = _expected(case)
            actual, error = _safe_call(resolve, case)
            expected_same = bool(expected.get("same_entity"))
            actual_same = bool(actual.get("same_entity"))
            counts.add_binary(expected_same, actual_same)
            results.append(
                CaseResult(
                    case_key=case.case_key,
                    expected=expected,
                    actual=actual,
                    passed=expected_same == actual_same,
                    note=error,
                )
            )
        pairwise = counts.metrics(notes, prefix="pairwise_")
        metrics: dict[str, Any] = {
            "precision": pairwise["pairwise_precision"],
            "recall": pairwise["pairwise_recall"],
            "f1": pairwise["pairwise_f1"],
            **pairwise,
            "confusion": counts.as_dict(),
            "scored_cases": len(results),
            "company_scope": list(self.meta.get("company_scope") or []),
        }
        return _result(self.suite, metrics, results, notes)


# --------------------------------------------------------------------------- E4


class E4Runner:
    """Model comparison on the same gold set: F1, cost per document and latency (SC-3, SC-4)."""

    suite = "E4"

    def __init__(self, meta: dict[str, Any], config: dict[str, Any]) -> None:
        self.meta = meta
        self.config = config
        configured = config.get("models")
        if configured:
            self.models = [str(model) for model in configured]
        else:
            raw_models = (meta.get("config") or {}).get("models") or []
            self.models = [
                str(model.get("code")) if isinstance(model, dict) else str(model) for model in raw_models
            ]

    def run(self, cases: Sequence[EvalCase], ports: EvalPorts) -> SuiteResult:
        compare = ports.require("model_compare")
        notes: list[str] = []
        results: list[CaseResult] = []
        confusions = {model: Confusion() for model in self.models}
        costs: dict[str, list[Decimal]] = defaultdict(list)
        latencies: dict[str, list[Decimal]] = defaultdict(list)

        for case in _scored(cases):
            expected = _expected(case)
            expected_value = expected.get("value")
            per_model: dict[str, Any] = {}
            all_passed = True
            for model in self.models:
                actual, error = _safe_call(compare, case, model)
                if error:
                    per_model[model] = {"error": error}
                    all_passed = False
                    confusions[model].add(
                        expected_positive=expected_value is not None,
                        actual_positive=False,
                        correct=expected_value is None,
                    )
                    continue
                actual_value = actual.get("value")
                matched = (
                    actual_value is None
                    if expected_value is None
                    else _values_equal(expected_value, actual_value)
                )
                confusions[model].add(
                    expected_positive=expected_value is not None,
                    actual_positive=actual_value is not None,
                    correct=matched,
                )
                all_passed = all_passed and matched
                per_model[model] = {
                    "value": actual_value,
                    "quote_verified": _quote_status(actual),
                    "cost_usd": actual.get("cost_usd"),
                    "latency_ms": actual.get("latency_ms"),
                }
                cost = to_decimal(actual.get("cost_usd"))
                if cost is not None:
                    costs[model].append(cost)
                latency = to_decimal(actual.get("latency_ms"))
                if latency is not None:
                    latencies[model].append(latency)
            results.append(
                CaseResult(
                    case_key=case.case_key,
                    expected=expected,
                    actual={"models": per_model},
                    passed=all_passed,
                )
            )

        per_model_metrics: dict[str, dict[str, Any]] = {}
        for model in self.models:
            block = confusions[model].metrics(notes, prefix=f"{model}.")
            per_model_metrics[model] = {
                "precision": block[f"{model}.precision"],
                "recall": block[f"{model}.recall"],
                "f1": block[f"{model}.f1"],
                "cost_per_document": average(costs[model], key=f"{model}.cost_per_document", notes=notes),
                "latency_ms": average(latencies[model], key=f"{model}.latency_ms", notes=notes),
                "case_count": sum(
                    1 for result in results if model in (result.actual or {}).get("models", {})
                ),
                "confusion": confusions[model].as_dict(),
            }
        metrics: dict[str, Any] = {
            "per_model": per_model_metrics,
            "f1": {model: value["f1"] for model, value in per_model_metrics.items()},
            "cost_per_document": {
                model: value["cost_per_document"] for model, value in per_model_metrics.items()
            },
            "latency_ms": {model: value["latency_ms"] for model, value in per_model_metrics.items()},
            "models": self.models,
            "scored_cases": len(results),
        }
        return _result(self.suite, metrics, results, notes)


# --------------------------------------------------------------------------- E5


class E5Runner:
    """HK cornerstone investors: verify every annotated entry (per-record matching)."""

    suite = "E5"

    def __init__(self, meta: dict[str, Any], config: dict[str, Any]) -> None:
        self.meta = meta
        self.config = config

    def run(self, cases: Sequence[EvalCase], ports: EvalPorts) -> SuiteResult:
        extract = ports.require("hk_cornerstone")
        notes: list[str] = []
        results: list[CaseResult] = []
        passed_cases = 0
        expected_rows = 0
        matched_rows = 0
        for case in _scored(cases):
            expected = _expected(case)
            actual, error = _safe_call(extract, case)
            passed = _matches(expected, actual)
            if passed:
                passed_cases += 1
            investors = expected.get("investors")
            if isinstance(investors, list):
                expected_rows += len(investors)
                actual_investors = actual.get("investors")
                if isinstance(actual_investors, list):
                    matched_rows += sum(
                        1
                        for row in investors
                        if any(_matches(row, candidate) for candidate in actual_investors)
                    )
            results.append(
                CaseResult(
                    case_key=case.case_key,
                    expected=expected,
                    actual=actual,
                    passed=passed,
                    note=error,
                )
            )
        metrics: dict[str, Any] = {
            "accuracy": ratio(passed_cases, len(results), key="accuracy", notes=notes),
            "record_recall": ratio(matched_rows, expected_rows, key="record_recall", notes=notes),
            "scored_cases": len(results),
        }
        return _result(self.suite, metrics, results, notes)


# --------------------------------------------------------------------------- E6


class E6Runner:
    """KYB/UBO: synthetic structures with known answers plus real GLEIF samples."""

    suite = "E6"

    def __init__(self, meta: dict[str, Any], config: dict[str, Any]) -> None:
        self.meta = meta
        self.config = config

    def run(self, cases: Sequence[EvalCase], ports: EvalPorts) -> SuiteResult:
        notes: list[str] = []
        results: list[CaseResult] = []
        ubo_total = ubo_passed = 0
        registry_total = registry_passed = 0
        for case in _scored(cases):
            expected = _expected(case)
            structure = case.input.get("structure")
            if "ubo" in expected or structure == "registry_lookup":
                if structure == "registry_lookup":
                    function = ports.require("registry")
                    registry_total += 1
                else:
                    function = ports.require("ubo")
                    ubo_total += 1
                actual, error = _safe_call(function, case)
                passed = _matches(expected, actual)
                if passed:
                    if structure == "registry_lookup":
                        registry_passed += 1
                    else:
                        ubo_passed += 1
            else:
                actual, error = {}, "case has neither a UBO nor a registry expectation"
                passed = False
            results.append(
                CaseResult(
                    case_key=case.case_key,
                    expected=expected,
                    actual=actual,
                    passed=passed,
                    note=error,
                )
            )
        passed_cases = sum(1 for result in results if result.passed)
        metrics: dict[str, Any] = {
            "accuracy": ratio(passed_cases, len(results), key="accuracy", notes=notes),
            "ubo_accuracy": ratio(ubo_passed, ubo_total, key="ubo_accuracy", notes=notes),
            "registry_accuracy": ratio(registry_passed, registry_total, key="registry_accuracy", notes=notes),
            "scored_cases": len(results),
        }
        return _result(self.suite, metrics, results, notes)


# --------------------------------------------------------------------------- E7


class E7Runner:
    """Fault injection: completion rate and degradation-label accuracy (SC-5)."""

    suite = "E7"

    def __init__(self, meta: dict[str, Any], config: dict[str, Any]) -> None:
        self.meta = meta
        self.config = config

    def run(self, cases: Sequence[EvalCase], ports: EvalPorts) -> SuiteResult:
        inject = ports.require("fault_inject")
        notes: list[str] = []
        results: list[CaseResult] = []
        completion_values: list[Decimal] = []
        label_matches = 0
        for case in _scored(cases):
            expected = _expected(case)
            actual, error = _safe_call(inject, case)
            completion = to_decimal(actual.get("completion_rate"))
            if completion is not None:
                completion_values.append(completion)
            expected_level = expected.get("degrade_level")
            actual_level = actual.get("degrade_level")
            expected_labels = expected.get("labels") or {}
            actual_labels = actual.get("labels") or {}
            completion_ok = (
                completion is not None
                and to_decimal(expected.get("completion_rate")) is not None
                and completion == to_decimal(expected.get("completion_rate"))
            )
            labels_ok = actual_labels == expected_labels
            passed = (
                completion_ok
                and actual_level == expected_level
                and labels_ok
                and _matches(expected.get("fallback"), actual.get("fallback"))
            )
            if actual_level == expected_level:
                label_matches += 1
            case_note = error
            if not labels_ok and case_note is None:
                case_note = f"labels expected {expected_labels}, got {actual_labels}"
            if not completion_ok and case_note is None:
                case_note = "scenario did not complete"
            results.append(
                CaseResult(
                    case_key=case.case_key,
                    expected=expected,
                    actual=actual,
                    passed=passed,
                    note=case_note,
                )
            )
        metrics: dict[str, Any] = {
            "completion_rate": average(completion_values, key="completion_rate", notes=notes),
            "degrade_label_accuracy": ratio(
                label_matches, len(results), key="degrade_label_accuracy", notes=notes
            ),
            "accuracy": ratio(
                sum(1 for result in results if result.passed),
                len(results),
                key="accuracy",
                notes=notes,
            ),
            "scored_cases": len(results),
        }
        return _result(self.suite, metrics, results, notes)


# --------------------------------------------------------------------------- E8


def parse_jmeter_results(text: str) -> list[dict[str, Any]]:
    """Parse a JMeter JTL CSV/TSV export into normalised samples.

    ``label`` is expected to identify the org (``org-a``, ``org-a:/projects`` or
    ``org=org-a route=/projects``); a bare route leaves ``org`` as ``None``.
    """
    if not text.strip():
        return []
    first_line = text.splitlines()[0]
    delimiter = "\t" if "\t" in first_line and "," not in first_line else ","
    reader = csv.DictReader(io.StringIO(text), delimiter=delimiter)
    if not reader.fieldnames:
        return []
    samples: list[dict[str, Any]] = []
    for row in reader:
        label = (row.get("label") or "").strip()
        samples.append(
            {
                "time_stamp": row.get("timeStamp"),
                "elapsed_ms": _int_or_none(row.get("elapsed")),
                "label": label,
                "response_code": str(row.get("responseCode") or ""),
                "success": str(row.get("success") or "").lower() in {"true", "1"},
                "org": _org_from_label(label),
            }
        )
    return samples


def _int_or_none(value: Any) -> int | None:
    try:
        return int(str(value))
    except (TypeError, ValueError):
        return None


def _org_from_label(label: str) -> str | None:
    match = re.match(r"(?:org=)?([A-Za-z0-9._-]*)", label)
    if label.startswith("org="):
        return match.group(1) if match and match.group(1) else None
    token = label.split(":", 1)[0].split(" ", 1)[0]
    return token if token.startswith("org-") else None


def summarize_jmeter_results(samples: Sequence[dict[str, Any]]) -> dict[str, Any]:
    """Count total/429 samples per org — the assertion input for E8."""
    per_org: dict[str, dict[str, int]] = {}
    total_429 = 0
    for sample in samples:
        org = str(sample.get("org") or "unknown")
        bucket = per_org.setdefault(org, {"total": 0, "too_many_requests": 0, "success": 0})
        bucket["total"] += 1
        if str(sample.get("response_code")) == "429":
            bucket["too_many_requests"] += 1
            total_429 += 1
        if sample.get("success"):
            bucket["success"] += 1
    return {"per_org": per_org, "total": len(samples), "total_429": total_429}


class E8Runner:
    """Per-org rate limiting; consumes a JMeter-derived summary through the ``rate_limit`` port."""

    suite = "E8"

    def __init__(self, meta: dict[str, Any], config: dict[str, Any]) -> None:
        self.meta = meta
        self.config = config

    def run(self, cases: Sequence[EvalCase], ports: EvalPorts) -> SuiteResult:
        probe = ports.require("rate_limit")
        notes: list[str] = []
        results: list[CaseResult] = []
        for case in _scored(cases):
            expected = _expected(case)
            actual, error = _safe_call(probe, case)
            results.append(
                CaseResult(
                    case_key=case.case_key,
                    expected=expected,
                    actual=actual,
                    passed=_matches(expected, actual),
                    note=error,
                )
            )
        metrics: dict[str, Any] = {
            "accuracy": ratio(
                sum(1 for result in results if result.passed),
                len(results),
                key="accuracy",
                notes=notes,
            ),
            "scored_cases": len(results),
        }
        return _result(self.suite, metrics, results, notes)


# --------------------------------------------------------------------------- E9


class E9Runner:
    """Private-material rules PV-01..PV-07 over the T35 synthetic corpus (precision/recall)."""

    suite = "E9"

    def __init__(self, meta: dict[str, Any], config: dict[str, Any]) -> None:
        self.meta = meta
        self.config = config

    def run(self, cases: Sequence[EvalCase], ports: EvalPorts) -> SuiteResult:
        rules = ports.require("rules")
        notes: list[str] = []
        results: list[CaseResult] = []
        counts = Confusion()
        per_pattern: dict[str, Confusion] = defaultdict(Confusion)
        for case in _scored(cases):
            expected = _expected(case)
            pattern = str(case.input.get("pattern") or expected.get("pattern") or "")
            actual, error = _safe_call(rules, case)
            expected_hit = bool(expected.get("hit", not case.negative))
            actual_hits = actual.get("hits")
            if isinstance(actual_hits, list):
                actual_hit = pattern in [str(value) for value in actual_hits]
            else:
                actual_hit = bool(actual.get("hit"))
            counts.add_binary(expected_hit, actual_hit)
            per_pattern[pattern].add_binary(expected_hit, actual_hit)
            results.append(
                CaseResult(
                    case_key=case.case_key,
                    expected=expected,
                    actual=actual,
                    passed=expected_hit == actual_hit,
                    note=error,
                )
            )
        metrics: dict[str, Any] = {
            **{key: value for key, value in counts.metrics(notes).items()},
            "confusion": counts.as_dict(),
            "per_pattern": {
                pattern: {
                    "precision": confusion.metrics([], prefix=f"{pattern}.")[f"{pattern}.precision"],
                    "recall": confusion.metrics([], prefix=f"{pattern}.")[f"{pattern}.recall"],
                    "confusion": confusion.as_dict(),
                }
                for pattern, confusion in per_pattern.items()
            },
            "scored_cases": len(results),
        }
        return _result(self.suite, metrics, results, notes)


# --------------------------------------------------------------------------- E10


class E10Runner:
    """OCR: character accuracy, table structure accuracy and low-confidence pages (SC-/E10)."""

    suite = "E10"

    def __init__(self, meta: dict[str, Any], config: dict[str, Any]) -> None:
        self.meta = meta
        self.config = config
        self.min_character_accuracy = Decimal(
            str(
                config.get(
                    "min_character_accuracy",
                    self.meta.get("config", {}).get("min_character_accuracy", "0.95"),
                )
            )
        )
        self.low_confidence_threshold = Decimal(
            str(
                config.get(
                    "low_confidence_threshold",
                    self.meta.get("config", {}).get("low_confidence_threshold", "0.6"),
                )
            )
        )

    def run(self, cases: Sequence[EvalCase], ports: EvalPorts) -> SuiteResult:
        ocr = ports.require("ocr")
        notes: list[str] = []
        results: list[CaseResult] = []
        accuracies: list[Decimal] = []
        low_confidence: list[str] = []
        table_total = table_matched = 0
        passed_cases = 0
        for case in _scored(cases):
            expected = _expected(case)
            actual, error = _safe_call(ocr, case)
            expected_text = "\n".join(str(line) for line in expected.get("text_lines") or [])
            actual_text = actual.get("text")
            if not isinstance(actual_text, str):
                actual_text = "\n".join(str(line) for line in actual.get("text_lines") or [])
            accuracy = character_accuracy(expected_text, actual_text)
            if accuracy is not None:
                accuracies.append(accuracy)

            expected_shapes = _table_shapes(expected.get("tables"))
            actual_shapes = _table_shapes(actual.get("tables"))
            tables_ok = expected_shapes == actual_shapes
            if expected_shapes:
                table_total += 1
                if tables_ok:
                    table_matched += 1

            confidence = to_decimal(actual.get("confidence"))
            is_low = confidence is not None and confidence < self.low_confidence_threshold
            if is_low:
                low_confidence.append(case.case_key)

            passed = accuracy is not None and accuracy >= self.min_character_accuracy and tables_ok
            if passed:
                passed_cases += 1
            case_note = error
            if is_low and case_note is None:
                case_note = f"low confidence: {decimal_str(confidence)}"  # type: ignore[arg-type]
            results.append(
                CaseResult(
                    case_key=case.case_key,
                    expected=expected,
                    actual=actual,
                    passed=passed,
                    note=case_note,
                )
            )
        metrics: dict[str, Any] = {
            "character_accuracy": average(accuracies, key="character_accuracy", notes=notes),
            "table_structure_accuracy": ratio(
                table_matched, table_total, key="table_structure_accuracy", notes=notes
            ),
            "accuracy": ratio(passed_cases, len(results), key="accuracy", notes=notes),
            "low_confidence_pages": low_confidence,
            "low_confidence_threshold": decimal_str(self.low_confidence_threshold),
            "min_character_accuracy": decimal_str(self.min_character_accuracy),
            "scored_cases": len(results),
        }
        return _result(self.suite, metrics, results, notes)


RUNNERS: dict[str, type[Any]] = {
    "E1": E1Runner,
    "E2": E2Runner,
    "E3": E3Runner,
    "E4": E4Runner,
    "E5": E5Runner,
    "E6": E6Runner,
    "E7": E7Runner,
    "E8": E8Runner,
    "E9": E9Runner,
    "E10": E10Runner,
}


def build_runner(suite: str, meta: dict[str, Any], config: dict[str, Any]) -> Any:
    try:
        runner_class = RUNNERS[suite]
    except KeyError as exc:
        raise ValueError(f"unknown eval suite {suite!r}") from exc
    return runner_class(meta, config)


def evaluate(
    suite: str,
    meta: dict[str, Any],
    cases: Sequence[EvalCase],
    ports: EvalPorts,
    config: dict[str, Any] | None = None,
) -> SuiteResult:
    """Run one suite, or skip when the dataset has no annotations yet.

    A ``pending`` dataset returns ``status="skipped"`` with no metric values — never ``0.0``.
    """
    config = config or {}
    scored = _scored(cases)
    if meta.get("status") == "pending" or not scored:
        notes = [
            "dataset is pending: no annotated cases were available, so the run is skipped "
            "(null metrics, not 0.0)"
        ]
        return SuiteResult(
            suite=suite,
            status="skipped",
            metrics={
                "skipped": True,
                "skip_reason": "dataset_pending" if meta.get("status") == "pending" else "no_annotated_cases",
                "annotated_cases": 0,
                "total_cases": len(cases),
                "notes": notes,
            },
            cases=[],
            notes=notes,
        )
    runner = build_runner(suite, meta, config)
    return runner.run(cases, ports)


__all__ = [
    "RUNNERS",
    "E1Runner",
    "E2Runner",
    "E3Runner",
    "E4Runner",
    "E5Runner",
    "E6Runner",
    "E7Runner",
    "E8Runner",
    "E9Runner",
    "E10Runner",
    "build_runner",
    "evaluate",
    "parse_jmeter_results",
    "summarize_jmeter_results",
]
