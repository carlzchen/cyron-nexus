"""实体消解（spec 12）：AC7–AC8 与"同名不同人/同 uscc 合并"边界。"""

from __future__ import annotations

from nexus_extract_worker.service.merge import RawFact
from nexus_extract_worker.service.resolution import AliasRef, ExistingEntity, resolve_entities

ISSUER_A = "sse:002156"
ISSUER_B = "szse:300001"


def _officer(
    person: str,
    company: str,
    *,
    document_id: str,
    scope: str,
    page: int = 1,
    **payload: object,
) -> RawFact:
    body: dict[str, object] = {
        "person_name": person,
        "company_name": company,
        "positions": ["director"],
        "position_text": "董事",
    }
    body.update(payload)
    return RawFact(
        kind="officer",
        payload=body,
        quote=f"{person}担任{company}董事",
        page_start=page,
        page_end=page,
        document_id=document_id,
        person_scope_key=scope,
    )


def _shareholder(
    holder: str,
    company: str,
    *,
    document_id: str,
    ratio: str = "0.100",
    uscc: str | None = None,
    holder_type: str = "company",
) -> RawFact:
    payload: dict[str, object] = {
        "holder_name": holder,
        "holder_type": holder_type,
        "company_name": company,
        "is_direct": True,
        "ratio": {"value": ratio},
    }
    if uscc is not None:
        payload["holder_uscc"] = uscc
    return RawFact(
        kind="shareholder",
        payload=payload,
        quote=f"{holder}持有{company}{ratio}的股份",
        page_start=1,
        page_end=1,
        document_id=document_id,
    )


def test_same_name_directors_at_two_issuers_are_not_merged() -> None:
    """AC7：两个发行人各有董事"张伟" → 两个人员实体 + 一条 possibly_same_person 候选。"""
    result = resolve_entities(
        [
            _officer("张伟", "发行人甲股份有限公司", document_id="doc-a", scope=ISSUER_A),
            _officer("张伟", "发行人乙股份有限公司", document_id="doc-b", scope=ISSUER_B),
        ]
    )

    persons = [entity for entity in result.entities if entity.kind == "person"]
    assert len(persons) == 2
    assert {person.person_scope_key for person in persons} == {ISSUER_A, ISSUER_B}

    assert len(result.candidates) == 1
    candidate = result.candidates[0]
    assert candidate.kind == "possibly_same_person"
    assert {candidate.entity_a_key, candidate.entity_b_key} == {person.key for person in persons}
    assert [evidence.reason for evidence in candidate.evidence] == ["same_name"]
    assert candidate.confidence == 0.3


def test_alias_from_definitions_maps_short_name_to_full_entity() -> None:
    """AC8：释义表把简称"天岳先进"映射到全称，别名关联到全称实体。"""
    fact = _shareholder(
        "天岳先进",
        "发行人甲股份有限公司",
        document_id="doc-a",
        uscc="91370000MA3C123456",
    )

    result = resolve_entities([fact], aliases={"天岳先进": "山东天岳先进科技股份有限公司"})

    full = [entity for entity in result.entities if entity.name == "山东天岳先进科技股份有限公司"]
    assert len(full) == 1
    assert full[0].kind == "company"
    assert [alias for alias in result.aliases if alias.alias == "天岳先进"] == [
        AliasRef(
            entity_key=full[0].key,
            alias="天岳先进",
            full_name="山东天岳先进科技股份有限公司",
            source_fact_index=0,
        )
    ]
    assert all(alias.entity_key == full[0].key for alias in result.aliases)


def test_alias_fact_in_payload_is_used_for_resolution() -> None:
    """释义表也可以来自 alias 事实（contracts/types/facts.schema.json#alias）。"""
    alias_fact = RawFact(
        kind="alias",
        payload={"short_name": "天岳先进", "full_name": "山东天岳先进科技股份有限公司"},
        quote="天岳先进指山东天岳先进科技股份有限公司",
        page_start=1,
        page_end=1,
        document_id="doc-a",
    )
    mention = _officer("天岳先进", "发行人甲股份有限公司", document_id="doc-a", scope=ISSUER_A)

    result = resolve_entities([alias_fact, mention])

    by_name = {entity.name: entity for entity in result.entities}
    assert "山东天岳先进科技股份有限公司" in by_name
    assert "天岳先进" not in by_name
    alias = next(item for item in result.aliases if item.alias == "天岳先进")
    assert alias.entity_key == by_name["山东天岳先进科技股份有限公司"].key


def test_same_uscc_across_documents_is_one_company_entity() -> None:
    """边界条件：同 uscc 的公司跨文档合并为一个实体。"""
    result = resolve_entities(
        [
            _shareholder(
                "济南天岳投资有限公司",
                "发行人甲股份有限公司",
                document_id="doc-a",
                uscc="91370100MA3C123456",
            ),
            _shareholder(
                "济南天岳投资有限公司",
                "发行人甲股份有限公司",
                document_id="doc-b",
                uscc="91370100ma3c123456",
            ),
        ]
    )

    holders = [entity for entity in result.entities if entity.name == "济南天岳投资有限公司"]
    assert len(holders) == 1
    assert holders[0].is_new is True
    assert holders[0].uscc == "91370100MA3C123456"
    # 同 uscc 已合并为同一实体，因此不会在它们之间产生 possibly_same_company 候选
    holder_key = holders[0].key
    assert not [
        candidate
        for candidate in result.candidates
        if holder_key in {candidate.entity_a_key, candidate.entity_b_key}
    ]


