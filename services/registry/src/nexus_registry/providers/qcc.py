"""企查查 Agent MCP layer (spec 10.2 layer 2, US-05 AC1/AC3/AC4).

The registry service is an MCP client of ``agent.qcc.com``. A missing key disables the
layer without failing the chain; the key is only ever put in the Authorization header and
never logged. A daily Redis counter plus a per-minute token bucket protect the paid quota.
When the quota is exhausted the layer reports ``skipped(quota_exhausted)``, records a
``provider_calls`` row and notes degradation level 2, then lets the next layer run.
"""

from __future__ import annotations

import json
import uuid
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from decimal import Decimal, InvalidOperation
from typing import Any

import httpx
import redis
from loguru import logger
from prometheus_client import Counter
from sqlalchemy.orm import Session

from nexus_common import degrade
from nexus_common.config import get_settings
from nexus_common.errors import TransientError
from nexus_common.http import client as make_client
from nexus_common.resilience import rate_limit
from nexus_registry.providers.gleif import ProviderResult, RegistryFactDraft
from nexus_registry.providers.quota import (
    ProviderCallRecord,
    QuotaLedger,
    record_provider_call,
)
from nexus_registry.service.store import validate_payload
from nexus_registry.service.types import (
    EntityView,
    FactKind,
    ProviderName,
    Skipped,
    SkipReason,
)

QCC_MCP_BASE = "https://agent.qcc.com"
QCC_MCP_ENDPOINT = f"{QCC_MCP_BASE}/mcp"
QCC_CACHE_TTL_DAYS = 30

#: fact_kind -> MCP tool name. Only the five kinds the paid registry actually serves.
QCC_TOOL_BY_FACT_KIND: dict[str, str] = {
    "basic": "company_basic",
    "shareholder": "company_shareholder",
    "officer": "company_officer",
    "investment": "company_investment",
    "change_record": "company_change_record",
}
QCC_SEARCH_TOOL: dict[str, str] = {
    "name": "search_company",
    "uscc": "search_company_by_uscc",
    "lei": "search_company_by_lei",
    "hk_cr_no": "search_company_by_hk_cr_no",
}

#: Alerting metric for invalid/revoked keys (edge case: 401/403 must not be retried).
QCC_AUTH_FAILURES = Counter(
    "nexus_qcc_auth_failures_total", "企查查 MCP calls rejected with 401/403"
)

_BASIC_FIELDS: tuple[str, ...] = (
    "name",
    "uscc",
    "established_on",
    "status",
    "status_text",
    "registered_capital",
    "legal_rep",
    "registered_address",
    "phone",
    "email",
    "business_scope",
    "deregistered_on",
)
_BASIC_ALIASES: dict[str, str] = {
    "companyName": "name",
    "company_name": "name",
    "creditCode": "uscc",
    "credit_code": "uscc",
    "establishDate": "established_on",
    "estiblishTime": "established_on",
    "regStatus": "status_text",
    "regCapital": "registered_capital",
    "legalPersonName": "legal_rep",
    "regLocation": "registered_address",
    "phoneNumber": "phone",
    "email": "email",
    "businessScope": "business_scope",
}
_STATUS_MAP = {
    "存续": "active",
    "在业": "active",
    "注销": "deregistered",
    "吊销": "revoked",
    "迁出": "moved_out",
}


class _QccResponseError(Exception):
    """A non-retryable MCP response (the caller records ``skipped(error)``)."""


class _QccAuthError(_QccResponseError):
    """401/403: the key is invalid or revoked; do not retry."""


@dataclass(frozen=True, slots=True)
class SearchCandidate:
    """One QCC search hit before the router turns it into a contract ``RegistrySearchHit``."""

    name: str
    uscc: str | None = None
    lei: str | None = None
    registered_address: str | None = None
    status_text: str | None = None
    confidence: str = "0"


