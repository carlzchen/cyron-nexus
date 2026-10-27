"""GLEIF layer: LEI registry record plus direct / ultimate parent (spec 10.2 layer 4).

GLEIF is a JSON:API service. A valid LEI gives us the legal record
(``/lei-records/{lei}``) and, when the entity reports Level 2 data, its direct and
ultimate parents. ``404`` with ``errors[].detail == "Related resource not found"``
means the entity simply has no parent data for that relation: that is
``not_applicable``, not an upstream error, so it must not be retried.

Entities without an LEI are looked up with ``filter[fulltext]`` (the legal-name
filter is an exact match and too strict for user input). A candidate is only
adopted when its name matches exactly after NFKC, whitespace removal, bracket
normalisation and traditional -> simplified folding; English and Chinese names are
never merged, only an identical LEI identifies the same company.
"""

from __future__ import annotations

import re
import unicodedata
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from typing import Any, Literal

import httpx
from loguru import logger
from sqlalchemy.orm import Session

from nexus_common.errors import TransientError
from nexus_common.http import client as make_client
from nexus_registry.service.types import (
    EntityView,
    FactKind,
    ProviderName,
    Skipped,
    SkipReason,
)

GLEIF_API_BASE = "https://api.gleif.org/api/v1"
GLEIF_HEADERS = {"Accept": "application/vnd.api+json"}
GLEIF_CACHE_TTL_DAYS = 30
SEARCH_PAGE_SIZE = 10

#: GLEIF entity status -> contracts/types/registry.schema.json#/$defs/basic.status.
_STATUS_MAP: dict[str, str] = {
    "ACTIVE": "active",
    "INACTIVE": "other",
    "MERGED": "deregistered",
    "RETIRED": "deregistered",
    "LAPSED": "deregistered",
    "CANCELLED": "deregistered",
    "ANNULLED": "revoked",
}

# Parent endpoints walked in this order; the first fact in the result is the direct parent.
_PARENT_RELATIONS: tuple[tuple[Literal["direct", "ultimate"], str], ...] = (
    ("direct", "direct-parent"),
    ("ultimate", "ultimate-parent"),
)

#: Minimal traditional -> simplified folding for company names. Exact matching must
#: compare 華/华 etc. as equal; no fuzzy matching happens across languages.
_TRAD_TO_SIMP = str.maketrans(
    {
        "華": "华",
        "國": "国",
        "際": "际",
        "實": "实",
        "業": "业",
        "資": "资",
        "產": "产",
        "團": "团",
        "電": "电",
        "網": "网",
        "絡": "络",
        "貿": "贸",
        "發": "发",
        "創": "创",
        "銀": "银",
        "證": "证",
        "險": "险",
        "責": "责",
        "任": "任",
        "臺": "台",
        "灣": "湾",
        "澳": "澳",
        "門": "门",
        "運": "运",
        "輸": "输",
        "物": "物",
        "流": "流",
        "能": "能",
        "源": "源",
        "環": "环",
        "境": "境",
        "醫": "医",
        "藥": "药",
        "機": "机",
        "械": "械",
        "設": "设",
        "備": "备",
        "築": "筑",
        "顧": "顾",
        "問": "问",
        "廣": "广",
        "東": "东",
        "蘇": "苏",
        "遼": "辽",
        "寧": "宁",
        "陝": "陕",
        "慶": "庆",
        "廈": "厦",
        "貴": "贵",
        "雲": "云",
        "肅": "肃",
        "龍": "龙",
        "內": "内",
        "蒙": "蒙",
        "達": "达",
        "豐": "丰",
        "順": "顺",
        "興": "兴",
        "億": "亿",
        "萬": "万",
        "聯": "联",
        "傳": "传",
        "媒": "媒",
        "娛": "娱",
        "樂": "乐",
        "體": "体",
        "遊": "游",
        "飲": "饮",
        "農": "农",
        "漁": "渔",
        "礦": "矿",
        "煉": "炼",
        "鋼": "钢",
        "鐵": "铁",
        "學": "学",
        "術": "术",
        "膠": "胶",
        "紡": "纺",
        "織": "织",
        "裝": "装",
        "訊": "讯",
        "導": "导",
        "顯": "显",
        "軟": "软",
        "統": "统",
        "數": "数",
        "據": "据",
        "應": "应",
        "開": "开",
        "計": "计",
        "研": "研",
        "錢": "钱",
        "爾": "尔",
        "爲": "为",
        "為": "为",
        "與": "与",
        "專": "专",
        "戶": "户",
        "長": "长",
        "陽": "阳",
        "陰": "阴",
        "馬": "马",
        "鳥": "鸟",
        "魚": "鱼",
        "車": "车",
        "輪": "轮",
        "來": "来",
        "個": "个",
        "們": "们",
        "時": "时",
        "動": "动",
        "騰": "腾",
        "壽": "寿",
        "貸": "贷",
        "債": "债",
        "權": "权",
        "轉": "转",
        "讓": "让",
        "買": "买",
        "賣": "卖",
        "貨": "货",
        "幣": "币",
        "價": "价",
        "額": "额",
        "帳": "账",
        "單": "单",
        "稅": "税",
        "報": "报",
        "審": "审",
        "屬": "属",
        "燈": "灯",
        "飾": "饰",
        "紙": "纸",
        "詢": "询",
        "託": "托",
        "賃": "赁",
        "擔": "担",
        "財": "财",
        "鐘": "钟",
        "錶": "表",
        "寶": "宝",
        "覽": "览",
        "儀": "仪",
        "區": "区",
        "塊": "块",
        "鏈": "链",
        "構": "构",
        "夠": "够",
        "場": "场",
        "廠": "厂",
        "參": "参",
        "嚴": "严",
        "準": "准",
        "衛": "卫",
        "營": "营",
        "銷": "销",
        "購": "购",
        "進": "进",
        "邊": "边",
        "過": "过",
        "還": "还",
        "這": "这",
        "總": "总",
        "結": "结",
        "給": "给",
        "續": "续",
        "繼": "继",
        "線": "线",
        "維": "维",
        "護": "护",
        "質": "质",
        "標": "标",
        "樣": "样",
        "規": "规",
        "範": "范",
        "則": "则",
        "獎": "奖",
        "補": "补",
        "貼": "贴",
        "贊": "赞",
        "禮": "礼",
    }
)

