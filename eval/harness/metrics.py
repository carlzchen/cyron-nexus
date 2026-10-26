"""Decimal-safe metric helpers.

Evaluation metrics are ratios. The constitution forbids floats for ratios, and
``contracts/openapi.yaml#/components/schemas/EvalMetric`` stores them as decimal strings,
so every metric this module returns is either a decimal string or ``None``.

A zero denominator returns ``None`` and appends a note. Returning ``0.0`` would claim the
model scored badly when there was simply nothing to score (T61 edge case).
"""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation

_QUANT = Decimal("0.000001")


def decimal_str(value: Decimal | int | float | str) -> str:
    """Render a Decimal as a stable, trimmed decimal string (``1.0``, ``0.9``, ``0.333333``)."""
    quantized = Decimal(str(value)).quantize(_QUANT)
    if quantized == quantized.to_integral_value():
        return format(quantized.quantize(Decimal("0.1")), "f")
    return format(quantized.normalize(), "f").rstrip("0").rstrip(".")


def to_decimal(value: object) -> Decimal | None:
    """Parse a JSON decimal string/number; returns None when the value is not numeric."""
    if value is None or isinstance(value, bool):
        return None
    try:
        return Decimal(str(value))
    except (InvalidOperation, ValueError):
        return None


def ratio(
    numerator: int | Decimal,
    denominator: int | Decimal,
    *,
    key: str,
    notes: list[str] | None = None,
) -> str | None:
    """Return a decimal-string ratio, or ``None`` when the denominator is zero."""
    denom = Decimal(denominator)
    if denom == 0:
        if notes is not None:
            notes.append(f"{key}: denominator is 0 (nothing to measure); value is null, not 0.0")
        return None
    return decimal_str(Decimal(numerator) / denom)


def average(
    values: Iterable[Decimal | int | float | str | None], *, key: str, notes: list[str]
) -> str | None:
    """Average the numeric values, ignoring ``None``; null when no value is present."""
    numbers: list[Decimal] = []
    for value in values:
        parsed = to_decimal(value)
        if parsed is not None:
            numbers.append(parsed)
    return ratio(sum(numbers, Decimal(0)), len(numbers), key=key, notes=notes)


@dataclass
class Confusion:
    """Binary confusion counts.

    For extraction (E2/E4) a positive prediction that carries the wrong value counts as both
    an FP (we asserted the field) and an FN (we missed the gold value); the README documents
    this so precision *and* recall both drop on a wrong value.
    """

    tp: int = 0
    fp: int = 0
    fn: int = 0
    tn: int = 0

    def add(self, *, expected_positive: bool, actual_positive: bool, correct: bool) -> None:
        if expected_positive:
            if correct:
                self.tp += 1
            else:
                self.fn += 1
            if actual_positive and not correct:
                self.fp += 1
        elif actual_positive:
            self.fp += 1
        else:
            self.tn += 1

    def add_binary(self, expected: bool, actual: bool) -> None:
        self.add(expected_positive=expected, actual_positive=actual, correct=expected is actual)

    @property
    def support(self) -> int:
        return self.tp + self.fn

    @property
    def predicted_positives(self) -> int:
        return self.tp + self.fp

    def as_dict(self) -> dict[str, int]:
        return {"tp": self.tp, "fp": self.fp, "fn": self.fn, "tn": self.tn}

    def metrics(self, notes: list[str], *, prefix: str = "") -> dict[str, str | None]:
        """precision/recall/f1 with null-safe denominators."""
        return {
            f"{prefix}precision": ratio(
                self.tp, self.predicted_positives, key=f"{prefix}precision", notes=notes
            ),
            f"{prefix}recall": ratio(self.tp, self.support, key=f"{prefix}recall", notes=notes),
            f"{prefix}f1": ratio(
                2 * self.tp, 2 * self.tp + self.fp + self.fn, key=f"{prefix}f1", notes=notes
            ),
        }


def levenshtein(left: str, right: str) -> int:
    """Character-level edit distance (two-row dynamic programming)."""
    if left == right:
        return 0
    if not left:
        return len(right)
    if not right:
        return len(left)
    previous = list(range(len(right) + 1))
    for i, left_char in enumerate(left, start=1):
        current = [i]
        for j, right_char in enumerate(right, start=1):
            insert = current[j - 1] + 1
            delete = previous[j] + 1
            substitute = previous[j - 1] + (left_char != right_char)
            current.append(min(insert, delete, substitute))
        previous = current
    return previous[-1]


def character_accuracy(expected: str, actual: str) -> Decimal | None:
    """``1 - edit_distance / max(len)`` over whitespace-normalised text; None for two empties."""
    expected_normalized = "".join(expected.split())
    actual_normalized = "".join(actual.split())
    longest = max(len(expected_normalized), len(actual_normalized))
    if longest == 0:
        return None
    distance = levenshtein(expected_normalized, actual_normalized)
    return Decimal(1) - Decimal(distance) / Decimal(longest)
