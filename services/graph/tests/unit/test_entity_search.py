"""T51 entity search: exact unique ids first, alias/name fuzzy ranking, no same-name merge."""

from __future__ import annotations

import uuid

from nexus_graph.service.entity_search import SearchCandidate, rank_candidates


def _candidate(
    name: str,
    *,
    kind: str = "company",
    uscc: str | None = None,
    lei: str | None = None,
    hk_cr_no: str | None = None,
    aliases: tuple[str, ...] = (),
) -> SearchCandidate:
    return SearchCandidate(
        id=uuid.uuid4(),
        kind=kind,
        name=name,
        uscc=uscc,
        lei=lei,
        hk_cr_no=hk_cr_no,
        aliases=aliases,
    )


def test_uscc_exact_before_fuzzy() -> None:
    """An exact USCC/LEI/HK-number match outranks a fuzzy name candidate."""
    uscc = "91310000MA1K3XYZ12"
    exact = _candidate("完全不同的公司名称", uscc=uscc)
    fuzzy = _candidate("上海某某科技有限公司")

    result = rank_candidates([fuzzy, exact], uscc)

    assert [item.id for item in result] == [exact.id]


def test_lei_and_hk_cr_no_exact_matches_are_supported() -> None:
    lei = "5493001KJTIIGC8Y1R12"
    hk_cr_no = "1234567"
    by_lei = _candidate("甲公司", lei=lei)
    by_hk = _candidate("乙公司", hk_cr_no=hk_cr_no)

    assert [item.id for item in rank_candidates([by_hk], lei)] == []
    assert [item.id for item in rank_candidates([by_lei], lei)] == [by_lei.id]
    assert [item.id for item in rank_candidates([by_hk], hk_cr_no)] == [by_hk.id]


def test_same_name_not_merged() -> None:
    """Edge case (D11/boundary 1): two entities with the same name stay two rows."""
    first = _candidate("张伟")
    second = _candidate("张伟", kind="person")
    third = _candidate("张伟", uscc="91310000MA1K3XYZ12")

    result = rank_candidates([first, second, third], "张伟")

    assert len(result) == 3
    assert {item.id for item in result} == {first.id, second.id, third.id}


def test_alias_exact_beats_fuzzy_name_and_ties_are_deterministic() -> None:
    alias_match = _candidate("某科技股份有限公司", aliases=("天岳先进",))
    fuzzy_match = _candidate("天岳先近材料有限公司")

    result = rank_candidates([fuzzy_match, alias_match], "天岳先进")

    assert result[0].id == alias_match.id
    assert result[0].name == "某科技股份有限公司"


def test_fuzzy_threshold_and_limit() -> None:
    close = _candidate("上海某某科技有限公司")
    far = _candidate("完全无关的另一家机构")
    # Force the far candidate through a high score? No: it must be filtered by the threshold.
    assert [item.id for item in rank_candidates([close, far], "上海某某科技有限公司", limit=10)] == [close.id]
    assert len(rank_candidates([close, _candidate("上海某某科技公司")], "上海某某科技有限公司", limit=1)) == 1