class SearchResult(list[SearchCandidate]):
    """Candidates plus the skip reason/calls of one QCC search."""

    skipped: list[Skipped]
    calls: list[Any]

    def __init__(
        self,
        candidates: Iterable[SearchCandidate] = (),
        *,
        skipped: Iterable[Skipped] = (),
        calls: Iterable[Any] = (),
    ) -> None:
        super().__init__(candidates)
        self.skipped = list(skipped)
        self.calls = list(calls)


class QccProvider:
    """Paid registry layer. Never raises when the key is missing or the quota is exhausted."""

    name: ProviderName = "qcc_mcp"

    def __init__(
        self,
        *,
        client: httpx.Client | None = None,
        api_key: str | None = None,
        ledger: QuotaLedger | None = None,
        cache_lookup: Callable[[EntityView, str], bool] | None = None,
        call_sink: Callable[[ProviderCallRecord], None] | None = None,
        rate_limiter: Callable[[str, float, int], bool] | None = None,
        rate_per_min: int | None = None,
        org_id: uuid.UUID | None = None,
    ) -> None:
        self._client = client
        self._api_key = api_key
        self._ledger = ledger
        self._cache_lookup = cache_lookup
        self._call_sink = call_sink
        self._rate_limiter = rate_limiter
        self._rate_per_min = rate_per_min
        self._org_id = org_id

    # -- Availability ---------------------------------------------------------------------

    @property
    def api_key(self) -> str:
        if self._api_key is not None:
            return self._api_key.strip()
        return get_settings().qcc_api_key.get_secret_value().strip()

    def available(self) -> bool:
        return bool(self.api_key)

    @property
    def client(self) -> httpx.Client:
        if self._client is None:
            self._client = make_client("qcc_mcp", base_url=QCC_MCP_BASE)
        return self._client

    @property
    def ledger(self) -> QuotaLedger:
        if self._ledger is None:
            self._ledger = QuotaLedger()
        return self._ledger

    @property
    def rate_per_min(self) -> int:
        if self._rate_per_min is not None:
            return max(1, int(self._rate_per_min))
        return max(1, int(get_settings().qcc_rate_per_min))

    def skip_reason(self, *, private_entity: bool, env: str) -> SkipReason | None:
        if private_entity:
            return "private_entity"
        if not self.available():
            return "disabled"
        return None

    # -- Provider protocol ---------------------------------------------------------------

    def fetch(self, *, entity: EntityView, fact_kind: FactKind, session: Session) -> dict[str, Any] | None:
        for draft in self.lookup(entity, {fact_kind}):
            if draft.fact_kind == fact_kind:
                return draft.payload
        return None

    # -- Public API ----------------------------------------------------------------------

    def lookup(
        self,
        entity: EntityView,
        fact_kinds: Iterable[str],
        *,
        force_refresh: bool = False,
    ) -> ProviderResult:
        """Return one draft per fact kind. Missing key/quota become skip reasons, not errors."""
        kinds = [str(kind) for kind in fact_kinds]
        result = ProviderResult()

        if entity.is_private:
            result.skipped.append(Skipped(provider="qcc_mcp", reason="private_entity"))
            return result

        if not self.available():
            result.skipped.append(Skipped(provider="qcc_mcp", reason="disabled"))
            return result

        supported = [kind for kind in kinds if kind in QCC_TOOL_BY_FACT_KIND]
        unsupported = [kind for kind in kinds if kind not in QCC_TOOL_BY_FACT_KIND]
        if unsupported:
            result.skipped.append(
                Skipped(
                    provider="qcc_mcp",
                    reason="not_applicable",
                    detail=f"unsupported fact kinds: {', '.join(sorted(set(unsupported)))}",
                )
            )
        if not supported:
            return result

        if not force_refresh and self._cache_lookup is not None:
            supported = [kind for kind in supported if not self._cache_lookup(entity, kind)]
            if not supported:
                return result

        reserved = self.ledger.reserve("qcc_mcp", self._org_id or entity.org_id)
        if not reserved.ok:
            self._emit(
                ProviderCallRecord(
                    provider="qcc_mcp", operation="quota_reserve", outcome="quota_exhausted"
                )
            )
            degrade.note(2, "qcc_mcp")
            result.skipped.append(
                Skipped(
                    provider="qcc_mcp",
                    reason="quota_exhausted",
                    detail=f"daily quota exhausted; resets at {reserved.reset_at.isoformat()}",
                )
            )
            return result

        if not self._allow_rate():
            self._emit(
                ProviderCallRecord(
                    provider="qcc_mcp", operation="rate_limit", outcome="rate_limited"
                )
            )
            result.skipped.append(Skipped(provider="qcc_mcp", reason="rate_limited"))
            return result

        for kind in supported:
            try:
                payload = self._lookup_kind(entity, kind, result)
            except _QccAuthError as exc:
                QCC_AUTH_FAILURES.inc()
                result.skipped.append(Skipped(provider="qcc_mcp", reason="error", detail=str(exc)))
                break
            except _QccResponseError as exc:
                result.skipped.append(Skipped(provider="qcc_mcp", reason="error", detail=str(exc)))
                continue
            if payload is None:
                result.skipped.append(
                    Skipped(provider="qcc_mcp", reason="not_applicable", detail=f"no {kind} data")
                )
                continue
            try:
                validate_payload(kind, payload)  # type: ignore[arg-type]
            except Exception as exc:
                result.skipped.append(
                    Skipped(
                        provider="qcc_mcp",
                        reason="error",
                        detail=f"invalid {kind} payload: {type(exc).__name__}",
                    )
                )
                continue
            queried_at = datetime.now(UTC)
            result.append(
                RegistryFactDraft(
                    fact_kind=kind,  # type: ignore[arg-type]
                    payload=payload,
                    queried_at=queried_at,
                    valid_until=queried_at + timedelta(days=QCC_CACHE_TTL_DAYS),
                    provider="qcc_mcp",
                )
            )
        return result

    def search(
        self,
        query: str,
        *,
        query_type: str = "name",
        limit: int = 10,
        org_id: uuid.UUID | None = None,
    ) -> SearchResult:
        """Locate candidate companies by name/USCC/LEI/HK company number."""
        result = SearchResult()
        if not self.available():
            result.skipped.append(Skipped(provider="qcc_mcp", reason="disabled"))
            return result

        reserved = self.ledger.reserve("qcc_mcp", org_id or self._org_id)
        if not reserved.ok:
            self._emit(
                ProviderCallRecord(
                    provider="qcc_mcp", operation="quota_reserve", outcome="quota_exhausted"
                )
            )
            degrade.note(2, "qcc_mcp")
            result.skipped.append(
                Skipped(provider="qcc_mcp", reason="quota_exhausted")
            )
            return result
        if not self._allow_rate():
            self._emit(
                ProviderCallRecord(
                    provider="qcc_mcp", operation="rate_limit", outcome="rate_limited"
                )
            )
            result.skipped.append(Skipped(provider="qcc_mcp", reason="rate_limited"))
            return result

        tool = QCC_SEARCH_TOOL.get(query_type, QCC_SEARCH_TOOL["name"])
        try:
            data = self._call_tool(
                tool,
                {"keyword": query, "query": query, "limit": int(limit)},
                result.calls,
            )
        except _QccAuthError as exc:
            QCC_AUTH_FAILURES.inc()
            result.skipped.append(Skipped(provider="qcc_mcp", reason="error", detail=str(exc)))
            return result
        except _QccResponseError as exc:
            result.skipped.append(Skipped(provider="qcc_mcp", reason="error", detail=str(exc)))
            return result

        for item in _as_list(data, ("data", "list", "items", "results", "companies")):
            if not isinstance(item, dict):
                continue
            name = _text(_pick(item, "name", "companyName", "company_name", "Name"))
            if not name:
                continue
            result.append(
                SearchCandidate(
                    name=name,
                    uscc=_text(_pick(item, "uscc", "creditCode", "credit_code")),
                    lei=_text(_pick(item, "lei", "LEI")),
                    registered_address=_text(
                        _pick(item, "registered_address", "regLocation", "address")
                    ),
                    status_text=_text(_pick(item, "status_text", "regStatus", "status")),
                    confidence=_confidence(item),
                )
            )
            if len(result) >= limit:
                break
        return result

    # -- Lookup steps --------------------------------------------------------------------

    def _lookup_kind(self, entity: EntityView, kind: str, result: ProviderResult) -> dict[str, Any] | None:
        tool = QCC_TOOL_BY_FACT_KIND[kind]
        arguments: dict[str, Any] = {"keyword": entity.name, "name": entity.name}
        if entity.uscc:
            arguments["uscc"] = entity.uscc
        data = self._call_tool(tool, arguments, result.calls)
        return _normalise(kind, data)

    # -- HTTP ----------------------------------------------------------------------------

    def _allow_rate(self) -> bool:
        limiter = self._rate_limiter or rate_limit
        per_minute = self.rate_per_min
        try:
            return bool(limiter("qcc_mcp", per_minute / 60.0, per_minute))
        except redis.RedisError as exc:
            logger.warning(
                "qcc: rate limiter unavailable ({error}); allowing the call",
                error=type(exc).__name__,
            )
            degrade.note(2, "qcc_mcp")
            return True

    def _call_tool(self, tool: str, arguments: dict[str, Any], calls: list[Any]) -> Any:
        headers = {
            "Authorization": f"Bearer {self.api_key}",
            "Accept": "application/json",
            "Content-Type": "application/json",
        }
        body = {
            "jsonrpc": "2.0",
            "id": f"registry-{uuid.uuid4().hex[:12]}",
            "method": "tools/call",
            "params": {"name": tool, "arguments": arguments},
        }
        try:
            response = self.client.post(QCC_MCP_ENDPOINT, json=body, headers=headers)
        except TransientError:
            calls.append(
                ProviderCallRecord(provider="qcc_mcp", operation=tool, outcome="error")
            )
            self._emit(calls[-1])
            raise
        except httpx.HTTPError as exc:
            calls.append(
                ProviderCallRecord(
                    provider="qcc_mcp", operation=tool, outcome="error", detail=str(exc)
                )
            )
            self._emit(calls[-1])
            raise TransientError(f"qcc_mcp {tool}: {type(exc).__name__}") from exc

        status = response.status_code
        if status in (401, 403):
            calls.append(
                ProviderCallRecord(
                    provider="qcc_mcp", operation=tool, outcome="error", status_code=status
                )
            )
            self._emit(calls[-1])
            raise _QccAuthError(f"qcc_mcp {tool}: HTTP {status} (invalid key)")
        if status == 429 or status >= 500:
            calls.append(
                ProviderCallRecord(
                    provider="qcc_mcp", operation=tool, outcome="error", status_code=status
                )
            )
            self._emit(calls[-1])
            raise TransientError(f"qcc_mcp {tool}: HTTP {status}")
        if status >= 400:
            calls.append(
                ProviderCallRecord(
                    provider="qcc_mcp", operation=tool, outcome="error", status_code=status
                )
            )
            self._emit(calls[-1])
            raise _QccResponseError(f"qcc_mcp {tool}: HTTP {status}")

        try:
            payload = response.json()
        except ValueError as exc:
            calls.append(
                ProviderCallRecord(
                    provider="qcc_mcp", operation=tool, outcome="error", status_code=status
                )
            )
            self._emit(calls[-1])
            raise _QccResponseError(f"qcc_mcp {tool}: invalid JSON") from exc

        calls.append(
            ProviderCallRecord(
                provider="qcc_mcp", operation=tool, outcome="ok", status_code=status
            )
        )
        self._emit(calls[-1])
        if not isinstance(payload, dict):
            raise _QccResponseError(f"qcc_mcp {tool}: unexpected response body")
        if "error" in payload and payload.get("error"):
            raise _QccResponseError(f"qcc_mcp {tool}: {payload.get('error')}")
        return _unwrap_result(payload)

    def _emit(self, record: ProviderCallRecord) -> None:
        if self._call_sink is not None:
            self._call_sink(record)
            return
        record_provider_call(record)