_BRACKETED_RE = re.compile(r"[()\[\]【】{}]")


@dataclass(frozen=True, slots=True)
class RegistryFactDraft:
    """One `registry_facts` row before it is written by the lookup service."""

    fact_kind: FactKind
    payload: dict[str, Any]
    queried_at: datetime
    valid_until: datetime
    provider: ProviderName = "gleif"
    lei: str | None = None
    #: Not part of the `basic` payload contract (additionalProperties=false); kept as
    #: provider metadata so callers can still use the GLEIF jurisdiction.
    jurisdiction: str | None = None


@dataclass(frozen=True, slots=True)
class ProviderCallDraft:
    """Audit metadata for one upstream call (destination: `provider_calls`)."""

    operation: str
    outcome: Literal["ok", "error"]
    status_code: int | None = None
    detail: str | None = None
    provider: ProviderName = "gleif"


class ProviderResult(list[RegistryFactDraft]):
    """The drafts of one lookup, plus the skipped reasons and upstream calls.

    Subclasses ``list`` so ``lookup`` remains the ``list[RegistryFactDraft]`` promised by
    the task while still carrying the ``skipped`` detail required by the acceptance
    criteria (a 404 parent is not a hidden failure).
    """

    skipped: list[Skipped]
    calls: list[ProviderCallDraft]

    def __init__(
        self,
        facts: Iterable[RegistryFactDraft] = (),
        *,
        skipped: Iterable[Skipped] = (),
        calls: Iterable[ProviderCallDraft] = (),
    ) -> None:
        super().__init__(facts)
        self.skipped = list(skipped)
        self.calls = list(calls)

    @property
    def facts(self) -> list[RegistryFactDraft]:
        return list(self)

    @property
    def provider_calls(self) -> list[ProviderCallDraft]:
        """Alias for `calls`, matching the `provider_calls` table name."""
        return self.calls


@dataclass(frozen=True, slots=True)
class _Candidate:
    lei: str
    names: tuple[str, ...]


class _GleifResponseError(Exception):
    """A non-retryable GLEIF response (the caller records `skipped(error)`)."""


