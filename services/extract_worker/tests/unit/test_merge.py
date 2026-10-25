"""map-reduce 合并（spec 11.3.6；AC5 与冲突/引用保留边界）。"""

from __future__ import annotations

import pytest

from nexus_extract_worker.service.merge import RawFact, merge_facts, merge_key_for


def _shareholder(
    ratio: str, *, quote: str, page: int, chunk: int, document_id: str = "doc-1", **overrides: object
) -> RawFact:
    payload: dict[str, object] = {
        "holder_name": "张伟",
        "holder_type": "natural_person",
        "company_name": "山东天岳先进科技股份有限公司",
        "is_direct": True,
        "ratio": {"value": ratio, "raw_text": f"{ratio}%"},
    }
    payload.update(overrides)
    return RawFact(
        kind="shareholder",
        payload=payload,
        quote=quote,
        page_start=page,
        page_end=page,
        document_id=document_id,
        chunk_ordinal=chunk,
    )


def test_same_holder_with_different_ratio_keeps_both_and_marks_conflict() -> None:
    """AC5：两个切片给同一股东不同持股比例 → 两条都保留且 conflict=true。"""
    merged = merge_facts(
        [
            _shareholder("0.100", quote="张伟持股比例为10.00%", page=10, chunk=0),
            _shareholder("0.120", quote="张伟持股比例为12.00%", page=42, chunk=3),
        ]
    )

    assert len(merged) == 2
    assert {fact.payload["ratio"]["value"] for fact in merged} == {"0.100", "0.120"}
    assert all(fact.conflict is True for fact in merged)
    assert [fact.quote for fact in merged] == ["张伟持股比例为10.00%", "张伟持股比例为12.00%"]


def test_same_value_merges_into_one_fact_keeping_all_quotes() -> None:
    """同 merge_key 同取值：合并为一条，保留两处引用（reduce 不丢证据）。"""
    first = _shareholder("0.100", quote="张伟持股比例为10.00%", page=10, chunk=0)
    first.verify_status = "unverified"
    second = _shareholder("0.1", quote="张伟持股比例 10.00%", page=42, chunk=3)
    second.verify_status = "verified"

    merged = merge_facts([first, second])

    assert len(merged) == 1
    fact = merged[0]
    assert fact.conflict is False
    assert [(quote.quote, quote.page_start) for quote in fact.quotes] == [
        ("张伟持股比例为10.00%", 10),
        ("张伟持股比例 10.00%", 42),
    ]
    # 任一处通过即算通过，similarity 只在 fuzzy 时有值
    assert fact.verify_status == "verified"
    assert fact.similarity is None
    assert fact.page_start == 10
    assert fact.page_end == 10


def test_partial_payload_does_not_create_false_conflict() -> None:
    """一个切片没提到持股数，另一个提到：互相补齐，不算冲突。"""
    merged = merge_facts(
        [
            _shareholder("0.100", quote="张伟持股比例为10.00%", page=10, chunk=0),
            _shareholder("0.1", quote="张伟持股100万股", page=10, chunk=0, shares="1000000"),
        ]
    )

    assert len(merged) == 1
    assert merged[0].conflict is False
    assert merged[0].payload["shares"] == "1000000"


def test_merge_key_is_stable_for_the_same_identity_and_differs_otherwise() -> None:
    key = merge_key_for(
        "shareholder",
        {
            "holder_name": "张伟",
            "company_name": "山东天岳先进科技股份有限公司",
            "is_direct": True,
            "ratio": {"value": "0.100"},
        },
    )
    same_identity = merge_key_for(
        "shareholder",
        {
            "holder_name": "张 伟",
            "company_name": "山东天岳先进科技股份有限公司",
            "is_direct": True,
            "ratio": {"value": "0.120"},
        },
    )
    other_holder = merge_key_for(
        "shareholder",
        {
            "holder_name": "李四",
            "company_name": "山东天岳先进科技股份有限公司",
            "is_direct": True,
            "ratio": {"value": "0.100"},
        },
    )

    assert key == same_identity
    assert key != other_holder
    assert key.startswith("shareholder:")


def test_different_documents_are_not_merged() -> None:
    """facts 合并索引是 (document_id, merge_key)：不同文档各留一条。"""
    merged = merge_facts(
        [
            _shareholder("0.100", quote="张伟持股比例为10.00%", page=10, chunk=0),
            _shareholder("0.100", quote="张伟持股比例为10.00%", page=3, chunk=0, document_id="doc-2"),
        ]
    )

    assert len(merged) == 2
    assert [fact.document_id for fact in merged] == ["doc-1", "doc-2"]
    assert all(fact.conflict is False for fact in merged)


def test_explicit_merge_key_overrides_derived_one() -> None:
    first = _shareholder("0.100", quote="q1", page=1, chunk=0)
    second = _shareholder("0.100", quote="q2", page=2, chunk=1)
    first.merge_key = "shareholder:张伟:公司:custom"
    second.merge_key = "shareholder:张伟:公司:custom"

    merged = merge_facts([first, second])

    assert len(merged) == 1
    assert merged[0].merge_key == "shareholder:张伟:公司:custom"


def test_fuzzy_status_survives_merge() -> None:
    first = _shareholder("0.100", quote="q1", page=1, chunk=0)
    second = _shareholder("0.1", quote="q2", page=2, chunk=1)
    first.verify_status = "verified_fuzzy"
    first.similarity = 0.93
    second.verify_status = "unverified"

    merged = merge_facts([first, second])

    assert merged[0].verify_status == "verified_fuzzy"
    assert merged[0].similarity == 0.93


def test_unknown_fact_kind_is_rejected() -> None:
    with pytest.raises(ValueError, match="unknown fact kind"):
        RawFact(kind="not_a_kind", payload={}, quote="q", page_start=1, page_end=1)


def test_empty_input_returns_no_facts() -> None:
    assert merge_facts([]) == []
