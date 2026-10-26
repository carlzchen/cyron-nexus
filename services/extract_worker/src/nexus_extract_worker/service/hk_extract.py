"""港股招股书事实抽取（T66；spec 11.3、14.2、14.3）。

M3 的两个港股规则集需要 M1 抽取链不产出的两类事实：

- ``connected_transaction``：招股书「關連交易」章节已披露的交易，是 ``hk_14a.yaml#HK-05``
  判断"构成关连交易但未披露"的基准；
- ``underwriter``：承销团成员（保荐人 / 整体协调人 / 账簿管理人 / 牵头经办人 / 包销商），
  是 ``hk_cornerstone.yaml#HKC-01`` 的目标侧。

``cornerstone_investor`` 在 M1 已有 prompt，这里为港股章节单独给一份（图表/名单口径）。

路由按 ``sections.kind``（M1 的章节树已含 ``cornerstone`` / ``connected_transactions``）加标题
关键词兜底：parse-worker 的 ``classify_section`` 只认简体"关连交易"，繁体「關連交易」会落到
``other``，所以承销团与繁体标题一律按标题识别（繁体/简体混排都要能路由）。

切片复用 T11 的 ``plan_extraction_chunks``（表格不从中间截断、超预算按段/句切、相邻切片约 10%
重叠），引用校验复用 ``verify_quote``（文本层逐字，扫描页 fuzzy），合并沿用 map-reduce 语义：
同一 ``merge_key`` 取值冲突时两条都保留并标 ``conflict``（spec 11.3.6 / 边界条件 17）。

契约限制：``facts.schema.json#/$defs/underwriter`` 的 ``role`` 是单值枚举且
``additionalProperties: false``，无法在一个 payload 里存多个角色。因此同一机构多角色时本模块
按"一个机构一条事实"合并（AC3），完整角色集合保留在 ``HkFact.roles``（按
``ROLE_PRECEDENCE`` 排序），落库的 ``payload["role"]`` 取最高级别角色；如需把次要角色也写进
``facts.payload``，需要规划者扩契约（见 PR 的遗留问题）。

``hk_14a.yaml#HK-05`` 的披露基准只认 ``verified`` / ``verified_fuzzy``：
``disclosure_basis`` 就是这一步过滤；``unverified`` 事实仍然返回，供界面显示（spec 11.2）。
"""

from __future__ import annotations

import hashlib
import json
import uuid
from collections.abc import Callable, Collection, Iterable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any, TypeGuard

import jsonschema
from loguru import logger

from nexus_common.llm import complete_json
from nexus_extract_worker.repo import contracts
from nexus_extract_worker.service.batching import batch_slices
from nexus_extract_worker.service.normalize import normalize_text
from nexus_extract_worker.service.planning import (
    ExtractChunk,
    PageLike,
    SectionLike,
    TableLike,
    plan_extraction_chunks,
)
from nexus_extract_worker.service.quotes import VerifyStatus, verify_quote

__all__ = [
    "DEFAULT_CHUNK_BUDGET",
    "DISCLOSURE_BASIS_STATUSES",
    "HK_FACT_KINDS",
    "KIND_BY_SECTION",
    "PROMPT_VERSION",
    "ROLE_PRECEDENCE",
    "Completer",
    "HkExtractionResult",
    "HkFact",
    "HkQuote",
    "build_messages",
    "disclosure_basis",
    "extract_hk_chunks",
    "extract_hk_facts",
    "fact_kind_for_section",
    "hk_merge_key",
    "merge_hk_facts",
    "plan_hk_chunks",
    "prompt_text",
    "routed_section_kind",
]

#: 港股 prompt 版本（prompts/hk/<kind>.<version>.md）。
PROMPT_VERSION = "v1"

#: 本模块产出的事实类型（facts.schema.json#/$defs 的子集）。
HK_FACT_KINDS: tuple[str, ...] = (
    "cornerstone_investor",
    "connected_transaction",
    "underwriter",
)