class GleifProvider:
    """GLEIF provider: LEI lookup and direct / ultimate parent facts."""

    name: ProviderName = "gleif"

    def __init__(self, client: httpx.Client | None = None) -> None:
        self._client = client
        self._pending: list[Skipped] = []

    @property
    def client(self) -> httpx.Client:
        # Production passes nexus_common.http.client("gleif"); tests pass a respx-backed client.
        if self._client is None:
            self._client = make_client("gleif", base_url=GLEIF_API_BASE)
        return self._client

    def available(self) -> bool:
        """GLEIF is a free, keyless public API, so the layer is always available."""
        return True

    def skip_reason(self, *, private_entity: bool, env: str) -> SkipReason | None:
        if private_entity:
            return "private_entity"
        if not self.available():
            return "disabled"
        return None

    # -- Provider protocol ---------------------------------------------------------------

    def fetch(self, *, entity: EntityView, fact_kind: FactKind, session: Session) -> dict[str, Any] | None:
        """Single-kind adapter for the M1 chain; `lookup` is the richer entry point."""
        for draft in self.lookup(entity, {fact_kind}):
            if draft.fact_kind == fact_kind:
                return draft.payload
        return None

    def fetch_many(
        self, *, entity: EntityView, fact_kind: FactKind, session: Session
    ) -> list[dict[str, Any]]:
        result = self.lookup(entity, {fact_kind})
        self._pending = result.skipped
        # A failed direct or ultimate lookup must not be cached as a complete parent set.
        if any(skip.reason in {"error", "rate_limited", "circuit_open"} for skip in result.skipped):
            return []
        return [draft.payload for draft in result if draft.fact_kind == fact_kind]

    def drain_skipped(self) -> list[Skipped]:
        pending, self._pending = self._pending, []
        return pending

    # -- Public API ----------------------------------------------------------------------

    def lookup(self, entity: EntityView, fact_kinds: Iterable[str]) -> ProviderResult:
        """Return drafts for the requested kinds; unsupported kinds are ignored."""
        kinds = {str(kind) for kind in fact_kinds}
        result = ProviderResult()

        lei = _entity_lei(entity)
        if lei is not None:
            if not is_valid_lei(lei):
                result.skipped.append(
                    Skipped(provider="gleif", reason="not_applicable", detail=f"invalid LEI: {lei}")
                )
                return result
        else:
            lei = self._resolve_lei(entity, result)
            if lei is None:
                return result

        queried_at = datetime.now(UTC)
        if "basic" in kinds:
            self._add_basic(lei, queried_at, result)
        if "parent" in kinds:
            self._add_parents(lei, queried_at, result)
        return result

    # -- Lookup steps --------------------------------------------------------------------

    def _resolve_lei(self, entity: EntityView, result: ProviderResult) -> str | None:
        name = entity.name.strip()
        if not name:
            result.skipped.append(
                Skipped(provider="gleif", reason="not_applicable", detail="entity has no name")
            )
            return None

        try:
            candidates = self._search(name, result)
        except _GleifResponseError as exc:
            result.skipped.append(Skipped(provider="gleif", reason="error", detail=str(exc)))
            return None

        match = next((candidate for candidate in candidates if _matches_name(name, candidate)), None)
        if match is None:
            result.skipped.append(
                Skipped(
                    provider="gleif",
                    reason="not_applicable",
                    detail=f"no exact name match among {len(candidates)} candidates",
                )
            )
            return None
        return match.lei

    def _add_basic(self, lei: str, queried_at: datetime, result: ProviderResult) -> None:
        try:
            response_payload = self._get(result, "lei-records", f"/lei-records/{lei}")
        except _GleifResponseError as exc:
            result.skipped.append(Skipped(provider="gleif", reason="error", detail=str(exc)))
            return
        if response_payload is None:
            result.skipped.append(
                Skipped(provider="gleif", reason="not_applicable", detail=f"LEI {lei} not found")
            )
            return
        record = _resource(response_payload)
        if record is None:
            result.skipped.append(Skipped(provider="gleif", reason="error", detail="LEI record has no data"))
            return
        attributes = _record_attributes(record)
        entity_attributes = _entity_attributes(attributes)
        name = _legal_name(entity_attributes)
        if not name:
            result.skipped.append(
                Skipped(provider="gleif", reason="error", detail="LEI record has no legal name")
            )
            return

        payload: dict[str, Any] = {"name": name}
        status_text = _text(entity_attributes.get("status"))
        if status_text:
            payload["status_text"] = status_text
            mapped = _STATUS_MAP.get(status_text.upper())
            if mapped:
                payload["status"] = mapped
        address = _registered_address(entity_attributes)
        if address:
            payload["registered_address"] = address
        established_on = _iso_date(entity_attributes.get("creationDate"))
        if established_on:
            payload["established_on"] = established_on

        result.append(
            RegistryFactDraft(
                fact_kind="basic",
                payload=payload,
                queried_at=queried_at,
                valid_until=queried_at + timedelta(days=GLEIF_CACHE_TTL_DAYS),
                lei=lei,
                jurisdiction=_text(entity_attributes.get("jurisdiction")),
            )
        )

    def _add_parents(self, lei: str, queried_at: datetime, result: ProviderResult) -> None:
        found = False
        for relation, segment in _PARENT_RELATIONS:
            try:
                response_payload = self._get(result, segment, f"/lei-records/{lei}/{segment}")
            except _GleifResponseError as exc:
                result.skipped.append(Skipped(provider="gleif", reason="error", detail=f"{segment}: {exc}"))
                continue
            if response_payload is None:
                # 404 + "Related resource not found": the entity reports no such parent.
                continue
            record = _resource(response_payload)
            if record is None:
                result.skipped.append(Skipped(provider="gleif", reason="error", detail=f"{segment}: no data"))
                continue

            attributes = _record_attributes(record)
            parent_lei = _text(attributes.get("lei")) or _text(record.get("id"))
            if parent_lei and parent_lei.upper() == lei.upper():
                logger.debug("gleif: ignoring self {relation} parent {lei}", relation=relation, lei=lei)
                continue
            parent_name = _legal_name(_entity_attributes(attributes))
            if not parent_name:
                continue

            payload: dict[str, Any] = {"parent_name": parent_name, "relation": relation}
            if parent_lei:
                payload["parent_lei"] = parent_lei
            result.append(
                RegistryFactDraft(
                    fact_kind="parent",
                    payload=payload,
                    queried_at=queried_at,
                    valid_until=queried_at + timedelta(days=GLEIF_CACHE_TTL_DAYS),
                    lei=parent_lei,
                )
            )
            found = True

        if not found and not any(skip.reason == "error" for skip in result.skipped):
            result.skipped.append(
                Skipped(
                    provider="gleif",
                    reason="not_applicable",
                    detail="no direct or ultimate parent data",
                )
            )

    def _search(self, name: str, result: ProviderResult) -> list[_Candidate]:
        payload = self._get(
            result,
            "search",
            "/lei-records",
            params={"filter[fulltext]": name, "page[size]": str(SEARCH_PAGE_SIZE)},
        )
        if payload is None:
            return []
        return _candidates(payload)

    # -- HTTP ----------------------------------------------------------------------------

    def _get(
        self,
        result: ProviderResult,
        operation: str,
        path: str,
        *,
        params: dict[str, str] | None = None,
    ) -> dict[str, Any] | None:
        """GET one GLEIF resource; `None` means a 404 (no such record / no relation)."""
        try:
            response = self.client.get(
                f"{GLEIF_API_BASE}{path}",
                params=params,
                headers=GLEIF_HEADERS,
            )
        except TransientError:
            result.calls.append(ProviderCallDraft(operation=operation, outcome="error"))
            raise
        except httpx.HTTPError as exc:
            result.calls.append(ProviderCallDraft(operation=operation, outcome="error", detail=str(exc)))
            raise TransientError(f"gleif {operation}: {type(exc).__name__}: {exc}") from exc

        status = response.status_code
        if status == 429 or status >= 500:
            result.calls.append(ProviderCallDraft(operation=operation, outcome="error", status_code=status))
            raise TransientError(f"gleif {operation}: HTTP {status}")

        if status == 404:
            # A parent 404 is a normal "not reporting" answer, not a failed call.
            result.calls.append(ProviderCallDraft(operation=operation, outcome="ok", status_code=status))
            return None

        if status >= 400:
            result.calls.append(ProviderCallDraft(operation=operation, outcome="error", status_code=status))
            raise _GleifResponseError(f"gleif {operation}: HTTP {status}")

        try:
            payload = response.json()
        except ValueError as exc:
            result.calls.append(ProviderCallDraft(operation=operation, outcome="error", status_code=status))
            raise _GleifResponseError(f"gleif {operation}: invalid JSON") from exc
        if not isinstance(payload, dict):
            result.calls.append(ProviderCallDraft(operation=operation, outcome="error", status_code=status))
            raise _GleifResponseError(f"gleif {operation}: unexpected response body")

        result.calls.append(ProviderCallDraft(operation=operation, outcome="ok", status_code=status))
        return payload


