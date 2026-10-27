"""Tianyancha MCP provider (T100): free registration data, VIP tools degrade gracefully.

The official endpoint (``https://mcp.tianyancha.com/mcp``) authenticates with an
``Authorization`` header, while hosted endpoints (ModelScope and friends) carry the
credential in the URL itself, so an empty key means "send no Authorization header".

Tools return Markdown tables, not JSON; :func:`_markdown_tables` parses them. The free
plan exposes ``search_companies`` and ``get_company_registration_info`` (called through
the ``call_tool`` proxy). VIP/SVIP tools are still called, but HTTP 403 with
``error=insufficient_entitlement`` is not an upstream failure: it becomes
``skip_reason=plan_required`` (with the required plan), never trips the circuit breaker,
and the tool is skipped without a request for the next hour in this process.

Quota accounting reuses :class:`QuotaLedger` with an explicit quota entry, because the
shared ledger's provider tuple is planner-owned; the Redis key and the
``provider_quota_days`` row both use the contract name ``tianyancha_mcp``. Every HTTP
call runs through the ``tianyancha_mcp`` circuit breaker.
"""

from __future__ import annotations

import json
import re
import time
import uuid
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal, InvalidOperation
from typing import Any, cast

import httpx
import redis
from loguru import logger
from sqlalchemy.orm import Session

from nexus_common import degrade
from nexus_common.config import get_settings
from nexus_common.errors import NexusError, TransientError
from nexus_common.http import client as make_client
from nexus_common.resilience import call_with_breaker, rate_limit
from nexus_registry.providers.gleif import (
    ProviderResult,
    RegistryFactDraft,
    normalize_name_key,
)
from nexus_registry.providers.quota import (
    ProviderCallRecord,
    QuotaLedger,
    record_provider_call,
)
from nexus_registry.service.kyb_budget import reserve_kyb_tool_call
from nexus_registry.service.store import validate_payload
from nexus_registry.service.types import (
    EntityView,
    FactKind,
    ProviderName,
    Skipped,
    SkipReason,
)

TIANYANCHA_DEFAULT_URL = "https://mcp.tianyancha.com/mcp"
TIANYANCHA_PROVIDER = cast(ProviderName, "tianyancha_mcp")
#: Not part of the public ``SkippedProvider`` enum (contracts/internal.yaml): the entitlement skip is
#: reported by the provider/chain itself and never serialised into the contract response.
PLAN_REQUIRED = cast(SkipReason, "plan_required")
TIANYANCHA_CACHE_TTL_DAYS = 30
ENTITLEMENT_CACHE_S = 3600

#: fact_kind -> VIP/SVIP tool behind the ``call_tool`` proxy. ``basic`` uses the free
#: registration tool and does not appear here.
TIANYANCHA_TOOL_BY_FACT_KIND: dict[str, str] = {
    "shareholder": "get_shareholder_info",
    "officer": "get_company_people",
    "ubo": "get_actual_controller",
}
#: Tools known to require a paid plan; kept explicit for documentation and entitlement handling.
TIANYANCHA_VIP_TOOLS: frozenset[str] = frozenset(
    {
        "get_shareholder_info",
        "get_beneficial_owners",
        "get_actual_controller",
        "get_company_people",
    }
)

_STATUS_MAP: dict[str, str] = {
    "存续": "active",
    "在业": "active",
    "正常": "active",
    "注销": "deregistered",
    "吊销": "revoked",
    "迁出": "moved_out",
}

_CAPITAL_RE = re.compile(
    r"^\s*(?P<number>\d+(?:\.\d+)?)\s*(?P<unit>万|亿)?\s*(?P<currency>人民币|港元|港币|美元)?\s*$"
)
_SEPARATOR_RE = re.compile(r"^:?-{3,}:?$")

#: (endpoint URL, tool name) -> (monotonic expiry, required plan). Process-wide by design.
_ENTITLEMENT_CACHE: dict[tuple[str, str], tuple[float, str]] = {}

BreakerCall = Callable[[str, Callable[[], httpx.Response]], httpx.Response]


def clear_entitlement_cache() -> None:
    """Forget plan blocks (tests and long-lived processes that changed credentials)."""
    _ENTITLEMENT_CACHE.clear()


class _TianyanchaResponseError(Exception):
    """A non-retryable MCP response (the caller records ``skipped(error)``)."""