#: 章节 kind / 路由键 → 事实类型（spec 11.3.2 的港股部分）。
KIND_BY_SECTION: dict[str, str] = {
    "cornerstone": "cornerstone_investor",
    "connected_transactions": "connected_transaction",
    "underwriting": "underwriter",
}

#: 承销团角色优先级（AC3：同一机构多角色取最高级别角色）。
ROLE_PRECEDENCE: tuple[str, ...] = (
    "sponsor",
    "overall_coordinator",
    "bookrunner",
    "lead_manager",
    "underwriter",
    "other",
)

#: HK-05 披露基准：只有逐字校验通过或 OCR fuzzy 通过的事实参与规则（spec 11.2）。
DISCLOSURE_BASIS_STATUSES: frozenset[str] = frozenset({"verified", "verified_fuzzy"})

#: 默认输入 token 预算，与 M1 抽取一致（DeepSeek 每切片 ≤ 12k tokens）。
DEFAULT_CHUNK_BUDGET = contracts.DEFAULT_CHUNK_BUDGET

#: 一个 kind + 一批切片的模型调用（测试注入假实现，默认走 complete_json）。
type Completer = Callable[[str, list[dict[str, str]]], dict[str, Any]]

#: 章节树路由键（KIND_BY_SECTION 的 key）；underwriting 是标题识别出的虚拟 kind。
_ROUTED_ORDER: tuple[str, ...] = ("cornerstone", "connected_transactions", "underwriting")

_CONNECTED_TITLE_KEYWORDS: tuple[str, ...] = (
    "關連交易",
    "关连交易",
    "持續關連交易",
    "持续关连交易",
    "關連人士",
    "关连人士",
    "connected transaction",
)
_CORNERSTONE_TITLE_KEYWORDS: tuple[str, ...] = (
    "基石投資者",
    "基石投资者",
    "基石",
    "cornerstone investor",
)
_UNDERWRITING_TITLE_KEYWORDS: tuple[str, ...] = (
    "包銷",
    "包销",
    "整體協調人",
    "整体协调人",
    "保薦人",
    "保荐人",
    "帳簿管理人",
    "账簿管理人",
    "牽頭經辦人",
    "牵头经办人",
    "承銷商",
    "承销商",
    "承銷團",
    "承销团",
    "underwriter",
    "sponsor",
    "bookrunner",
    "overall coordinator",
)

_STATUS_RANK: dict[str, int] = {"unverified": 0, "verified_fuzzy": 1, "verified": 2}

#: 决定"这是哪一条事实"的字段；其余字段是取值，取值不同即冲突。
_IDENTITY_FIELDS: dict[str, tuple[str, ...]] = {
    "connected_transaction": ("counterparty_name", "transaction_type", "period_text"),
    "cornerstone_investor": ("investor_name",),
    "underwriter": ("institution_name", "offering_name"),
}
_SUBJECT_FIELDS: dict[str, str] = {
    "connected_transaction": "counterparty_name",
    "cornerstone_investor": "investor_name",
    "underwriter": "institution_name",
}
_OBJECT_FIELDS: dict[str, str] = {
    "connected_transaction": "",
    "cornerstone_investor": "",
    "underwriter": "offering_name",
}


@dataclass(frozen=True, slots=True)
class HkQuote:
    """合并后仍然保留的一处原文引用；承销团的角色跟着引用走。"""

    quote: str
    page_start: int
    page_end: int
    verify_status: VerifyStatus
    similarity: float | None = None
    role: str | None = None


