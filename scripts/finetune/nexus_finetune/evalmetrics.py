"""Offline scoring for the fine-tuned extractor (spec §21 E4, SC-3).

Labels are the verified DeepSeek facts in the test JSONL.  Predictions are the model's JSON answer.
Matching is by the same ``merge_key`` the extract worker uses for map-reduce
(``nexus_extract_worker.service.merge.merge_key_for``), i.e. ``<kind>:<subject>:<object>:<field-key>``.

Reported numbers:

* precision / recall / F1 per fact kind (sets of merge keys);
* ``json_valid_rate``: share of outputs that are a JSON object satisfying
  ``contracts/types/llm/extraction.schema.json`` (illegal JSON counts as a failed case with no facts);
* ``verification_pass_rate``: share of predicted facts whose ``quote`` is literally present in the
  input slice text (the spec §11.2 quote check, without OCR fuzzy matching).

The module has no network code; :mod:`evalmetrics` stays pure so tests run offline.
"""

from __future__ import annotations

import json
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import jsonschema

from nexus_extract_worker.service.merge import merge_key_for
from nexus_extract_worker.service.normalize import normalize_text
from nexus_finetune.dataset import Sample
from nexus_finetune.schemas import extraction_schema

__all__ = [
    "CaseResult",
    "Counts",
    "aggregate_results",
    "evaluate_sample",
    "parse_prediction",
    "prediction_keys",
]


@dataclass(frozen=True, slots=True)
class Counts:
    """Confusion matrix for one fact kind (or the micro total)."""

    tp: int = 0
    fp: int = 0
    fn: int = 0

    @property
    def precision(self) -> float:
        denominator = self.tp + self.fp
        return self.tp / denominator if denominator else 0.0

    @property
    def recall(self) -> float:
        denominator = self.tp + self.fn
        return self.tp / denominator if denominator else 0.0

    @property
    def f1(self) -> float:
        precision, recall = self.precision, self.recall
        return 2 * precision * recall / (precision + recall) if precision + recall else 0.0

    def __add__(self, other: Counts) -> Counts:
        return Counts(self.tp + other.tp, self.fp + other.fp, self.fn + other.fn)


@dataclass(frozen=True, slots=True)
class CaseResult:
    """One evaluated test sample."""

    doc_id: str
    fact_kind: str
    json_valid: bool
    counts: Mapping[str, Counts] = field(default_factory=dict)
    predicted_facts: int = 0
    verified_facts: int = 0
    error: str | None = None

    @property
    def verification_pass_rate(self) -> float | None:
        if not self.predicted_facts:
            return None
        return self.verified_facts / self.predicted_facts


def _messages(sample: Sample | Mapping[str, Any]) -> list[Mapping[str, Any]]:
    if isinstance(sample, Mapping):
        messages = sample.get("messages")
    else:
        messages = sample.messages
    if not isinstance(messages, list):
        raise ValueError("sample has no messages array")
    return [message for message in messages if isinstance(message, Mapping)]


def _content(sample: Sample | Mapping[str, Any], role: str) -> str | None:
    for message in _messages(sample):
        if message.get("role") == role and isinstance(message.get("content"), str):
            return message["content"]
    return None


def _assistant_label(sample: Sample | Mapping[str, Any]) -> dict[str, Any]:
    content = _content(sample, "assistant")
    if content is None:
        raise ValueError("sample has no assistant label")
    document = json.loads(content)
    if not isinstance(document, dict) or not isinstance(document.get("facts"), list):
        raise ValueError('assistant label is not {"facts": [...]}')
    return document


def _slice_text(sample: Sample | Mapping[str, Any]) -> str:
    content = _content(sample, "user")
    if content is None:
        return ""
    try:
        payload = json.loads(content)
    except json.JSONDecodeError:
        return ""
    slices = payload.get("slices") if isinstance(payload, Mapping) else None
    if not isinstance(slices, list):
        return ""
    return "\n".join(str(item.get("text", "")) for item in slices if isinstance(item, Mapping))


def parse_prediction(
    content: str | None,
    *,
    root: Path | None = None,
) -> tuple[dict[str, Any] | None, bool]:
    """Parse a model answer; ``(document, valid)`` where valid means the contract is satisfied.

    Invalid JSON, non-object JSON and schema violations all return ``valid=False``.  The parsed document
    is returned when the bytes were valid JSON so callers can include it in diagnostics, but no facts
    from an invalid document are counted.
    """
    if not isinstance(content, str):
        return None, False
    try:
        document = json.loads(content)
    except (json.JSONDecodeError, TypeError):
        return None, False
    if not isinstance(document, dict):
        return document, False
    try:
        jsonschema.validate(instance=document, schema=extraction_schema(root))
    except jsonschema.ValidationError:
        return document, False
    return document, True


