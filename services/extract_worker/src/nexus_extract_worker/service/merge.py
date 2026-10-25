"""Map-reduce 合并（spec 11.3.6；data-model.md#facts.conflict）。

每个抽取切片独立产出 `RawFact`，这里按 `<kind>:<subject>:<object>:<field-key>` 合并：

- 引用全部保留（`MergedFact.quotes`）；
- 同一 merge_key 下取值不冲突的切成一条，缺的字段互相补齐；
- 取值冲突的**两条都保留**并都标记 `conflict=True`，交给复核（边界条件 17）。
"""

from __future__ import annotations

import copy
import hashlib
import json
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from decimal import Decimal, InvalidOperation
from typing import Any, Literal

from nexus_extract_worker.service.normalize import normalize_text

__all__ = [
    "MergedFact",
    "QuoteSource",
    "RawFact",
    "VerifyStatus",
    "merge_facts",
    "merge_key_for",
]

VerifyStatus = Literal["verified", "verified_fuzzy", "unverified"]

_STATUS_RANK: dict[str, int] = {"unverified": 0, "verified_fuzzy": 1, "verified": 2}

#: 事实类型（facts.schema.json#/$defs 与 facts.kind CHECK 一致）。
FACT_KINDS: tuple[str, ...] = (
    "shareholder",
    "officer",
    "subsidiary",
    "disclosed_related_party",
    "top_customer",
    "related_transaction",
    "concert_party",
    "voting_proxy",
    "trust_or_platform",
    "cornerstone_investor",
    "inquiry_verification",
    "alias",
    "contract_term",
    "visit_record",
    "top_supplier",
)

#: 决定"这是哪一条事实"的字段；其余字段是取值，取值不同即冲突。
_IDENTITY_FIELDS: dict[str, tuple[str, ...]] = {
    "shareholder": ("holder_name", "company_name", "is_direct"),
    "officer": ("person_name", "company_name"),
    "subsidiary": ("parent_name", "subsidiary_name"),
    "disclosed_related_party": ("party_name", "relation_category"),
    "top_customer": ("counterparty_name", "year"),
    "top_supplier": ("counterparty_name", "year"),
    "related_transaction": ("counterparty_name", "transaction_type", "year"),
    "concert_party": ("parties",),
    "voting_proxy": ("principal_name", "proxy_name"),
    "trust_or_platform": ("vehicle_name",),
    "cornerstone_investor": ("investor_name",),
    "inquiry_verification": ("round", "question_no", "subject_name", "topic"),
    "alias": ("short_name",),
    "contract_term": ("counterparty_name",),
    "visit_record": ("visited_on", "interviewee_name", "org_name"),
}

#: merge_key 里的 subject / object 段（仅用于可读性，不参与去重判断）。
_SUBJECT_FIELDS: dict[str, str] = {
    "shareholder": "holder_name",
    "officer": "person_name",
    "subsidiary": "parent_name",
    "disclosed_related_party": "party_name",
    "top_customer": "counterparty_name",
    "top_supplier": "counterparty_name",
    "related_transaction": "counterparty_name",
    "voting_proxy": "principal_name",
    "trust_or_platform": "vehicle_name",
    "cornerstone_investor": "investor_name",
    "inquiry_verification": "subject_name",
    "alias": "short_name",
    "contract_term": "counterparty_name",
    "visit_record": "interviewee_name",
}
_OBJECT_FIELDS: dict[str, str] = {
    "shareholder": "company_name",
    "officer": "company_name",
    "subsidiary": "subsidiary_name",
    "voting_proxy": "proxy_name",
    "trust_or_platform": "holding_company_name",
    "visit_record": "org_name",
}


@dataclass(slots=True, frozen=True)
class QuoteSource:
    """合并后仍然保留的一处原文引用。"""

    quote: str
    page_start: int
    page_end: int
    verify_status: VerifyStatus = "verified"
    similarity: float | None = None
    document_id: str | None = None
    chunk_ordinal: int | None = None
    fact_id: str | None = None