@dataclass(frozen=True, slots=True)
class HkFact:
    """一条待写库的港股事实（facts 表的 payload + 引用校验结果）。"""

    kind: str
    payload: dict[str, Any]
    quotes: tuple[HkQuote, ...]
    merge_key: str = ""
    conflict: bool = False
    document_id: uuid.UUID | None = None
    model: str | None = None
    prompt_version: str = PROMPT_VERSION

    def __post_init__(self) -> None:
        if self.kind not in HK_FACT_KINDS:
            raise ValueError(f"unknown HK fact kind: {self.kind!r}")
        if not self.quotes:
            raise ValueError("an HK fact needs at least one quote")
        first = self.quotes[0]
        if first.page_end < first.page_start:
            raise ValueError("page_end must be >= page_start")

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
        """任一处引用通过即算通过：取最强状态（与 merge.MergedFact 一致）。"""
        best = max(self.quotes, key=lambda quote: _STATUS_RANK[quote.verify_status])
        return best.verify_status

    @property
    def similarity(self) -> float | None:
        """只在最强状态是 verified_fuzzy 时有值（data-model.md#facts）。"""
        fuzzy = [
            quote.similarity
            for quote in self.quotes
            if quote.verify_status == "verified_fuzzy" and quote.similarity
        ]
        if self.verify_status != "verified_fuzzy" or not fuzzy:
            return None
        return max(fuzzy)

    @property
    def roles(self) -> tuple[str, ...]:
        """承销团事实合并后的完整角色集合（按优先级排序）；其它类型为空。"""
        if self.kind != "underwriter":
            return ()
        found = {quote.role for quote in self.quotes if quote.role}
        payload_role = self.payload.get("role")
        if isinstance(payload_role, str) and payload_role:
            found.add(payload_role)
        return tuple(role for role in ROLE_PRECEDENCE if role in found)

    @property
    def participates_in_rules(self) -> bool:
        """HK-05 的披露基准只认 verified / verified_fuzzy。"""
        return self.verify_status in DISCLOSURE_BASIS_STATUSES


@dataclass(frozen=True, slots=True)
class HkExtractionResult:
    """一次文档级港股抽取的产物与切片统计。"""

    facts: tuple[HkFact, ...] = ()
    chunks_by_kind: Mapping[str, int] = field(default_factory=dict)

    @property
    def facts_by_kind(self) -> dict[str, int]:
        counts: dict[str, int] = {}
        for fact in self.facts:
            counts[fact.kind] = counts.get(fact.kind, 0) + 1
        return counts

    @property
    def facts_total(self) -> int:
        return len(self.facts)

    @property
    def facts_verified(self) -> int:
        return sum(1 for fact in self.facts if fact.verify_status == "verified")

    @property
    def facts_fuzzy(self) -> int:
        return sum(1 for fact in self.facts if fact.verify_status == "verified_fuzzy")

    @property
    def facts_unverified(self) -> int:
        return sum(1 for fact in self.facts if fact.verify_status == "unverified")


# --- 章节路由 ------------------------------------------------------------------------------------


def routed_section_kind(section: SectionLike) -> str | None:
    """章节 → 路由键（``KIND_BY_SECTION`` 的 key）；不是港股事实章节时返回 None。

    先信章节 kind（``cornerstone`` / ``connected_transactions``），再对 ``other`` 或空 kind
    按标题关键词兜底（繁体「關連交易/基石投資者/包銷」与简体混排都能路由）。
    已经归类为 A 股章节（如 ``related_transactions``/``shareholders``）的不参与港股路由。
    """
    kind = str(getattr(section, "kind", "") or "")
    if kind in KIND_BY_SECTION:
        return kind
    if kind not in {"", "other"}:
        return None

    title = _normalized_title(section)
    if not title:
        return None
    if any(keyword in title for keyword in _CONNECTED_TITLE_KEYWORDS):
        return "connected_transactions"
    if any(keyword in title for keyword in _CORNERSTONE_TITLE_KEYWORDS):
        return "cornerstone"
    if any(keyword in title for keyword in _UNDERWRITING_TITLE_KEYWORDS):
        return "underwriting"
    return None


def fact_kind_for_section(section: SectionLike) -> str | None:
    """章节 → 事实类型（``cornerstone_investor`` / ``connected_transaction`` / ``underwriter``）。"""
    routed = routed_section_kind(section)
    return KIND_BY_SECTION.get(routed) if routed is not None else None