# --------------------------------------------------------------------------------------
# Response parsing
# --------------------------------------------------------------------------------------


def _unwrap_result(payload: dict[str, Any]) -> Any:
    """Accept MCP ``result.content[].text`` envelopes and plain JSON payloads."""
    result = payload.get("result", payload)
    if isinstance(result, dict) and isinstance(result.get("content"), list):
        texts = [
            item.get("text")
            for item in result["content"]
            if isinstance(item, dict) and item.get("type") == "text"
        ]
        joined = "".join(text for text in texts if isinstance(text, str))
        if joined:
            try:
                return json.loads(joined)
            except ValueError:
                return {"text": joined}
        return result
    return result


def _normalise(kind: str, data: Any) -> dict[str, Any] | None:
    if kind == "basic":
        return _basic_payload(data)
    if kind == "shareholder":
        holders = [_holder(item) for item in _as_list(_unwrap(data), ("holders", "shareholders"))]
        holders = [holder for holder in holders if holder is not None]
        return {"holders": holders} if holders else None
    if kind == "officer":
        officers = [_officer(item) for item in _as_list(_unwrap(data), ("officers",))]
        officers = [officer for officer in officers if officer is not None]
        return {"officers": officers} if officers else None
    if kind == "investment":
        investees = [_investee(item) for item in _as_list(_unwrap(data), ("investees",))]
        investees = [investee for investee in investees if investee is not None]
        return {"investees": investees} if investees else None
    if kind == "change_record":
        records = [_change_record(item) for item in _as_list(_unwrap(data), ("records",))]
        records = [record for record in records if record is not None]
        return {"records": records} if records else None
    return None