def test_same_company_name_without_id_across_documents_is_a_candidate() -> None:
    """仅名称相同而无编号 → 不合并，生成 possibly_same_company 候选。"""
    result = resolve_entities(
        [
            _shareholder("济南天岳投资有限公司", "发行人甲股份有限公司", document_id="doc-a"),
            _shareholder("济南天岳投资有限公司", "发行人乙股份有限公司", document_id="doc-b"),
        ]
    )

    companies = [entity for entity in result.entities if entity.name == "济南天岳投资有限公司"]
    assert len(companies) == 2
    candidates = [candidate for candidate in result.candidates if candidate.kind == "possibly_same_company"]
    assert len(candidates) == 1
    assert candidates[0].evidence[0].reason == "same_name"


def test_two_known_different_uscc_are_never_a_candidate() -> None:
    """两个都有编号且编号不同 = 确定不是同一家，即使同名也不出候选。"""
    result = resolve_entities(
        [
            _shareholder("济南天岳投资有限公司", "甲公司", document_id="doc-a", uscc="91370100MA3C123456"),
            _shareholder("济南天岳投资有限公司", "乙公司", document_id="doc-b", uscc="91370100MA3C999999"),
        ]
    )

    assert len([entity for entity in result.entities if entity.name == "济南天岳投资有限公司"]) == 2
    assert [candidate for candidate in result.candidates if candidate.kind == "possibly_same_company"] == []


def test_same_person_in_same_issuer_scope_is_one_entity() -> None:
    """同一发行人范围内同名视为同一人（data-model：person_scope_key + name 唯一）。"""
    result = resolve_entities(
        [
            _officer("张伟", "发行人甲股份有限公司", document_id="doc-a", scope=ISSUER_A),
            _officer("张伟", "发行人甲股份有限公司的子公司", document_id="doc-b", scope=ISSUER_A),
        ]
    )

    persons = [entity for entity in result.entities if entity.kind == "person"]
    assert len(persons) == 1
    assert result.candidates == []


def test_person_candidate_carries_disclosed_evidence() -> None:
    """跨发行人同名 + 同一任职单位/相同出生年份 → 候选带依据，confidence 随依据增加。"""
    result = resolve_entities(
        [
            _officer(
                "张伟",
                "共享任职单位有限公司",
                document_id="doc-a",
                scope=ISSUER_A,
                birth_year=1975,
            ),
            _officer(
                "张伟",
                "共享任职单位有限公司",
                document_id="doc-b",
                scope=ISSUER_B,
                birth_year=1975,
            ),
        ]
    )

    candidate = next(item for item in result.candidates if item.kind == "possibly_same_person")
    reasons = [evidence.reason for evidence in candidate.evidence]
    assert reasons == ["same_name", "same_employer", "same_birth_year"]
    assert candidate.confidence == 0.7


def test_existing_entity_is_reused_by_uscc() -> None:
    """已有实体（公开库）按 uscc 复用，不新建私有副本。"""
    existing = ExistingEntity(
        id="8b1d0d5e-0000-4000-8000-000000000001",
        kind="company",
        name="济南天岳投资有限公司",
        uscc="91370100MA3C123456",
    )

    result = resolve_entities(
        [
            _shareholder(
                "济南天岳投资有限公司",
                "发行人甲股份有限公司",
                document_id="doc-a",
                uscc="91370100MA3C123456",
            )
        ],
        existing=[existing],
    )

    holder = next(entity for entity in result.entities if entity.name == "济南天岳投资有限公司")
    assert holder.is_new is False
    assert holder.entity_id == existing.id
    assert holder.key == f"company:id:{existing.id}"


def test_links_backfill_subject_and_object() -> None:
    """事实 → 实体链接（facts.subject_entity_id / object_entity_id 的回填依据）。"""
    result = resolve_entities(
        [
            _shareholder(
                "济南天岳投资有限公司",
                "发行人甲股份有限公司",
                document_id="doc-a",
                uscc="91370100MA3C123456",
            )
        ]
    )

    roles = {(link.role, link.entity_key) for link in result.links}
    holder = next(entity for entity in result.entities if entity.name == "济南天岳投资有限公司")
    issuer = next(entity for entity in result.entities if entity.name == "发行人甲股份有限公司")
    assert ("subject", holder.key) in roles
    assert ("object", issuer.key) in roles


def test_empty_input_resolves_to_nothing() -> None:
    result = resolve_entities([])

    assert result.entities == []
    assert result.aliases == []
    assert result.candidates == []
    assert result.links == []