def plan_hk_chunks(
    sections: Sequence[SectionLike],
    pages: Mapping[int, str] | Sequence[PageLike],
    tables: Sequence[TableLike],
    kind: str | None = None,
    budget: int = DEFAULT_CHUNK_BUDGET,
) -> list[ExtractChunk]:
    """把港股事实章节切成抽取切片（T11 的切分规则）。

    ``kind`` 可以是事实类型（``underwriter``）、路由键（``underwriting``）、逗号分隔的多个值，
    或 ``None``/``*``/``all`` 表示三类都要。返回的 ``ExtractChunk.section_kind`` 保留 parse 的
    原章节 kind，事实类型用 ``fact_kind_for_section`` / ``KIND_BY_SECTION`` 查。
    """
    if budget < 1:
        raise ValueError("budget must be a positive token count")
    wanted = _wanted_routed_kinds(kind)

    planned: list[ExtractChunk] = []
    for routed in _ROUTED_ORDER:
        if routed not in wanted:
            continue
        group = sorted(
            (section for section in sections if routed_section_kind(section) == routed),
            key=lambda section: section.ordinal,
        )
        if not group:
            continue
        # 每种事实单独规划：不同事实的章节互不吞页，ordinal 最后统一重排。
        planned.extend(plan_extraction_chunks(group, pages, tables, "*", budget))

    ordered = sorted(
        planned,
        key=lambda chunk: (chunk.section_ordinal, chunk.page_start, chunk.is_table, chunk.ordinal),
    )
    return [replace(chunk, ordinal=index) for index, chunk in enumerate(ordered)]


def _wanted_routed_kinds(kind: str | None) -> set[str]:
    if kind is None:
        return set(_ROUTED_ORDER)
    wanted: set[str] = set()
    for part in str(kind).replace(" ", "").split(","):
        if not part:
            continue
        if part in {"*", "all"}:
            return set(_ROUTED_ORDER)
        if part in KIND_BY_SECTION:
            wanted.add(part)
        elif part in KIND_BY_SECTION.values():
            wanted.update(routed for routed, fact_kind in KIND_BY_SECTION.items() if fact_kind == part)
        else:
            raise ValueError(f"unknown HK extract kind: {kind!r}")
    return wanted or set(_ROUTED_ORDER)


def _normalized_title(section: SectionLike) -> str:
    title = str(getattr(section, "title", "") or "")
    if not title:
        path = str(getattr(section, "path", "") or "")
        title = path.rsplit("/", 1)[-1]
    return normalize_text(title).lower()


# --- prompt 与模型调用 ---------------------------------------------------------------------------


def prompt_text(kind: str, version: str = PROMPT_VERSION) -> str:
    """读取 ``prompts/hk/<kind>.<version>.md``。"""
    if kind not in HK_FACT_KINDS:
        raise ValueError(f"unknown HK fact kind: {kind!r}")
    path = Path(__file__).resolve().parents[1] / "prompts" / "hk" / f"{kind}.{version}.md"
    return path.read_text(encoding="utf-8")


def build_messages(kind: str, chunks: Sequence[ExtractChunk]) -> list[dict[str, str]]:
    """按 M1 抽取的输入格式组装一次模型调用（system=prompt，user=切片 JSON）。"""
    payload = {
        "fact_kind": kind,
        "slices": [
            {
                "section_path": chunk.section_path,
                "page_start": chunk.page_start,
                "page_end": chunk.page_end,
                "is_table": chunk.is_table,
                "text": chunk.text,
            }
            for chunk in chunks
        ],
    }
    return [
        {"role": "system", "content": prompt_text(kind)},
        {"role": "user", "content": json.dumps(payload, ensure_ascii=False)},
    ]


def _default_completer(document_id: uuid.UUID, org_id: uuid.UUID | None) -> Completer:
    """公开招股书 → data_class 由 complete_json 按 documents.org_id 推导为 public。"""

    def complete(kind: str, messages: list[dict[str, str]]) -> dict[str, Any]:
        del kind  # 事实类型已经在 messages 里
        return complete_json(
            purpose="extract",
            messages=messages,
            schema=contracts.extraction_schema(),
            source_document_ids=[document_id],
            org_id=org_id,
            prompt_version=PROMPT_VERSION,
        )

    return complete