class _TianyanchaEntitlementError(_TianyanchaResponseError):
    """HTTP 403 ``error=insufficient_entitlement``: the tool needs a paid plan."""

    def __init__(self, required_plan: str) -> None:
        super().__init__(f"plan required: {required_plan}")
        self.required_plan = required_plan


class _TianyanchaNotApplicable(Exception):
    """The entity has no matching company / the tool returned no rows for this fact kind."""


@dataclass(frozen=True, slots=True)
class TianyanchaCandidate:
    """One company from the ``search_companies`` candidate table."""

    company_id: str
    name: str
    uscc: str | None = None
    status_text: str | None = None
    legal_rep: str | None = None
    registered_capital: str | None = None
    established_on: str | None = None
    confidence: str = "0.5"


class SearchResult(list[TianyanchaCandidate]):
    """Candidates plus the skip reasons / provider calls of one search."""

    skipped: list[Skipped]
    calls: list[ProviderCallRecord]

    def __init__(
        self,
        candidates: Iterable[TianyanchaCandidate] = (),
        *,
        skipped: Iterable[Skipped] = (),
        calls: Iterable[ProviderCallRecord] = (),
    ) -> None:
        super().__init__(candidates)
        self.skipped = list(skipped)
        self.calls = list(calls)


class TianyanchaProvider:
    """Free registration data from Tianyancha MCP, with paid tools degrading to skips."""

    name: ProviderName = TIANYANCHA_PROVIDER

    def __init__(
        self,
        *,
        client: httpx.Client | None = None,
        api_key: str | None = None,
        url: str | None = None,
        ledger: QuotaLedger | None = None,
        daily_quota: int | None = None,
        call_sink: Callable[[ProviderCallRecord], None] | None = None,
        rate_limiter: Callable[[str, float, int], bool] | None = None,
        rate_per_min: int | None = None,
        breaker: BreakerCall | None = None,
        org_id: uuid.UUID | None = None,
    ) -> None:
        self._client = client
        self._api_key = api_key
        self._url = url
        self._ledger = ledger
        self._daily_quota = daily_quota
        self._call_sink = call_sink
        self._rate_limiter = rate_limiter
        self._rate_per_min = rate_per_min
        self._breaker = breaker
        self._org_id = org_id
        self._session_id: str | None = None
        self._initialized = False
        self._pending: list[Skipped] = []
        self._quota_exhausted = False

    # -- Configuration -------------------------------------------------------------------

    @property
    def api_key(self) -> str:
        if self._api_key is not None:
            return self._api_key.strip()
        return get_settings().tianyancha_api_key.get_secret_value().strip()

    @property
    def url(self) -> str:
        if self._url is not None:
            return self._url.strip()
        return get_settings().tianyancha_mcp_url.strip()

    def available(self) -> bool:
        """A hosted endpoint URL is itself the credential; the official one needs a key."""
        if not self.url:
            return False
        if self.api_key:
            return True
        return not _is_official_url(self.url)

    @property
    def client(self) -> httpx.Client:
        if self._client is None:
            self._client = make_client("tianyancha_mcp")
        return self._client

    @property
    def ledger(self) -> QuotaLedger:
        if self._ledger is None:
            self._ledger = QuotaLedger(quotas={"tianyancha_mcp": self.daily_quota})
        return self._ledger

    @property
    def daily_quota(self) -> int:
        if self._daily_quota is not None:
            return max(0, int(self._daily_quota))
        return max(0, int(get_settings().tianyancha_daily_quota))

    @property
    def rate_per_min(self) -> int:
        if self._rate_per_min is not None:
            return max(1, int(self._rate_per_min))
        return max(1, int(get_settings().tianyancha_rate_per_min))

    @property
    def breaker(self) -> BreakerCall:
        return self._breaker or _call_with_breaker

    def skip_reason(self, *, private_entity: bool, env: str) -> SkipReason | None:
        if private_entity:
            return "private_entity"
        if not self.available():
            return "disabled"
        return None

    # -- Provider protocol ---------------------------------------------------------------

    def fetch(self, *, entity: EntityView, fact_kind: FactKind, session: Session) -> dict[str, Any] | None:
        """Single-kind adapter for the lookup chain; ``lookup`` is the richer entry point."""
        self._pending = []
        result = self.lookup(entity, {fact_kind})
        self._pending = result.skipped
        for draft in result:
            if draft.fact_kind == fact_kind:
                return draft.payload
        return None

    def drain_skipped(self) -> list[Skipped]:
        """Skips produced by the most recent ``fetch`` (consumed by the lookup chain)."""
        pending, self._pending = self._pending, []
        return pending

    # -- Public API ----------------------------------------------------------------------

    def lookup(self, entity: EntityView, fact_kinds: Iterable[str]) -> ProviderResult:
        """Return one draft per fact kind; unavailable/paid/no-match become skip reasons."""
        kinds = [str(kind) for kind in fact_kinds]
        result = ProviderResult()

        if entity.is_private:
            result.skipped.append(Skipped(provider=TIANYANCHA_PROVIDER, reason="private_entity"))
            return result
        if not self.available():
            result.skipped.append(Skipped(provider=TIANYANCHA_PROVIDER, reason="disabled"))
            return result

        supported = [kind for kind in kinds if kind == "basic" or kind in TIANYANCHA_TOOL_BY_FACT_KIND]
        unsupported = [kind for kind in kinds if kind not in supported]
        if unsupported:
            result.skipped.append(
                Skipped(
                    provider=TIANYANCHA_PROVIDER,
                    reason="not_applicable",
                    detail=f"unsupported fact kinds: {', '.join(sorted(set(unsupported)))}",
                )
            )
        pending: list[str] = []
        for kind in supported:
            tool = TIANYANCHA_TOOL_BY_FACT_KIND.get(kind)
            plan = self._blocked_plan(tool) if tool else None
            if plan is not None:
                result.skipped.append(
                    Skipped(
                        provider=TIANYANCHA_PROVIDER,
                        reason=PLAN_REQUIRED,
                        detail=f"requiredPlan={plan} (entitlement cached)",
                    )
                )
                continue
            pending.append(kind)
        if not pending:
            return result

        if not self._reserve(result, entity.org_id):
            return result
        if not self._allow_rate(result):
            return result

        for kind in pending:
            try:
                payload = self._lookup_kind(entity, kind, result)
            except _TianyanchaEntitlementError as exc:
                result.skipped.append(
                    Skipped(
                        provider=TIANYANCHA_PROVIDER,
                        reason=PLAN_REQUIRED,
                        detail=f"requiredPlan={exc.required_plan}",
                    )
                )
                continue
            except _TianyanchaNotApplicable as exc:
                result.skipped.append(
                    Skipped(provider=TIANYANCHA_PROVIDER, reason="not_applicable", detail=str(exc))
                )
                continue
            except _TianyanchaResponseError as exc:
                result.skipped.append(Skipped(provider=TIANYANCHA_PROVIDER, reason="error", detail=str(exc)))
                continue
            except NexusError as exc:
                if exc.code != "UPSTREAM_UNAVAILABLE":
                    raise
                result.skipped.append(
                    Skipped(provider=TIANYANCHA_PROVIDER, reason="circuit_open", detail=exc.detail)
                )
                break
            if payload is None:
                result.skipped.append(
                    Skipped(
                        provider=TIANYANCHA_PROVIDER,
                        reason="not_applicable",
                        detail=f"no {kind} data",
                    )
                )
                continue
            try:
                validate_payload(kind, payload)  # type: ignore[arg-type]
            except Exception as exc:
                result.skipped.append(
                    Skipped(
                        provider=TIANYANCHA_PROVIDER,
                        reason="error",
                        detail=f"invalid {kind} payload: {type(exc).__name__}",
                    )
                )
                continue
            queried_at = datetime.now(UTC)
            result.append(
                RegistryFactDraft(
                    fact_kind=cast(FactKind, kind),
                    payload=payload,
                    queried_at=queried_at,
                    valid_until=queried_at + timedelta(days=TIANYANCHA_CACHE_TTL_DAYS),
                    provider=TIANYANCHA_PROVIDER,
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
        """Locate candidate companies by name or unified social credit code."""
        result = SearchResult()
        if not self.available():
            result.skipped.append(Skipped(provider=TIANYANCHA_PROVIDER, reason="disabled"))
            return result
        if not self._reserve(result, org_id):
            return result
        if not self._allow_rate(result):
            return result
        try:
            self._search_raw(query, limit, result, query_type=query_type)
        except _TianyanchaEntitlementError as exc:
            result.skipped.append(
                Skipped(
                    provider=TIANYANCHA_PROVIDER,
                    reason=PLAN_REQUIRED,
                    detail=f"requiredPlan={exc.required_plan}",
                )
            )
        except _TianyanchaResponseError as exc:
            result.skipped.append(Skipped(provider=TIANYANCHA_PROVIDER, reason="error", detail=str(exc)))
        except NexusError as exc:
            if exc.code != "UPSTREAM_UNAVAILABLE":
                raise
            result.skipped.append(
                Skipped(provider=TIANYANCHA_PROVIDER, reason="circuit_open", detail=exc.detail)
            )
        return result

    # -- Lookup steps --------------------------------------------------------------------

    def _lookup_kind(self, entity: EntityView, kind: str, result: ProviderResult) -> dict[str, Any] | None:
        candidate = self._resolve_company(entity, result)
        if kind == "basic":
            return self._registration(candidate, result)
        tool = TIANYANCHA_TOOL_BY_FACT_KIND[kind]
        text = self._call_tool(
            "call_tool",
            {
                "company_id": candidate.company_id,
                "company_name": candidate.name,
                "tool_name": tool,
                "arguments": {},
            },
            result.calls,
            operation=tool,
        )
        if kind == "shareholder":
            return _shareholder_payload(text)
        if kind == "officer":
            return _officer_payload(text)
        if kind == "ubo":
            return _owner_payload(text)
        return None

    def _resolve_company(self, entity: EntityView, result: ProviderResult) -> TianyanchaCandidate:
        candidates = SearchResult(calls=result.calls)
        try:
            self._search_raw(entity.name, 10, candidates)
        finally:
            # Search calls belong to the same upstream result so they are recorded once.
            result.calls[:] = candidates.calls
        if not candidates:
            raise _TianyanchaNotApplicable("search_companies returned no candidates")
        if entity.uscc:
            for candidate in candidates:
                if candidate.uscc and candidate.uscc == entity.uscc:
                    return candidate
        key = normalize_name_key(entity.name)
        for candidate in candidates:
            if key and normalize_name_key(candidate.name) == key:
                return candidate
        raise _TianyanchaNotApplicable(f"no exact name/USCC match among {len(candidates)} candidates")

    def _registration(self, candidate: TianyanchaCandidate, result: ProviderResult) -> dict[str, Any]:
        text = self._call_tool(
            "call_tool",
            {
                "company_id": candidate.company_id,
                "company_name": candidate.name,
                "tool_name": "get_company_registration_info",
                "arguments": {},
            },
            result.calls,
            operation="get_company_registration_info",
        )
        payload = _registration_payload(text)
        if payload is None:
            raise _TianyanchaNotApplicable("registration info has no company name")
        return payload

    def _search_raw(
        self,
        query: str,
        limit: int,
        result: SearchResult,
        *,
        query_type: str = "name",
    ) -> None:
        arguments: dict[str, Any] = {"query": query}
        if query_type == "uscc":
            arguments["uscc"] = query
        text = self._call_tool("search_companies", arguments, result.calls, operation="search_companies")
        for candidate in _search_candidates(text)[: max(0, int(limit))]:
            result.append(candidate)

    # -- Quota / rate / entitlement ------------------------------------------------------

    def _reserve(self, result: ProviderResult | SearchResult, org_id: uuid.UUID | None) -> bool:
        if self._quota_exhausted:
            result.skipped.append(Skipped(provider=TIANYANCHA_PROVIDER, reason="quota_exhausted"))
            return False
        reserved = self.ledger.reserve("tianyancha_mcp", org_id or self._org_id)
        if reserved.ok:
            return True
        self._quota_exhausted = True
        self._emit(
            ProviderCallRecord(
                provider="tianyancha_mcp", operation="quota_reserve", outcome="quota_exhausted"
            )
        )
        degrade.note(2, "tianyancha_mcp")
        result.skipped.append(
            Skipped(
                provider=TIANYANCHA_PROVIDER,
                reason="quota_exhausted",
                detail=f"daily quota exhausted; resets at {reserved.reset_at.isoformat()}",
            )
        )
        return False

    def _allow_rate(self, result: ProviderResult | SearchResult) -> bool:
        limiter = self._rate_limiter or rate_limit
        per_minute = self.rate_per_min
        try:
            allowed = bool(limiter("tianyancha_mcp", per_minute / 60.0, per_minute))
        except redis.RedisError as exc:
            logger.warning(
                "tianyancha: rate limiter unavailable ({error}); allowing the call",
                error=type(exc).__name__,
            )
            degrade.note(2, "tianyancha_mcp")
            return True
        if allowed:
            return True
        self._emit(
            ProviderCallRecord(provider="tianyancha_mcp", operation="rate_limit", outcome="rate_limited")
        )
        result.skipped.append(Skipped(provider=TIANYANCHA_PROVIDER, reason="rate_limited"))
        return False

    def _blocked_plan(self, tool: str | None) -> str | None:
        if tool is None:
            return None
        entry = _ENTITLEMENT_CACHE.get((self.url, tool))
        if entry is None:
            return None
        expires_at, plan = entry
        if time.monotonic() >= expires_at:
            _ENTITLEMENT_CACHE.pop((self.url, tool), None)
            return None
        return plan

    def _remember_entitlement(self, tool: str, plan: str) -> None:
        _ENTITLEMENT_CACHE[(self.url, tool)] = (time.monotonic() + ENTITLEMENT_CACHE_S, plan)

    # -- HTTP / MCP ----------------------------------------------------------------------

    def _headers(self, session_id: str | None = None) -> dict[str, str]:
        headers = {
            "Accept": "application/json, text/event-stream",
            "Content-Type": "application/json",
        }
        key = self.api_key
        if key:
            headers["Authorization"] = f"Bearer {key}"
        if session_id:
            headers["Mcp-Session-Id"] = session_id
        return headers

    def _send(self, body: dict[str, Any], *, session_id: str | None = None) -> httpx.Response:
        headers = self._headers(session_id)

        def send() -> httpx.Response:
            try:
                response = self.client.post(self.url, json=body, headers=headers)
            except TransientError:
                raise
            except httpx.HTTPError as exc:
                raise TransientError(f"tianyancha_mcp: {type(exc).__name__}: {exc}") from exc
            if response.status_code == 429 or response.status_code >= 500:
                # Raised inside the breaker so it counts as an upstream failure.
                raise TransientError(f"tianyancha_mcp: HTTP {response.status_code}")
            return response

        return self.breaker("tianyancha_mcp", send)

    def _ensure_session(self) -> str | None:
        if self._initialized:
            return self._session_id
        body = {
            "jsonrpc": "2.0",
            "id": f"registry-{uuid.uuid4().hex[:12]}",
            "method": "initialize",
            "params": {
                "protocolVersion": "2025-03-26",
                "capabilities": {},
                "clientInfo": {"name": "nexus-registry", "version": "0.1.0"},
            },
        }
        response = self._send(body)
        if response.status_code in (401, 403):
            raise _TianyanchaResponseError(f"tianyancha_mcp initialize: HTTP {response.status_code}")
        if response.status_code >= 400:
            raise _TianyanchaResponseError(f"tianyancha_mcp initialize: HTTP {response.status_code}")
        self._session_id = response.headers.get("Mcp-Session-Id")
        self._initialized = True

        notification = {"jsonrpc": "2.0", "method": "notifications/initialized"}
        acknowledged = self._send(notification, session_id=self._session_id)
        if acknowledged.status_code in (401, 403):
            self._initialized = False
            raise _TianyanchaResponseError(
                f"tianyancha_mcp notifications/initialized: HTTP {acknowledged.status_code}"
            )
        if acknowledged.status_code >= 400:
            self._initialized = False
            raise _TianyanchaResponseError(
                f"tianyancha_mcp notifications/initialized: HTTP {acknowledged.status_code}"
            )
        return self._session_id

    def _call_tool(
        self,
        tool: str,
        arguments: dict[str, Any],
        calls: list[ProviderCallRecord],
        *,
        operation: str | None = None,
    ) -> str:
        reserve_kyb_tool_call()
        session_id = self._ensure_session()
        body = {
            "jsonrpc": "2.0",
            "id": f"registry-{uuid.uuid4().hex[:12]}",
            "method": "tools/call",
            "params": {"name": tool, "arguments": arguments},
        }
        response = self._send(body, session_id=session_id)
        status = response.status_code
        label = operation or tool

        if status in (401, 403):
            required_plan = _required_plan(response)
            if required_plan is not None:
                # A plan gate is an answer, not an upstream failure: no retry, no breaker failure.
                self._remember_entitlement(label, required_plan)
                self._record(
                    calls,
                    ProviderCallRecord(
                        provider="tianyancha_mcp",
                        operation=label,
                        outcome="ok",
                        status_code=status,
                        detail=f"plan_required requiredPlan={required_plan}",
                    ),
                )
                raise _TianyanchaEntitlementError(required_plan)
            self._record(
                calls,
                ProviderCallRecord(
                    provider="tianyancha_mcp",
                    operation=label,
                    outcome="error",
                    status_code=status,
                ),
            )
            raise _TianyanchaResponseError(f"tianyancha_mcp {label}: HTTP {status}")
        if status >= 400:
            self._record(
                calls,
                ProviderCallRecord(
                    provider="tianyancha_mcp",
                    operation=label,
                    outcome="error",
                    status_code=status,
                ),
            )
            raise _TianyanchaResponseError(f"tianyancha_mcp {label}: HTTP {status}")

        try:
            payload = _decode(response)
        except ValueError as exc:
            self._record(
                calls,
                ProviderCallRecord(
                    provider="tianyancha_mcp",
                    operation=label,
                    outcome="error",
                    status_code=status,
                ),
            )
            raise _TianyanchaResponseError(f"tianyancha_mcp {label}: invalid response") from exc

        error = payload.get("error")
        if error:
            self._record(
                calls,
                ProviderCallRecord(
                    provider="tianyancha_mcp",
                    operation=label,
                    outcome="error",
                    status_code=status,
                    detail=str(error)[:200],
                ),
            )
            raise _TianyanchaResponseError(f"tianyancha_mcp {label}: {error}")

        self._record(
            calls,
            ProviderCallRecord(
                provider="tianyancha_mcp",
                operation=label,
                outcome="ok",
                status_code=status,
            ),
        )
        return _result_text(payload)

    def _record(self, calls: list[ProviderCallRecord], record: ProviderCallRecord) -> None:
        calls.append(record)
        self._emit(record)

    def _emit(self, record: ProviderCallRecord) -> None:
        if self._call_sink is not None:
            self._call_sink(record)
            return
        record_provider_call(record)


def _call_with_breaker(name: str, fn: Callable[[], httpx.Response]) -> httpx.Response:
    return call_with_breaker(name, fn)


def _is_official_url(url: str) -> bool:
    return url.split("?", 1)[0].rstrip("/") == TIANYANCHA_DEFAULT_URL.rstrip("/")


# --------------------------------------------------------------------------------------
# Markdown parsing
# --------------------------------------------------------------------------------------


def _markdown_tables(text: str) -> list[tuple[list[str], list[dict[str, str]]]]:
    """Parse every GitHub-flavoured Markdown table in ``text``."""
    lines = text.splitlines()
    tables: list[tuple[list[str], list[dict[str, str]]]] = []
    index = 0
    while index < len(lines):
        header_line = lines[index].strip()
        if not header_line.startswith("|") or index + 1 >= len(lines):
            index += 1
            continue
        separator = _cells(lines[index + 1])
        if not separator or not all(_SEPARATOR_RE.match(cell) for cell in separator):
            index += 1
            continue
        headers = _cells(header_line)
        rows: list[dict[str, str]] = []
        index += 2
        while index < len(lines) and lines[index].strip().startswith("|"):
            cells = _cells(lines[index])
            if len(cells) == len(headers):
                rows.append(dict(zip(headers, cells, strict=False)))
            index += 1
        tables.append((headers, rows))
    return tables


def _cells(line: str) -> list[str]:
    value = line.strip()
    if value.startswith("|"):
        value = value[1:]
    if value.endswith("|"):
        value = value[:-1]
    return [cell.strip() for cell in value.split("|")]


def _search_candidates(text: str) -> list[TianyanchaCandidate]:
    candidates: list[TianyanchaCandidate] = []
    for headers, rows in _markdown_tables(text):
        name_key = _header(headers, ("企业名称", "公司名称"))
        id_key = _header(headers, ("企业ID", "企业 ID", "公司ID"))
        if name_key is None or id_key is None:
            continue
        uscc_key = _header(headers, ("统一社会信用代码", "信用代码"))
        status_key = _header(headers, ("登记状态", "状态"))
        legal_key = _header(headers, ("法定代表人", "法人"))
        capital_key = _header(headers, ("注册资本",))
        date_key = _header(headers, ("成立日期",))
        for row in rows:
            name = row.get(name_key) or ""
            company_id = row.get(id_key) or ""
            if not name or not company_id:
                continue
            candidates.append(
                TianyanchaCandidate(
                    company_id=company_id,
                    name=name,
                    uscc=row.get(uscc_key) if uscc_key else None,
                    status_text=row.get(status_key) if status_key else None,
                    legal_rep=row.get(legal_key) if legal_key else None,
                    registered_capital=row.get(capital_key) if capital_key else None,
                    established_on=_iso_date(row.get(date_key)) if date_key else None,
                )
            )
        if candidates:
            break
    return candidates


def _registration_payload(text: str) -> dict[str, Any] | None:
    fields = _field_values(text)
    name = fields.get("企业名称")
    if not name:
        return None
    payload: dict[str, Any] = {"name": name}

    uscc = fields.get("统一社会信用代码")
    if uscc and re.fullmatch(r"[0-9A-HJ-NPQRTUWXY]{2}[0-9]{6}[0-9A-HJ-NPQRTUWXY]{10}", uscc):
        payload["uscc"] = uscc

    status_text = fields.get("登记状态")
    if status_text:
        payload["status_text"] = status_text
        mapped = _STATUS_MAP.get(status_text)
        if mapped:
            payload["status"] = mapped

    legal_rep = fields.get("法定代表人")
    if legal_rep:
        payload["legal_rep"] = legal_rep

    established_on = _iso_date(fields.get("成立日期"))
    if established_on:
        payload["established_on"] = established_on

    capital = _money(fields.get("注册资本"))
    if capital is not None:
        payload["registered_capital"] = capital

    address = fields.get("注册地址")
    if address:
        payload["registered_address"] = address

    business_scope = fields.get("经营范围")
    if business_scope:
        payload["business_scope"] = business_scope

    return payload


def _field_values(text: str) -> dict[str, str]:
    """Two-column ``| 字段 | 值 |`` tables; the first occurrence of a field wins."""
    values: dict[str, str] = {}
    for headers, rows in _markdown_tables(text):
        if len(headers) < 2:
            continue
        key_header, value_header = headers[0], headers[1]
        for row in rows:
            key = (row.get(key_header) or "").strip()
            value = (row.get(value_header) or "").strip()
            if key and value and value != "-" and key not in values:
                values[key] = value
    return values


def _shareholder_payload(text: str) -> dict[str, Any] | None:
    holders: list[dict[str, Any]] = []
    for headers, rows in _markdown_tables(text):
        name_key = _header(headers, ("股东名称", "股东", "名称"))
        if name_key is None:
            continue
        ratio_key = _header(headers, ("持股比例", "比例"))
        type_key = _header(headers, ("股东类型", "类型", "性质"))
        uscc_key = _header(headers, ("统一社会信用代码", "信用代码"))
        capital_key = _header(headers, ("认缴出资额", "认缴金额", "出资额"))
        for row in rows:
            name = (row.get(name_key) or "").strip()
            if not name:
                continue
            holder: dict[str, Any] = {
                "holder_name": name,
                "holder_type": _holder_type(row.get(type_key) if type_key else None),
            }
            ratio = _ratio(row.get(ratio_key) if ratio_key else None)
            if ratio is not None:
                holder["ratio"] = ratio
            uscc = (row.get(uscc_key) or "").strip() if uscc_key else ""
            if uscc:
                holder["holder_uscc"] = uscc
            capital = _money(row.get(capital_key) if capital_key else None)
            if capital is not None:
                holder["subscribed_capital"] = capital
            holders.append(holder)
    return {"holders": holders} if holders else None


def _officer_payload(text: str) -> dict[str, Any] | None:
    officers: list[dict[str, Any]] = []
    for headers, rows in _markdown_tables(text):
        name_key = _header(headers, ("姓名", "人员名称", "名称"))
        position_key = _header(headers, ("职务", "职位", "任职"))
        if name_key is None or position_key is None:
            continue
        for row in rows:
            name = (row.get(name_key) or "").strip()
            position = (row.get(position_key) or "").strip()
            if name and position:
                officers.append({"person_name": name, "position_text": position})
    return {"officers": officers} if officers else None


def _owner_payload(text: str) -> dict[str, Any] | None:
    owners: list[dict[str, Any]] = []
    for headers, rows in _markdown_tables(text):
        name_key = _header(headers, ("姓名", "股东名称", "实际控制人", "名称"))
        if name_key is None:
            continue
        ratio_key = _header(headers, ("持股比例", "比例", "表决权比例"))
        control_key = _header(headers, ("控制类型", "控制方式", "类型"))
        for row in rows:
            name = (row.get(name_key) or "").strip()
            if not name:
                continue
            owner: dict[str, Any] = {"person_name": name}
            ratio = _ratio(row.get(ratio_key) if ratio_key else None)
            if ratio is not None:
                owner["ratio"] = ratio
            control = (row.get(control_key) or "").strip() if control_key else ""
            if control:
                owner["control_type"] = control
            owners.append(owner)
    return {"owners": owners} if owners else None


def _header(headers: list[str], candidates: tuple[str, ...]) -> str | None:
    for candidate in candidates:
        for header in headers:
            if header == candidate:
                return header
    for candidate in candidates:
        for header in headers:
            if candidate in header:
                return header
    return None


def _holder_type(raw: str | None) -> str:
    text = (raw or "").strip().lower()
    if text in {"自然人", "person", "natural_person"}:
        return "natural_person"
    if text in {"公司", "企业", "机构", "company", "corporation"}:
        return "company"
    if text in {"合伙企业", "partnership"}:
        return "partnership"
    return "other"


def _ratio(raw: str | None) -> dict[str, str] | None:
    text = (raw or "").strip()
    if not text or text == "-":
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
    return {"value": _decimal(value), "raw_text": raw or ""}


def _money(raw: str | None) -> dict[str, str] | None:
    """``122580万人民币`` -> ``{"value": "1225800000", "currency": "CNY", "unit_text": "万元"}``."""
    text = (raw or "").strip()
    if not text or text == "-":
        return None
    match = _CAPITAL_RE.match(text)
    if match is None:
        return None
    multiplier = {"万": Decimal(10000), "亿": Decimal(100000000), None: Decimal(1)}[match.group("unit")]
    value = Decimal(match.group("number")) * multiplier
    unit = match.group("unit") or ""
    currency_text = match.group("currency")
    if currency_text in {"港元", "港币"}:
        currency = "HKD"
        unit_text = f"{unit}港元"
    elif currency_text == "美元":
        currency = "USD"
        unit_text = f"{unit}美元"
    else:
        currency = "CNY"
        unit_text = f"{unit}元"
    return {
        "value": _decimal(value),
        "currency": currency,
        "unit_text": unit_text,
        "raw_text": text,
    }


def _decimal(value: Decimal) -> str:
    text = format(value, "f")
    if "." in text:
        text = text.rstrip("0").rstrip(".")
    return text or "0"


def _iso_date(raw: str | None) -> str | None:
    text = (raw or "").strip()
    if not text:
        return None
    try:
        return date.fromisoformat(text[:10]).isoformat()
    except ValueError:
        return None


# --------------------------------------------------------------------------------------
# MCP envelope helpers
# --------------------------------------------------------------------------------------


def _decode(response: httpx.Response) -> dict[str, Any]:
    """Decode a JSON-RPC response, accepting both ``application/json`` and SSE bodies."""
    content_type = response.headers.get("content-type", "")
    if "text/event-stream" in content_type:
        messages: list[dict[str, Any]] = []
        for line in response.text.splitlines():
            if not line.startswith("data:"):
                continue
            try:
                message = json.loads(line[5:].strip())
            except ValueError:
                continue
            if isinstance(message, dict):
                messages.append(message)
        if not messages:
            raise ValueError("empty SSE response")
        for message in reversed(messages):
            if "result" in message or "error" in message:
                return message
        return messages[-1]
    payload = response.json()
    if not isinstance(payload, dict):
        raise ValueError("unexpected response body")
    return payload


def _result_text(payload: dict[str, Any]) -> str:
    result = payload.get("result")
    if not isinstance(result, dict):
        raise _TianyanchaResponseError("tianyancha_mcp: response has no result")
    content = result.get("content")
    if not isinstance(content, list):
        return ""
    texts = [item.get("text") for item in content if isinstance(item, dict) and item.get("type") == "text"]
    return "".join(text for text in texts if isinstance(text, str))


def _required_plan(response: httpx.Response) -> str | None:
    """The required plan when the body is a Tianyancha entitlement error, else None."""
    try:
        payload = response.json()
    except ValueError:
        return None
    if not isinstance(payload, dict) or payload.get("error") != "insufficient_entitlement":
        return None
    return str(payload.get("requiredPlan") or payload.get("currentPlan") or "vip")


__all__ = [
    "TIANYANCHA_CACHE_TTL_DAYS",
    "TIANYANCHA_DEFAULT_URL",
    "TIANYANCHA_PROVIDER",
    "TIANYANCHA_TOOL_BY_FACT_KIND",
    "SearchResult",
    "TianyanchaCandidate",
    "TianyanchaProvider",
    "clear_entitlement_cache",
]