def _basic_payload(data: Any) -> dict[str, Any] | None:
    source = _unwrap(data)
    if not isinstance(source, dict):
        return None
    # Some tools nest the company under `company`/`profile`/`basic`.
    for key in ("basic", "company", "profile", "data"):
        nested = source.get(key)
        if isinstance(nested, dict):
            source = nested
            break
    payload: dict[str, Any] = {}
    for key, value in source.items():
        target = key if key in _BASIC_FIELDS else _BASIC_ALIASES.get(key)
        if target is None or target in payload:
            continue
        if isinstance(value, (str, int, float)):
            payload[target] = str(value) if not isinstance(value, str) else value
    if "status" not in payload and isinstance(payload.get("status_text"), str):
        mapped = _STATUS_MAP.get(payload["status_text"])
        if mapped:
            payload["status"] = mapped
    # Only the schema fields survive; a bare name is still a valid basic fact.
    payload = {key: value for key, value in payload.items() if key in _BASIC_FIELDS}
    return payload if payload.get("name") else None


def _holder(item: Any) -> dict[str, Any] | None:
    if not isinstance(item, dict):
        return None
    name = _text(_pick(item, "holder_name", "shareholderName", "name", "HOLDER_NAME"))
    if not name:
        return None
    holder: dict[str, Any] = {
        "holder_name": name,
        "holder_type": _holder_type(item),
    }
    ratio = _ratio(_pick(item, "ratio", "holdRatio", "HOLD_RATIO", "FREE_HOLDNUM_RATIO"))
    if ratio is not None:
        holder["ratio"] = ratio
    uscc = _text(_pick(item, "holder_uscc", "uscc", "creditCode"))
    if uscc:
        holder["holder_uscc"] = uscc
    capital = _pick(item, "subscribed_capital", "subscribedCapital")
    if isinstance(capital, dict) and "value" in capital:
        holder["subscribed_capital"] = capital
    return holder