# --- 模型输出 → 事实 -----------------------------------------------------------------------------


def facts_from_response(
    response: Mapping[str, Any],
    *,
    kind: str,
    chunks: Sequence[ExtractChunk] = (),
    pages: Mapping[int, str] | None = None,
    ocr_pages: Collection[int] = (),
    document_id: uuid.UUID | None = None,
    model: str | None = None,
) -> list[HkFact]:
    """校验一次模型输出（payload + 页码 + 引用），丢弃不可用的条目。

    `pages` 缺省时用切片文本作为校验窗口（表格切片同样覆盖，因为切片已含 ``cell | cell`` 行）。
    """
    if kind not in HK_FACT_KINDS:
        raise ValueError(f"unknown HK fact kind: {kind!r}")

    items = response.get("facts")
    if not isinstance(items, list):
        logger.warning("hk_extract: ignoring {kind} response without a facts array", kind=kind)
        return []

    window = dict(pages) if pages is not None else _chunk_pages(chunks)
    ocr = {int(page) for page in ocr_pages}
    facts: list[HkFact] = []
    for item in items:
        if not isinstance(item, Mapping):
            logger.warning("hk_extract: dropping non-object {kind} fact", kind=kind)
            continue
        if item.get("kind") != kind:
            logger.warning(
                "hk_extract: dropping fact of unexpected kind {actual} while extracting {expected}",
                actual=item.get("kind"),
                expected=kind,
            )
            continue
        payload = item.get("payload")
        if not isinstance(payload, Mapping):
            logger.warning("hk_extract: dropping {kind} fact without an object payload", kind=kind)
            continue
        if not _payload_is_valid(kind, payload):
            logger.warning("hk_extract: dropping {kind} fact with an invalid payload", kind=kind)
            continue

        quote = item.get("quote")
        page_start = item.get("page_start")
        page_end = item.get("page_end")
        if not isinstance(quote, str) or not quote.strip():
            logger.warning("hk_extract: dropping {kind} fact without a quote", kind=kind)
            continue
        if not _is_page_number(page_start) or not _is_page_number(page_end):
            logger.warning("hk_extract: dropping {kind} fact with invalid page numbers", kind=kind)
            continue
        if page_start < 1 or page_end < page_start or page_end - page_start > 1:
            logger.warning(
                "hk_extract: dropping {kind} fact with page range {start}-{end}",
                kind=kind,
                start=page_start,
                end=page_end,
            )
            continue

        page_range = range(page_start, page_end + 1)
        check = verify_quote(quote, window, page_start, page_end, ocr=any(page in ocr for page in page_range))
        role = payload.get("role") if kind == "underwriter" else None
        quote_source = HkQuote(
            quote=quote,
            page_start=page_start,
            page_end=page_end,
            verify_status=check.status,
            similarity=check.similarity,
            role=str(role) if isinstance(role, str) and role else None,
        )
        facts.append(
            HkFact(
                kind=kind,
                payload=dict(payload),
                quotes=(quote_source,),
                merge_key=hk_merge_key(kind, payload),
                document_id=document_id,
                model=model,
                prompt_version=PROMPT_VERSION,
            )
        )
    return facts


def extract_hk_chunks(
    kind: str,
    chunks: Sequence[ExtractChunk],
    *,
    document_id: uuid.UUID,
    org_id: uuid.UUID | None = None,
    model: str | None = None,
    pages: Mapping[int, str] | None = None,
    ocr_pages: Collection[int] = (),
    complete: Completer | None = None,
) -> list[HkFact]:
    """对一种事实的切片分批调用模型（``complete_json(purpose="extract")``）并校验引用。"""
    if kind not in HK_FACT_KINDS:
        raise ValueError(f"unknown HK fact kind: {kind!r}")
    if not chunks:
        return []

    completer = complete or _default_completer(document_id, org_id)
    max_tokens, max_slices = contracts.extract_batching()
    facts: list[HkFact] = []
    for batch in batch_slices(list(chunks), max_tokens, max_slices):
        response = completer(kind, build_messages(kind, batch))
        facts.extend(
            facts_from_response(
                response,
                kind=kind,
                chunks=batch,
                pages=pages,
                ocr_pages=ocr_pages,
                document_id=document_id,
                model=model,
            )
        )
    return facts