# --------------------------------------------------------------------------------------
# Normalisation / parsing helpers
# --------------------------------------------------------------------------------------


def is_valid_lei(value: str) -> bool:
    """ISO 17442 check: 18 alphanumeric characters + 2 digits, whole number mod 97 == 1."""
    text = value.strip().upper()
    if len(text) != 20 or not text.isalnum() or not text[18:].isdigit():
        return False
    converted: list[str] = []
    for char in text[:18]:
        if char.isdigit():
            converted.append(char)
        elif "A" <= char <= "Z":
            converted.append(str(ord(char) - 55))
        else:
            return False
    return int("".join(converted) + text[18:]) % 97 == 1


def normalize_name_key(value: str) -> str:
    """NFKC + traditional/simplified folding + bracket/whitespace removal.

    Only the bracket characters are dropped, not their contents: ``耐克（中国）`` and
    ``耐克中国`` are the same name, while an English alias in brackets stays distinct
    (English and Chinese names are never merged, only an identical LEI is).
    """
    folded = unicodedata.normalize("NFKC", value).casefold().translate(_TRAD_TO_SIMP)
    previous: str | None = None
    while previous != folded:
        previous = folded
        folded = _BRACKETED_RE.sub("", folded)
    return re.sub(r"\s+", "", folded)