def _officer(item: Any) -> dict[str, Any] | None:
    if not isinstance(item, dict):
        return None
    name = _text(_pick(item, "person_name", "name", "personName"))
    position = _text(_pick(item, "position_text", "position", "positionName"))
    if not name or not position:
        return None
    return {"person_name": name, "position_text": position}


def _investee(item: Any) -> dict[str, Any] | None:
    if not isinstance(item, dict):
        return None
    name = _text(_pick(item, "investee_name", "name", "investeeName"))
    if not name:
        return None
    investee: dict[str, Any] = {"investee_name": name}
    ratio = _ratio(_pick(item, "ratio", "percent", "fundedRatio"))
    if ratio is not None:
        investee["ratio"] = ratio
    uscc = _text(_pick(item, "investee_uscc", "uscc", "creditCode"))
    if uscc:
        investee["investee_uscc"] = uscc
    return investee


def _change_record(item: Any) -> dict[str, Any] | None:
    if not isinstance(item, dict):
        return None
    changed_on = _text(_pick(item, "changed_on", "changeTime", "date"))
    change_item = _text(_pick(item, "item", "changeItem", "projectName"))
    if not changed_on or not change_item:
        return None
    record: dict[str, Any] = {"changed_on": changed_on[:10], "item": change_item}
    before = _text(_pick(item, "before", "changeBefore"))
    after = _text(_pick(item, "after", "changeAfter"))
    if before:
        record["before"] = before
    if after:
        record["after"] = after
    return record