def prediction_keys(facts: Sequence[Mapping[str, Any]] | None) -> dict[str, set[str]]:
    """Group merge keys by fact kind; malformed items are ignored (they cannot match a label)."""
    grouped: dict[str, set[str]] = {}
    for item in facts or ():
        if not isinstance(item, Mapping):
            continue
        kind = item.get("kind")
        payload = item.get("payload")
        if not isinstance(kind, str) or not isinstance(payload, Mapping):
            continue
        grouped.setdefault(kind, set()).add(merge_key_for(kind, payload))
    return grouped


def _quote_verified(item: Mapping[str, Any], normalized_slice: str) -> bool:
    quote = item.get("quote")
    if not isinstance(quote, str) or not quote:
        return False
    return normalize_text(quote) in normalized_slice


def evaluate_sample(
    sample: Sample | Mapping[str, Any],
    output: str | None,
    *,
    root: Path | None = None,
) -> CaseResult:
    """Score one sample against the model output (``None`` / illegal JSON scores as a total miss)."""
    label = _assistant_label(sample)
    gold = prediction_keys(label["facts"])
    document, valid = parse_prediction(output, root=root)
    predicted = prediction_keys(document.get("facts")) if valid and document is not None else {}

    counts: dict[str, Counts] = {}
    for kind in sorted(set(gold) | set(predicted)):
        gold_keys = gold.get(kind, set())
        predicted_keys = predicted.get(kind, set())
        counts[kind] = Counts(
            tp=len(gold_keys & predicted_keys),
            fp=len(predicted_keys - gold_keys),
            fn=len(gold_keys - predicted_keys),
        )

    predicted_facts = list(document.get("facts", [])) if valid and document is not None else []
    normalized_slice = normalize_text(_slice_text(sample))
    verified = sum(
        1 for item in predicted_facts if isinstance(item, Mapping) and _quote_verified(item, normalized_slice)
    )

    label_kind = str((label["facts"][0] if label["facts"] else {}).get("kind", ""))
    doc_id = sample.doc_id if isinstance(sample, Sample) else str(sample.get("meta", {}).get("doc_id", ""))
    return CaseResult(
        doc_id=doc_id,
        fact_kind=label_kind,
        json_valid=valid,
        counts=counts,
        predicted_facts=len(predicted_facts),
        verified_facts=verified,
    )


def _metrics(counts: Counts) -> dict[str, Any]:
    return {
        "tp": counts.tp,
        "fp": counts.fp,
        "fn": counts.fn,
        "precision": counts.precision,
        "recall": counts.recall,
        "f1": counts.f1,
    }


def aggregate_results(results: Sequence[CaseResult]) -> dict[str, Any]:
    """Aggregate per-case results into a JSON-serialisable report."""
    per_kind: dict[str, Counts] = {}
    micro = Counts()
    for result in results:
        for kind, counts in result.counts.items():
            per_kind[kind] = per_kind.get(kind, Counts()) + counts
            micro += counts

    cases = len(results)
    valid_cases = sum(1 for result in results if result.json_valid)
    predicted_facts = sum(result.predicted_facts for result in results)
    verified_facts = sum(result.verified_facts for result in results)
    macro = (
        {
            "precision": sum(_metrics(counts)["precision"] for counts in per_kind.values()) / len(per_kind),
            "recall": sum(_metrics(counts)["recall"] for counts in per_kind.values()) / len(per_kind),
            "f1": sum(_metrics(counts)["f1"] for counts in per_kind.values()) / len(per_kind),
        }
        if per_kind
        else {"precision": 0.0, "recall": 0.0, "f1": 0.0}
    )
    return {
        "cases": cases,
        "json_valid_cases": valid_cases,
        "json_valid_rate": valid_cases / cases if cases else 0.0,
        "predicted_facts": predicted_facts,
        "verified_facts": verified_facts,
        "verification_pass_rate": verified_facts / predicted_facts if predicted_facts else None,
        "per_kind": {kind: _metrics(counts) for kind, counts in sorted(per_kind.items())},
        "micro": _metrics(micro),
        "macro": macro,
    }
