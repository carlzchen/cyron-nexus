"""Pack extraction slices into LLM calls (X17).

`plan_extraction_chunks` keeps every table in its own slice and never merges across sections, so a prospectus
produced ~760 slices (median ~230 tokens) and one LLM call each. Calls are now batches of consecutive slices of
the same fact kind, bounded by input tokens and slice count; the output format is unchanged because every fact
already carries its own page range and quote.
"""

from __future__ import annotations

from collections.abc import Sequence
from typing import Protocol

__all__ = ["SliceLike", "batch_slices", "slice_for_fact"]


class SliceLike(Protocol):
    ordinal: int
    page_start: int
    page_end: int
    token_count: int
    text: str


def batch_slices[S: SliceLike](slices: Sequence[S], max_tokens: int, max_slices: int) -> list[list[S]]:
    """Greedy, order-preserving batches; a slice larger than `max_tokens` travels alone (never split here)."""
    if max_tokens < 1 or max_slices < 1:
        raise ValueError("max_tokens and max_slices must be positive")
    batches: list[list[S]] = []
    current: list[S] = []
    tokens = 0
    for item in slices:
        if current and (tokens + item.token_count > max_tokens or len(current) >= max_slices):
            batches.append(current)
            current, tokens = [], 0
        current.append(item)
        tokens += item.token_count
    if current:
        batches.append(current)
    return batches


def slice_for_fact[S: SliceLike](batch: Sequence[S], page_start: int, quote: str) -> S:
    """The slice a fact came from: quote found in the text first, then page range, else the first slice."""
    needle = "".join(quote.split())[:40]
    if needle:
        for item in batch:
            if needle in "".join(item.text.split()):
                return item
    for item in batch:
        if item.page_start <= page_start <= item.page_end:
            return item
    return batch[0]