def _holder_type(item: dict[str, Any]) -> str:
    raw = _pick(item, "holder_type", "holderType", "type", "IS_HOLDORG", "HOLDER_TYPE")
    text = str(raw).strip().lower() if raw is not None else ""
    if text in {"natural_person", "person", "自然人", "0"}:
        return "natural_person"
    if text in {"company", "corporation", "机构", "公司", "1"}:
        return "company"
    if text == "partnership":
        return "partnership"
    return "other"


def _ratio(raw: Any) -> dict[str, str] | None:
    if raw is None:
        return None
    if isinstance(raw, dict):
        value = raw.get("value")
        if value is None:
            return None
        return {"value": str(value)} | ({"raw_text": raw["raw_text"]} if "raw_text" in raw else {})
    text = str(raw).strip()
    if not text:
        return None
    percent = text.endswith("%")
    if percent:
        text = text[:-1].strip()
    try:
        value = Decimal(text)
    except InvalidOperation:
        return None
    if percent:
        value = value / Decimal(100)
    return {"value": _decimal(value), "raw_text": str(raw)}


def _decimal(value: Decimal) -> str:
    text = format(value, "f")
    if "." in text:
        text = text.rstrip("0").rstrip(".")
    return text or "0"


def _as_list(data: Any, keys: tuple[str, ...]) -> list[Any]:
    value = _unwrap(data)
    if isinstance(value, list):
        return value
    if isinstance(value, dict):
        for key in keys:
            item = value.get(key)
            if isinstance(item, list):
                return item
        for key in ("data", "list", "items", "results"):
            item = value.get(key)
            if isinstance(item, list):
                return item
    return []


def _unwrap(data: Any) -> Any:
    if isinstance(data, dict):
        for key in ("data", "result"):
            value = data.get(key)
            if isinstance(value, (dict, list)):
                return value
    return data


def _pick(item: dict[str, Any], *keys: str) -> Any:
    for key in keys:
        if key in item and item[key] is not None:
            return item[key]
    return None


def _confidence(item: dict[str, Any]) -> str:
    raw = _pick(item, "confidence", "score", "matchScore")
    if raw is None:
        return "1"
    try:
        value = Decimal(str(raw))
    except InvalidOperation:
        return "0"
    if value > 1:
        value = value / Decimal(100)
    return _decimal(min(value, Decimal(1)))


def _text(value: Any) -> str | None:
    if isinstance(value, str):
        stripped = value.strip()
        return stripped or None
    if isinstance(value, (int, float)):
        return str(value)
    return None


__all__ = [
    "QCC_MCP_BASE",
    "QCC_MCP_ENDPOINT",
    "QCC_TOOL_BY_FACT_KIND",
    "QccProvider",
    "SearchCandidate",
    "SearchResult",
]