def extract_hk_facts(
    *,
    sections: Sequence[SectionLike],
    pages: Mapping[int, str] | Sequence[PageLike],
    tables: Sequence[TableLike],
    document_id: uuid.UUID,
    org_id: uuid.UUID | None = None,
    ocr_pages: Collection[int] = (),
    model: str | None = None,
    budget: int = DEFAULT_CHUNK_BUDGET,
    complete: Completer | None = None,
) -> HkExtractionResult:
    """文档级入口：三类事实各自规划切片 → 抽取 → 合并（Celery 接线在 tasks.py，不在本任务路径内）。"""
    page_map = _page_map(pages)
    chunks_by_kind: dict[str, int] = {}
    facts: list[HkFact] = []
    for kind in HK_FACT_KINDS:
        planned = plan_hk_chunks(sections, page_map, tables, kind=kind, budget=budget)
        chunks_by_kind[kind] = len(planned)
        if not planned:
            continue
        raw = extract_hk_chunks(
            kind,
            planned,
            document_id=document_id,
            org_id=org_id,
            model=model,
            pages=page_map,
            ocr_pages=ocr_pages,
            complete=complete,
        )
        facts.extend(merge_hk_facts(raw))
    return HkExtractionResult(facts=tuple(facts), chunks_by_kind=chunks_by_kind)


def disclosure_basis(facts: Sequence[HkFact]) -> list[HkFact]:
    """HK-05 的披露基准：只保留参与规则的 ``connected_transaction`` 事实。"""
    return [
        fact
        for fact in facts
        if fact.kind == "connected_transaction" and fact.verify_status in DISCLOSURE_BASIS_STATUSES
    ]


# --- map-reduce 合并 -----------------------------------------------------------------------------


def merge_hk_facts(facts: Sequence[HkFact]) -> list[HkFact]:
    """按 ``merge_key`` 合并：引用全部保留，取值冲突的两条都保留并标 ``conflict``。

    承销团的 ``role`` 不参与冲突判断：同一机构多角色合并成一条，``payload["role"]`` 取
    ``ROLE_PRECEDENCE`` 中最高的角色（契约只允许单个 role），完整集合见 ``HkFact.roles``。
    """
    groups: dict[str, list[HkFact]] = {}
    for fact in facts:
        groups.setdefault(fact.merge_key or hk_merge_key(fact.kind, fact.payload), []).append(fact)

    merged: list[HkFact] = []
    for key, group in groups.items():
        clusters: list[dict[str, Any]] = []
        members: list[list[HkFact]] = []
        for fact in group:
            comparable = _comparable_payload(fact.kind, fact.payload)
            for index, cluster in enumerate(clusters):
                if _compatible(cluster, comparable):
                    clusters[index] = _fill_missing(cluster, comparable)
                    members[index].append(fact)
                    break
            else:
                clusters.append(dict(comparable))
                members.append([fact])
        conflict = len(clusters) > 1
        for cluster_payload, cluster_sources in zip(clusters, members, strict=True):
            merged.append(_merged_fact(key, cluster_payload, cluster_sources, conflict=conflict))
    return merged


def _merged_fact(
    key: str, payload: Mapping[str, Any], sources: Sequence[HkFact], *, conflict: bool
) -> HkFact:
    first = sources[0]
    quotes = _dedupe_quotes([quote for fact in sources for quote in fact.quotes])
    merged_payload = dict(payload)
    if first.kind == "underwriter":
        roles = _ordered_roles(quote.role for quote in quotes)
        if roles:
            merged_payload["role"] = roles[0]
    return HkFact(
        kind=first.kind,
        payload=merged_payload,
        quotes=quotes,
        merge_key=key,
        conflict=conflict,
        document_id=first.document_id,
        model=first.model,
        prompt_version=first.prompt_version,
    )