@dataclass(slots=True)
class RawFact:
    """一个切片的一次抽取结果（contracts/types/llm/extraction.schema.json 的一条 + 校验信息）。"""

    kind: str
    payload: dict[str, Any]
    quote: str
    page_start: int
    page_end: int
    document_id: str | None = None
    verify_status: VerifyStatus = "verified"
    similarity: float | None = None
    model: str | None = None
    prompt_version: str | None = None
    chunk_ordinal: int | None = None
    person_scope_key: str | None = None
    merge_key: str | None = None
    fact_id: str | None = None

    def __post_init__(self) -> None:
        if self.kind not in FACT_KINDS:
            raise ValueError(f"unknown fact kind: {self.kind!r}")
        if self.page_end < self.page_start:
            raise ValueError("page_end must be >= page_start")
        if self.verify_status not in _STATUS_RANK:
            raise ValueError(f"unknown verify_status: {self.verify_status!r}")


@dataclass(slots=True)
class MergedFact:
    """merge_facts 的输出：一条可写库的事实（冲突时同一 merge_key 会有多条）。"""

    kind: str
    merge_key: str
    payload: dict[str, Any]
    quotes: list[QuoteSource] = field(default_factory=list)
    conflict: bool = False
    document_id: str | None = None
    person_scope_key: str | None = None
    subject_name: str | None = None
    object_name: str | None = None
    model: str | None = None
    prompt_version: str | None = None

    @property
    def quote(self) -> str:
        """第一条引用（facts.quote）。"""
        return self.quotes[0].quote

    @property
    def page_start(self) -> int:
        return self.quotes[0].page_start

    @property
    def page_end(self) -> int:
        return self.quotes[0].page_end

    @property
    def verify_status(self) -> VerifyStatus:
        """任一处引用通过即算通过：取最强状态。"""
        best = max(self.quotes, key=lambda q: _STATUS_RANK[q.verify_status])
        return best.verify_status

    @property
    def similarity(self) -> float | None:
        """只在最强状态是 verified_fuzzy 时有值（data-model.md#facts）。"""
        fuzzy = [q.similarity for q in self.quotes if q.verify_status == "verified_fuzzy" and q.similarity]
        if self.verify_status != "verified_fuzzy" or not fuzzy:
            return None
        return max(fuzzy)

    @property
    def fact_ids(self) -> list[str]:
        return [q.fact_id for q in self.quotes if q.fact_id is not None]


def merge_facts(facts: Sequence[RawFact]) -> list[MergedFact]:
    """按 merge_key 合并事实；冲突的取值各成一条并标记 conflict。"""
    groups: dict[tuple[str | None, str], list[RawFact]] = {}
    for fact in facts:
        key = fact.merge_key or merge_key_for(fact.kind, fact.payload)
        groups.setdefault((fact.document_id, key), []).append(fact)

    merged: list[MergedFact] = []
    for (document_id, key), group in groups.items():
        clusters: list[dict[str, Any]] = []
        members: list[list[RawFact]] = []
        for fact in group:
            for index, payload in enumerate(clusters):
                if _compatible(payload, fact.payload):
                    clusters[index] = _fill_missing(payload, fact.payload)
                    members[index].append(fact)
                    break
            else:
                clusters.append(copy.deepcopy(fact.payload))
                members.append([fact])
        conflict = len(clusters) > 1
        for payload, cluster in zip(clusters, members, strict=True):
            merged.append(
                _build_merged_fact(key, payload, cluster, document_id=document_id, conflict=conflict)
            )
    return merged


def merge_key_for(kind: str, payload: Mapping[str, Any]) -> str:
    """`<kind>:<subject>:<object>:<field-key>`（见 db/migrations facts.merge_key 注释）。"""
    identity = _identity_items(kind, payload)
    raw = "\x1f".join(f"{name}={_canonical(value)}" for name, value in identity)
    field_key = hashlib.sha256(raw.encode("utf-8")).hexdigest()[:16]
    subject = _canonical(payload.get(_SUBJECT_FIELDS.get(kind, "")))
    obj = _canonical(payload.get(_OBJECT_FIELDS.get(kind, "")))
    return f"{kind}:{subject}:{obj}:{field_key}"


