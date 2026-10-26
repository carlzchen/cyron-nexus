"""X17: slices are packed into LLM calls; facts map back to their slice."""

from dataclasses import dataclass

import pytest

from nexus_extract_worker.service.batching import batch_slices, slice_for_fact


@dataclass(frozen=True)
class _Slice:
    ordinal: int
    page_start: int
    page_end: int
    token_count: int
    text: str


def _s(ordinal: int, tokens: int, page: int = 1, text: str = "") -> _Slice:
    return _Slice(ordinal, page, page, tokens, text or f"slice {ordinal}")


def test_batches_respect_token_budget_and_keep_order() -> None:
    slices = [_s(i, 300) for i in range(10)]
    batches = batch_slices(slices, max_tokens=1000, max_slices=50)
    assert [[s.ordinal for s in b] for b in batches] == [[0, 1, 2], [3, 4, 5], [6, 7, 8], [9]]


def test_batches_respect_slice_cap() -> None:
    batches = batch_slices([_s(i, 10) for i in range(7)], max_tokens=10_000, max_slices=3)
    assert [len(b) for b in batches] == [3, 3, 1]


def test_oversized_slice_travels_alone() -> None:
    batches = batch_slices([_s(0, 100), _s(1, 5000), _s(2, 100)], max_tokens=1000, max_slices=10)
    assert [[s.ordinal for s in b] for b in batches] == [[0], [1], [2]]


def test_empty_input_gives_no_batches() -> None:
    assert batch_slices([], max_tokens=1000, max_slices=10) == []


def test_invalid_limits_are_rejected() -> None:
    with pytest.raises(ValueError, match="positive"):
        batch_slices([_s(0, 1)], max_tokens=0, max_slices=1)


def test_fact_maps_to_slice_containing_its_quote() -> None:
    batch = [_s(0, 10, 3, "张伟 担任 董事"), _s(1, 10, 3, "李四担任监事")]
    assert slice_for_fact(batch, 3, "李四担任监事").ordinal == 1
    assert slice_for_fact(batch, 3, "张伟担任董事").ordinal == 0  # whitespace-insensitive


def test_fact_without_matching_quote_falls_back_to_page_then_first_slice() -> None:
    batch = [_s(0, 10, 3), _s(1, 10, 7)]
    assert slice_for_fact(batch, 7, "不存在的引文").ordinal == 1
    assert slice_for_fact(batch, 99, "不存在的引文").ordinal == 0