def _comparable_payload(kind: str, payload: Mapping[str, Any]) -> dict[str, Any]:
    """合并比较用的 payload；承销团的 role 不参与比较（同一机构多角色要合并）。"""
    if kind == "underwriter":
        return {name: value for name, value in payload.items() if name != "role"}
    return dict(payload)


def _ordered_roles(roles: Iterable[str | None]) -> tuple[str, ...]:
    found = {role for role in roles if role}
    return tuple(role for role in ROLE_PRECEDENCE if role in found)


def _dedupe_quotes(quotes: Sequence[HkQuote]) -> tuple[HkQuote, ...]:
    seen: set[tuple[str, int, int]] = set()
    unique: list[HkQuote] = []
    for quote in quotes:
        key = (normalize_text(quote.quote), quote.page_start, quote.page_end)
        if key in seen:
            continue
        seen.add(key)
        unique.append(quote)
    return tuple(unique)


def hk_merge_key(kind: str, payload: Mapping[str, Any]) -> str:
    """``<kind>:<subject>:<object>:<field-key>``（与 merge.merge_key_for 同格式）。"""
    identity = _IDENTITY_FIELDS.get(kind)
    if identity is None:
        raise ValueError(f"unknown HK fact kind: {kind!r}")
    raw = "\x1f".join(f"{name}={_canonical(payload.get(name))}" for name in identity)
    field_key = hashlib.sha256(raw.encode("utf-8")).hexdigest()[:16]
    subject = _canonical(payload.get(_SUBJECT_FIELDS.get(kind, "")))
    obj = _canonical(payload.get(_OBJECT_FIELDS.get(kind, "")))
    return f"{kind}:{subject}:{obj}:{field_key}"


def _compatible(left: Mapping[str, Any], right: Mapping[str, Any]) -> bool:
    """共同出现的字段取值一致即兼容；缺字段不算冲突。"""
    for name in set(left) & set(right):
        left_value = left[name]
        right_value = right[name]
        if left_value is None or right_value is None:
            continue
        if _canonical(left_value) != _canonical(right_value):
            return False
    return True


def _fill_missing(base: dict[str, Any], extra: Mapping[str, Any]) -> dict[str, Any]:
    result = dict(base)
    for name, value in extra.items():
        if value is None:
            continue
        if result.get(name) is None:
            result[name] = value
    return result


def _canonical(value: Any) -> str:
    """比较用的规范形式：十进制字符串按数值比较，文本去空白并统一全半角。

    ``raw_text`` 只是原文留档，不参与取值比较（否则 ``120,000千港元`` 与 ``120000千港元``
    会被当成冲突）。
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


# --- 小工具 --------------------------------------------------------------------------------------


def _payload_is_valid(kind: str, payload: Mapping[str, Any]) -> bool:
    try:
        jsonschema.validate(instance=dict(payload), schema=contracts.payload_schema(kind))
    except jsonschema.ValidationError:
        return False
    return True


def _is_page_number(value: Any) -> TypeGuard[int]:
    return isinstance(value, int) and not isinstance(value, bool)


def _page_map(pages: Mapping[int, str] | Sequence[PageLike]) -> dict[int, str]:
    if isinstance(pages, Mapping):
        return {int(page_no): text for page_no, text in pages.items()}
    return {int(page.page_no): page.text for page in pages}


def _chunk_pages(chunks: Sequence[ExtractChunk]) -> dict[int, str]:
    """切片文本按页拼接，作为缺省引用校验窗口。"""
    texts: dict[int, str] = {}
    for chunk in chunks:
        for page_no in range(chunk.page_start, chunk.page_end + 1):
            existing = texts.get(page_no)
            texts[page_no] = f"{existing}\n{chunk.text}" if existing else chunk.text
    return texts