def _identity_items(kind: str, payload: Mapping[str, Any]) -> list[tuple[str, Any]]:
    fields = _IDENTITY_FIELDS.get(kind)
    if fields is None:
        fields = tuple(
            sorted(
                name
                for name in payload
                if name.endswith(("_name", "_names")) or name in {"year", "round", "question_no", "rank"}
            )
        )
    return [(name, payload.get(name)) for name in fields]


def _compatible(left: Mapping[str, Any], right: Mapping[str, Any]) -> bool:
    """两条 payload 在共同出现的字段上取值一致即兼容；缺字段不算冲突。"""
    for name in set(left) & set(right):
        left_value = left[name]
        right_value = right[name]
        if left_value is None or right_value is None:
            continue
        if _canonical(left_value) != _canonical(right_value):
            return False
    return True


def _fill_missing(base: dict[str, Any], extra: Mapping[str, Any]) -> dict[str, Any]:
    result = copy.deepcopy(base)
    for name, value in extra.items():
        if value is None:
            continue
        if result.get(name) is None:
            result[name] = copy.deepcopy(value)
    return result


def _canonical(value: Any) -> str:
    """比较用的规范形式：十进制字符串按数值比较，文本去空白并统一全半角。

    `raw_text` 只是原文留档，不参与取值比较（否则 "0.100%" 与 "0.1%" 会被当成冲突）。
    """
    if isinstance(value, Mapping):
        return json.dumps(
            {name: _canonical(item) for name, item in value.items() if name != "raw_text"},
            sort_keys=True,
            ensure_ascii=False,
        )
    if isinstance(value, list | tuple):
        return json.dumps([_canonical(item) for item in value], ensure_ascii=False)
    if value is None:
        return ""
    if isinstance(value, str):
        try:
            number = Decimal(value.strip())
        except (InvalidOperation, ValueError):
            return normalize_text(value)
        return format(number.normalize(), "f")
    if isinstance(value, bool | int):
        return str(value)
    if isinstance(value, float):  # pragma: no cover - 契约禁止 float，仅防御
        return format(Decimal(str(value)).normalize(), "f")
    return str(value)


def _build_merged_fact(
    key: str,
    payload: dict[str, Any],
    sources: Sequence[RawFact],
    *,
    document_id: str | None,
    conflict: bool,
) -> MergedFact:
    first = sources[0]
    quotes = [
        QuoteSource(
            quote=fact.quote,
            page_start=fact.page_start,
            page_end=fact.page_end,
            verify_status=fact.verify_status,
            similarity=fact.similarity,
            document_id=fact.document_id,
            chunk_ordinal=fact.chunk_ordinal,
            fact_id=fact.fact_id,
        )
        for fact in sources
    ]
    person_scope_key = next((fact.person_scope_key for fact in sources if fact.person_scope_key), None)
    model = next((fact.model for fact in sources if fact.model), None)
    prompt_version = next((fact.prompt_version for fact in sources if fact.prompt_version), None)
    return MergedFact(
        kind=first.kind,
        merge_key=key,
        payload=payload,
        quotes=quotes,
        conflict=conflict,
        document_id=document_id,
        person_scope_key=person_scope_key,
        subject_name=_as_text(payload.get(_SUBJECT_FIELDS.get(first.kind, ""))),
        object_name=_as_text(payload.get(_OBJECT_FIELDS.get(first.kind, ""))),
        model=model,
        prompt_version=prompt_version,
    )


def _as_text(value: Any) -> str | None:
    if value is None:
        return None
    if isinstance(value, str):
        return value
    if isinstance(value, Sequence) and not isinstance(value, bytes | bytearray):
        return ",".join(str(item) for item in value)
    return str(value)