def _entity_lei(entity: EntityView) -> str | None:
    if entity.lei and entity.lei.strip():
        return entity.lei.strip().upper()
    for key, value in (entity.attrs or {}).items():
        if str(key).lower() in {"lei", "gleif_lei"} and isinstance(value, str) and value.strip():
            return value.strip().upper()
    return None


def _matches_name(name: str, candidate: _Candidate) -> bool:
    key = normalize_name_key(name)
    if not key:
        return False
    return any(normalize_name_key(candidate_name) == key for candidate_name in candidate.names)


def _candidates(payload: dict[str, Any]) -> list[_Candidate]:
    data = payload.get("data")
    if not isinstance(data, list):
        return []
    candidates: list[_Candidate] = []
    for record in data:
        if not isinstance(record, dict):
            continue
        attributes = _record_attributes(record)
        lei = _text(attributes.get("lei")) or _text(record.get("id"))
        if not lei:
            continue
        names: list[str] = []
        entity_attributes = _entity_attributes(attributes)
        legal_name = _legal_name(entity_attributes)
        if legal_name:
            names.append(legal_name)
        for other in entity_attributes.get("transliteratedOtherNames") or []:
            if isinstance(other, dict):
                name = _text(other.get("name"))
                if name:
                    names.append(name)
        if names:
            candidates.append(_Candidate(lei=lei, names=tuple(names)))
    return candidates


def _record_attributes(record: dict[str, Any]) -> dict[str, Any]:
    attributes = record.get("attributes")
    return attributes if isinstance(attributes, dict) else {}


def _resource(payload: dict[str, Any]) -> dict[str, Any] | None:
    data = payload.get("data")
    return data if isinstance(data, dict) else None


def _entity_attributes(attributes: dict[str, Any]) -> dict[str, Any]:
    entity = attributes.get("entity")
    return entity if isinstance(entity, dict) else {}


def _legal_name(entity_attributes: dict[str, Any]) -> str | None:
    legal_name = entity_attributes.get("legalName")
    if not isinstance(legal_name, dict):
        return None
    return _text(legal_name.get("name"))


def _registered_address(entity_attributes: dict[str, Any]) -> str | None:
    address = entity_attributes.get("legalAddress") or entity_attributes.get("headquartersAddress")
    if not isinstance(address, dict):
        return None
    parts: list[str] = []
    lines = address.get("addressLines")
    if isinstance(lines, list):
        for line in lines:
            value = _text(line)
            if value:
                parts.append(value)
    for key in (
        "addressNumber",
        "addressNumberWithinBuilding",
        "mailRouting",
        "city",
        "region",
        "postalCode",
        "country",
    ):
        value = _text(address.get(key))
        if value:
            parts.append(value)
    return ", ".join(parts) if parts else None


def _iso_date(value: Any) -> str | None:
    text = _text(value)
    if not text:
        return None
    try:
        return date.fromisoformat(text[:10]).isoformat()
    except ValueError:
        return None


def _text(value: Any) -> str | None:
    if isinstance(value, str):
        stripped = value.strip()
        return stripped or None
    return None
