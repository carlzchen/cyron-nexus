"""实体消解（spec 12；data-model.md#entities / #entity_aliases / #entity_candidates）。

规则：
- 公司只按 `uscc` / `hk_cr_no` / `lei` 合并；没有编号的公司按"文档 + 名称"各建一个实体，
  同名但无法证明是同一家的进 `possibly_same_company` 候选（绝不自动合并）。
- 人员只在同一 `person_scope_key`（发行人键）内按姓名合并；跨发行人同名只产生
  `possibly_same_person` 候选，带依据（同一任职单位、相同出生年份、相同履历片段）。
- 释义表（`alias` 事实或 `aliases` 参数）把简称映射到全称：简称出现在事实里时，实体用全称建立，
  别名记在 `ResolutionResult.aliases`。
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any, Literal, cast

from nexus_extract_worker.service.merge import MergedFact, RawFact
from nexus_extract_worker.service.normalize import normalize_text

__all__ = [
    "AliasRef",
    "CandidateEvidence",
    "EntityCandidate",
    "EntityRef",
    "EvidenceReason",
    "ExistingEntity",
    "FactEntityLink",
    "ResolutionResult",
    "resolve_entities",
]

EntityKind = Literal["company", "person", "trust", "fund"]
CandidateKind = Literal["possibly_same_person", "possibly_same_company"]
EvidenceReason = Literal[
    "same_employer",
    "same_birth_year",
    "same_resume_snippet",
    "same_address",
    "same_name",
]
Role = Literal["subject", "object"]

type FactInput = RawFact | MergedFact


@dataclass(slots=True)
class ExistingEntity:
    """已入库实体（entities 表一行）；用于把新抽取的提及关联到已有实体，避免重复建。"""

    id: str
    kind: EntityKind
    name: str
    uscc: str | None = None
    hk_cr_no: str | None = None
    lei: str | None = None
    person_scope_key: str | None = None


@dataclass(slots=True)
class EntityRef:
    """消解后的实体（新建或复用已有）。

    `key` 是本结果内的稳定引用（candidates / aliases / links 都用它），`entity_id` 是数据库 id
    （复用已有实体时有值）。
    """

    key: str
    kind: EntityKind
    name: str
    uscc: str | None = None
    hk_cr_no: str | None = None
    lei: str | None = None
    person_scope_key: str | None = None
    entity_id: str | None = None
    is_new: bool = True

    @property
    def has_identifier(self) -> bool:
        """公司是否带唯一编号（有编号且编号不同 = 确定不是同一家）。"""
        return bool(self.uscc or self.hk_cr_no or self.lei)


@dataclass(slots=True, frozen=True)
class AliasRef:
    """entity_aliases 一行：简称/曾用名 → 实体的规范全称。"""

    entity_key: str
    alias: str
    full_name: str
    source_fact_index: int | None = None


@dataclass(slots=True, frozen=True)
class CandidateEvidence:
    """entity_candidates.evidence 的一条（reason 取值见 openapi CandidateEvidence）。"""

    reason: EvidenceReason
    detail: str | None = None
    fact_index: int | None = None


@dataclass(slots=True, frozen=True)
class EntityCandidate:
    """entity_candidates 一行；确认与否在复核里，这里只给候选。"""

    kind: CandidateKind
    entity_a_key: str
    entity_b_key: str
    confidence: float
    evidence: tuple[CandidateEvidence, ...] = ()

    def __post_init__(self) -> None:
        if not 0 <= self.confidence <= 1:
            raise ValueError("confidence must be between 0 and 1")
        if self.entity_a_key == self.entity_b_key:
            raise ValueError("candidate needs two different entities")


@dataclass(slots=True, frozen=True)
class FactEntityLink:
    """事实 → 实体的回填（facts.subject_entity_id / object_entity_id）。"""

    fact_index: int
    role: Role
    entity_key: str


@dataclass(slots=True)
class ResolutionResult:
    entities: list[EntityRef] = field(default_factory=list)
    aliases: list[AliasRef] = field(default_factory=list)
    candidates: list[EntityCandidate] = field(default_factory=list)
    links: list[FactEntityLink] = field(default_factory=list)


@dataclass(slots=True, frozen=True)
class _Seed:
    role: Role
    kind: EntityKind
    name: str
    uscc: str | None = None
    hk_cr_no: str | None = None
    lei: str | None = None


@dataclass(slots=True)
class _Traits:
    """人员的消解依据（用于候选的 evidence）。"""

    employers: set[str] = field(default_factory=set)
    birth_years: set[str] = field(default_factory=set)
    resumes: set[str] = field(default_factory=set)
    first_fact_index: int | None = None


def resolve_entities(
    facts: Sequence[FactInput],
    aliases: Mapping[str, str] | Sequence[Any] | None = None,
    existing: Sequence[ExistingEntity | Mapping[str, Any]] | None = None,
) -> ResolutionResult:
    """把事实里的名称消解成实体，并给出别名、疑似同一人/公司候选和事实回填链接。"""
    alias_map = _alias_map(aliases)
    existing_entities = [_coerce_existing(item) for item in existing or ()]
    by_number, by_person = _index_existing(existing_entities)

    registry: dict[str, EntityRef] = {}
    person_traits: dict[str, _Traits] = {}
    person_names: dict[str, set[str]] = {}
    company_names: dict[str, set[str]] = {}
    alias_refs: dict[tuple[str, str], AliasRef] = {}
    links: dict[tuple[int, str, str], FactEntityLink] = {}

    for index, fact in enumerate(facts):
        if fact.kind == "alias":
            short = _text(fact.payload.get("short_name"))
            full = _text(fact.payload.get("full_name"))
            if short and full:
                alias_map.setdefault(normalize_text(short), (short, full))

        scope = _person_scope(fact)
        seeds = _seeds(fact.kind, fact.payload)
        resolved: list[tuple[_Seed, EntityRef]] = []
        for seed in seeds:
            canonical, used_alias = _canonical_name(seed.name, alias_map)
            ref = _register(
                seed,
                canonical,
                scope=scope,
                document_id=fact.document_id,
                by_number=by_number,
                by_person=by_person,
                registry=registry,
            )
            resolved.append((seed, ref))
            links.setdefault(
                (index, seed.role, ref.key),
                FactEntityLink(fact_index=index, role=seed.role, entity_key=ref.key),
            )
            if used_alias is not None:
                alias_refs.setdefault(
                    (ref.key, used_alias),
                    AliasRef(
                        entity_key=ref.key, alias=used_alias, full_name=ref.name, source_fact_index=index
                    ),
                )
            if ref.kind == "person":
                person_names.setdefault(normalize_text(ref.name), set()).add(ref.key)
            elif ref.kind == "company":
                company_names.setdefault(normalize_text(ref.name), set()).add(ref.key)

        if fact.kind == "officer":
            person = next((ref for seed, ref in resolved if seed.role == "subject"), None)
            if person is not None:
                traits = person_traits.setdefault(person.key, _Traits())
                if traits.first_fact_index is None:
                    traits.first_fact_index = index
                employer = _text(fact.payload.get("company_name"))
                if employer:
                    traits.employers.add(normalize_text(employer))
                birth_year = fact.payload.get("birth_year")
                if birth_year is not None:
                    traits.birth_years.add(str(birth_year))
                resume = _text(fact.payload.get("resume_snippet"))
                if resume:
                    traits.resumes.add(normalize_text(resume))

    aliases_out = _collect_aliases(alias_map, registry, alias_refs)
    candidates = _build_candidates(person_names, company_names, registry, person_traits)
    return ResolutionResult(
        entities=sorted(registry.values(), key=lambda e: (e.kind, normalize_text(e.name), e.key)),
        aliases=sorted(aliases_out, key=lambda a: (normalize_text(a.alias), a.entity_key)),
        candidates=candidates,
        links=sorted(links.values(), key=lambda link: (link.fact_index, link.role, link.entity_key)),
    )


def _register(
    seed: _Seed,
    name: str,
    *,
    scope: str,
    document_id: str | None,
    by_number: Mapping[tuple[str, str], ExistingEntity],
    by_person: Mapping[tuple[str, str], ExistingEntity],
    registry: dict[str, EntityRef],
) -> EntityRef:
    matched = _match_existing(seed, scope=scope, by_number=by_number, by_person=by_person)
    if matched is not None:
        key = f"{matched.kind}:id:{matched.id}"
    else:
        key = _entity_key(
            seed.kind,
            name,
            uscc=seed.uscc,
            hk_cr_no=seed.hk_cr_no,
            lei=seed.lei,
            person_scope_key=scope if seed.kind == "person" else None,
            document_id=document_id,
        )

    ref = registry.get(key)
    if ref is None:
        ref = EntityRef(
            key=key,
            kind=matched.kind if matched else seed.kind,
            name=(matched.name if matched and matched.name else name),
            uscc=(matched.uscc if matched else seed.uscc),
            hk_cr_no=(matched.hk_cr_no if matched else seed.hk_cr_no),
            lei=(matched.lei if matched else seed.lei),
            person_scope_key=(
                matched.person_scope_key if matched else (scope if seed.kind == "person" else None)
            ),
            entity_id=matched.id if matched else None,
            is_new=matched is None,
        )
        registry[key] = ref
    else:  # 同一实体的另一次提及：补齐已知编号，保留首个名称
        ref.uscc = ref.uscc or seed.uscc
        ref.hk_cr_no = ref.hk_cr_no or seed.hk_cr_no
        ref.lei = ref.lei or seed.lei
    return ref


def _match_existing(
    seed: _Seed,
    *,
    scope: str,
    by_number: Mapping[tuple[str, str], ExistingEntity],
    by_person: Mapping[tuple[str, str], ExistingEntity],
) -> ExistingEntity | None:
    if seed.kind == "person":
        return by_person.get((scope, normalize_text(seed.name)))
    for label, value in (("uscc", seed.uscc), ("hk_cr_no", seed.hk_cr_no), ("lei", seed.lei)):
        if value:
            hit = by_number.get((label, normalize_text(value).upper()))
            if hit is not None:
                return hit
    return None


def _entity_key(
    kind: EntityKind,
    name: str,
    *,
    uscc: str | None = None,
    hk_cr_no: str | None = None,
    lei: str | None = None,
    person_scope_key: str | None = None,
    document_id: str | None = None,
) -> str:
    if kind == "company":
        for label, value in (("uscc", uscc), ("hk_cr_no", hk_cr_no), ("lei", lei)):
            if value:
                return f"company:{label}:{normalize_text(value).upper()}"
        return f"company:doc:{document_id or ''}:{normalize_text(name)}"
    if kind == "person":
        return f"person:{person_scope_key or document_id or ''}:{normalize_text(name)}"
    return f"{kind}:doc:{document_id or ''}:{normalize_text(name)}"


def _index_existing(
    entities: Sequence[ExistingEntity],
) -> tuple[dict[tuple[str, str], ExistingEntity], dict[tuple[str, str], ExistingEntity]]:
    by_number: dict[tuple[str, str], ExistingEntity] = {}
    by_person: dict[tuple[str, str], ExistingEntity] = {}
    for entity in entities:
        if entity.kind == "person":
            by_person[(entity.person_scope_key or "", normalize_text(entity.name))] = entity
            continue
        for label, value in (("uscc", entity.uscc), ("hk_cr_no", entity.hk_cr_no), ("lei", entity.lei)):
            if value:
                by_number[(label, normalize_text(value).upper())] = entity
    return by_number, by_person


def _person_scope(fact: FactInput) -> str:
    if fact.person_scope_key:
        return fact.person_scope_key
    if fact.document_id:
        return f"doc:{fact.document_id}"
    return ""


def _canonical_name(name: str, alias_map: Mapping[str, tuple[str, str]]) -> tuple[str, str | None]:
    """按释义表把简称换成全称，返回 (规范名称, 命中的原简称)。"""
    original = name.strip()
    current = original
    for _ in range(5):
        hit = alias_map.get(normalize_text(current))
        if hit is None:
            break
        current = hit[1].strip()
    return current, (original if current != original else None)


def _alias_map(aliases: Mapping[str, str] | Sequence[Any] | None) -> dict[str, tuple[str, str]]:
    result: dict[str, tuple[str, str]] = {}
    if aliases is None:
        return result
    if isinstance(aliases, Mapping):
        pairs = [(str(short), str(full)) for short, full in aliases.items()]
    else:
        pairs = []
        for item in aliases:
            if isinstance(item, Mapping):
                short = _text(item.get("short_name"))
                full = _text(item.get("full_name"))
            else:
                short = _text(getattr(item, "short_name", None))
                full = _text(getattr(item, "full_name", None))
            if short and full:
                pairs.append((short, full))
    for short, full in pairs:
        if short and full:
            result.setdefault(normalize_text(short), (short, full))
    return result


def _collect_aliases(
    alias_map: Mapping[str, tuple[str, str]],
    registry: Mapping[str, EntityRef],
    used: Mapping[tuple[str, str], AliasRef],
) -> list[AliasRef]:
    """收集别名：事实里实际用到的 + 释义表里能对上已建实体全称的。"""
    collected = dict(used)
    by_name = {normalize_text(entity.name): entity for entity in registry.values()}
    for short, full in alias_map.values():
        entity = by_name.get(normalize_text(full))
        if entity is None:
            continue
        collected.setdefault(
            (entity.key, short),
            AliasRef(entity_key=entity.key, alias=short, full_name=entity.name),
        )
    return list(collected.values())


def _build_candidates(
    person_names: Mapping[str, set[str]],
    company_names: Mapping[str, set[str]],
    registry: Mapping[str, EntityRef],
    person_traits: Mapping[str, _Traits],
) -> list[EntityCandidate]:
    candidates: list[EntityCandidate] = []
    for keys in person_names.values():
        for left, right in _pairs(keys):
            evidence = _person_evidence(left, right, registry, person_traits)
            candidates.append(
                EntityCandidate(
                    kind="possibly_same_person",
                    entity_a_key=left,
                    entity_b_key=right,
                    confidence=_confidence(evidence),
                    evidence=tuple(evidence),
                )
            )
    for keys in company_names.values():
        for left, right in _pairs(keys):
            left_ref = registry[left]
            right_ref = registry[right]
            if left_ref.has_identifier and right_ref.has_identifier:
                continue  # 两个都有编号且编号不同 = 确定不是同一家
            evidence = [CandidateEvidence(reason="same_name", detail=left_ref.name)]
            candidates.append(
                EntityCandidate(
                    kind="possibly_same_company",
                    entity_a_key=left,
                    entity_b_key=right,
                    confidence=_confidence(evidence),
                    evidence=tuple(evidence),
                )
            )
    return sorted(candidates, key=lambda c: (c.kind, c.entity_a_key, c.entity_b_key))


def _pairs(keys: set[str]) -> list[tuple[str, str]]:
    ordered = sorted(keys)
    return [(ordered[i], ordered[j]) for i in range(len(ordered)) for j in range(i + 1, len(ordered))]


def _person_evidence(
    left: str,
    right: str,
    registry: Mapping[str, EntityRef],
    traits: Mapping[str, _Traits],
) -> list[CandidateEvidence]:
    evidence = [CandidateEvidence(reason="same_name", detail=registry[left].name)]
    left_traits = traits.get(left)
    right_traits = traits.get(right)
    if left_traits is not None and right_traits is not None:
        employers = sorted(left_traits.employers & right_traits.employers)
        if employers:
            evidence.append(CandidateEvidence(reason="same_employer", detail=employers[0]))
        years = sorted(left_traits.birth_years & right_traits.birth_years)
        if years:
            evidence.append(CandidateEvidence(reason="same_birth_year", detail=years[0]))
        resumes = sorted(left_traits.resumes & right_traits.resumes)
        if resumes:
            evidence.append(CandidateEvidence(reason="same_resume_snippet", detail=resumes[0]))
    return evidence


def _confidence(evidence: Sequence[CandidateEvidence]) -> float:
    """仅同名 = 0.300；每多一条独立依据 +0.200，上限 0.900（spec 12 的依据清单）。"""
    extra = len([item for item in evidence if item.reason != "same_name"])
    return round(min(0.9, 0.3 + 0.2 * extra), 3)


def _coerce_existing(item: ExistingEntity | Mapping[str, Any]) -> ExistingEntity:
    if isinstance(item, ExistingEntity):
        return item
    return ExistingEntity(
        id=str(item["id"]),
        kind=cast(EntityKind, item.get("kind", "company")),
        name=str(item["name"]),
        uscc=_text(item.get("uscc")),
        hk_cr_no=_text(item.get("hk_cr_no")),
        lei=_text(item.get("lei")),
        person_scope_key=_text(item.get("person_scope_key")),
    )


def _text(value: Any) -> str | None:
    if value is None:
        return None
    if isinstance(value, str):
        return value.strip() or None
    return str(value)


def _seed(role: Role, kind: EntityKind, name: Any, *, uscc: Any = None) -> _Seed | None:
    text = _text(name)
    if text is None:
        return None
    return _Seed(role=role, kind=kind, name=text, uscc=_text(uscc))


def _compact(seeds: Sequence[_Seed | None]) -> list[_Seed]:
    return [seed for seed in seeds if seed is not None]


def _seeds(kind: str, payload: Mapping[str, Any]) -> list[_Seed]:
    """按事实类型枚举 payload 里的实体提及（名称 + 可选唯一编号）。"""
    if kind == "shareholder":
        holder_kind: EntityKind = "person" if payload.get("holder_type") == "natural_person" else "company"
        return _compact(
            [
                _seed("subject", holder_kind, payload.get("holder_name"), uscc=payload.get("holder_uscc")),
                _seed("object", "company", payload.get("company_name")),
            ]
        )
    if kind == "officer":
        return _compact(
            [
                _seed("subject", "person", payload.get("person_name")),
                _seed("object", "company", payload.get("company_name")),
            ]
        )
    if kind == "subsidiary":
        return _compact(
            [
                _seed("subject", "company", payload.get("parent_name")),
                _seed(
                    "object", "company", payload.get("subsidiary_name"), uscc=payload.get("subsidiary_uscc")
                ),
            ]
        )
    if kind == "disclosed_related_party":
        party_kind: EntityKind = "person" if payload.get("party_type") == "person" else "company"
        return _compact(
            [_seed("subject", party_kind, payload.get("party_name"), uscc=payload.get("party_uscc"))]
        )
    if kind in {"top_customer", "top_supplier"}:
        party_kind = "person" if payload.get("is_natural_person") else "company"
        return _compact(
            [
                _seed(
                    "subject",
                    party_kind,
                    payload.get("counterparty_name"),
                    uscc=payload.get("counterparty_uscc"),
                )
            ]
        )
    if kind == "related_transaction":
        return _compact([_seed("subject", "company", payload.get("counterparty_name"))])
    if kind == "concert_party":
        seeds: list[_Seed] = []
        for party in payload.get("parties") or ():
            seeds.extend(_compact([_seed("subject", "company", party)]))
        return seeds
    if kind == "voting_proxy":
        return _compact(
            [
                _seed("subject", "company", payload.get("principal_name")),
                _seed("object", "company", payload.get("proxy_name")),
            ]
        )
    if kind == "trust_or_platform":
        raw: list[_Seed | None] = [_seed("subject", "trust", payload.get("vehicle_name"))]
        for field_name in ("settlor_names", "beneficiary_names"):
            for person in payload.get(field_name) or ():
                raw.append(_seed("subject", "person", person))
        raw.append(_seed("object", "company", payload.get("gp_name")))
        raw.append(_seed("object", "company", payload.get("holding_company_name")))
        return _compact(raw)
    if kind == "cornerstone_investor":
        return _compact([_seed("subject", "company", payload.get("investor_name"))])
    if kind == "inquiry_verification":
        return _compact([_seed("subject", "company", payload.get("subject_name"))])
    if kind == "alias":
        return _compact([_seed("subject", "company", payload.get("full_name"))])
    if kind == "contract_term":
        return _compact(
            [
                _seed("subject", "company", payload.get("counterparty_name")),
                _seed("object", "person", payload.get("signatory")),
            ]
        )
    if kind == "visit_record":
        return _compact(
            [
                _seed("subject", "person", payload.get("interviewee_name")),
                _seed("object", "company", payload.get("org_name")),
            ]
        )
    return []
