"""AKShare layer (spec 10.2 layer 3, US-05 AC1/AC3).

``akshare`` is not a dependency of this repo, so this module speaks directly to the
same public Eastmoney endpoint that AKShare's ``stock_gdfx_top_10_em`` uses. Only listed
A-share companies are eligible; every other entity is ``not_applicable``. Ratios arrive as
percent numbers and are divided by 100 before they enter a registry fact.
"""

from __future__ import annotations

import json
import re
import tempfile
import time
import unicodedata
import uuid
from collections.abc import Callable, Iterable
from datetime import UTC, datetime, timedelta
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any

import httpx
import redis
from loguru import logger
from sqlalchemy.orm import Session

from nexus_common import degrade
from nexus_common.config import get_settings
from nexus_common.errors import TransientError
from nexus_common.http import client as make_client
from nexus_common.resilience import rate_limit
from nexus_registry.providers.gleif import ProviderResult, RegistryFactDraft
from nexus_registry.providers.qcc import SearchCandidate, SearchResult
from nexus_registry.providers.quota import ProviderCallRecord, record_provider_call
from nexus_registry.service.store import validate_payload
from nexus_registry.service.types import (
    EntityView,
    FactKind,
    ProviderName,
    Skipped,
    SkipReason,
)

AKSHARE_BASE = "https://datacenter-web.eastmoney.com"
AKSHARE_PATH = "/api/data/v1/get"
AKSHARE_API = f"{AKSHARE_BASE}{AKSHARE_PATH}"
REPORT_NAME = "RPT_F10_EH_FREEHOLDERS"
PAGE_SIZE = 10
AKSHARE_CACHE_TTL_DAYS = 30
AKSHARE_HEADERS = {
    "Referer": "https://data.eastmoney.com/",
    "User-Agent": (
        "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
        "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0 Safari/537.36"
    ),
}

#: Full legal name -> A-share code (Eastmoney F10 basic info, ~25k rows, refreshed daily). Prospectus
#: counterparties carry only a name, so without this AKShare never saw a customer or supplier.
LISTED_INDEX_URL = "https://datacenter.eastmoney.com/securities/api/data/v1/get"
LISTED_INDEX_PATH = Path(tempfile.gettempdir()) / "nexus_listed_companies.json"
LISTED_INDEX_MAX_AGE_S = 24 * 3600
_LISTED_INDEX: dict[str, str] | None = None
_NAME_NOISE = re.compile(r"[\s()（）\[\]【】·.,，、]+")

_STOCK_CODE_RE = re.compile(r"^(?:(sh|sz|bj))?(\d{6})(?:\.(sh|sz|bj))?$", re.IGNORECASE)


class AkshareProvider:
    """Top-10 free-float holders for listed A shares (no key, no daily quota)."""

    name: ProviderName = "akshare"

    def __init__(
        self,
        *,
        client: httpx.Client | None = None,
        enabled: bool | None = None,
        rate_limiter: Callable[[str, float, int], bool] | None = None,
        call_sink: Callable[[ProviderCallRecord], None] | None = None,
        org_id: uuid.UUID | None = None,
    ) -> None:
        self._client = client
        self._enabled = enabled
        self._rate_limiter = rate_limiter
        self._call_sink = call_sink
        self._org_id = org_id
        self._pending: list[Skipped] = []

    # -- Availability ---------------------------------------------------------------------

    def available(self) -> bool:
        if self._enabled is not None:
            return self._enabled
        return bool(get_settings().akshare_enabled)

    def skip_reason(self, *, private_entity: bool, env: str) -> SkipReason | None:
        if private_entity:
            return "private_entity"
        if not self.available():
            return "disabled"
        return None

    @property
    def client(self) -> httpx.Client:
        if self._client is None:
            self._client = make_client("akshare", base_url=AKSHARE_BASE)
        return self._client

    # -- Provider protocol ---------------------------------------------------------------

    def fetch(self, *, entity: EntityView, fact_kind: FactKind, session: Session) -> dict[str, Any] | None:
        result = self.lookup(entity, {fact_kind})
        self._pending = result.skipped
        # AKShare returns one draft per holder, while the chain persists one fact per kind.
        holders = [
            holder for draft in result if draft.fact_kind == fact_kind for holder in draft.payload["holders"]
        ]
        return {"holders": holders} if holders else None

    def drain_skipped(self) -> list[Skipped]:
        pending, self._pending = self._pending, []
        return pending

    # -- Public API ----------------------------------------------------------------------

    def lookup(
        self,
        entity: EntityView,
        fact_kinds: Iterable[str],
        *,
        end_date: str | None = None,
    ) -> ProviderResult:
        """Return one shareholder draft per holder row (``ratio.value`` is 0--1)."""
        result = ProviderResult()
        kinds = {str(kind) for kind in fact_kinds}
        if entity.is_private:
            result.skipped.append(Skipped(provider="akshare", reason="private_entity"))
            return result
        if "shareholder" not in kinds:
            result.skipped.append(
                Skipped(provider="akshare", reason="not_applicable", detail="only shareholder data")
            )
            return result

        code = stock_code(entity)
        if code is None:
            result.skipped.append(
                Skipped(
                    provider="akshare",
                    reason="not_applicable",
                    detail="not a listed A-share company",
                )
            )
            return result

        if not self.available():
            result.skipped.append(Skipped(provider="akshare", reason="disabled"))
            return result

        if not self._allow_rate(entity):
            result.skipped.append(Skipped(provider="akshare", reason="rate_limited"))
            return result

        rows = self._fetch_rows(code, end_date or _end_date(entity), result)
        if rows is None:
            return result

        queried_at = datetime.now(UTC)
        for row in rows:
            holder = _holder(row)
            if holder is None:
                continue
            payload = {"holders": [holder]}
            try:
                validate_payload("shareholder", payload)
            except Exception as exc:
                result.skipped.append(
                    Skipped(
                        provider="akshare",
                        reason="error",
                        detail=f"invalid holder payload: {type(exc).__name__}",
                    )
                )
                continue
            result.append(
                RegistryFactDraft(
                    fact_kind="shareholder",
                    payload=payload,
                    queried_at=queried_at,
                    valid_until=queried_at + timedelta(days=AKSHARE_CACHE_TTL_DAYS),
                    provider="akshare",
                )
            )
        if not result:
            result.skipped.append(
                Skipped(provider="akshare", reason="not_applicable", detail="no holder rows")
            )
        return result

    def search(self, query: str, *, limit: int = 10) -> SearchResult:
        """A 6-digit code resolves to its A-share security name; anything else is n/a."""
        result = SearchResult()
        code = stock_code_from_text(query)
        if code is None:
            result.skipped.append(
                Skipped(provider="akshare", reason="not_applicable", detail="not an A-share code")
            )
            return result
        rows = self._fetch_rows(code, None, result)
        if not rows:
            return result
        name = _text(rows[0].get("SECURITY_NAME_ABBR")) or code
        result.append(
            SearchCandidate(
                name=name,
                uscc=None,
                lei=None,
                registered_address=None,
                status_text=None,
                confidence="1",
            )
        )
        if len(result) > limit:
            del result[limit:]
        return result

    # -- HTTP ----------------------------------------------------------------------------

    def _allow_rate(self, entity: EntityView) -> bool:
        limiter = self._rate_limiter or rate_limit
        key = f"akshare:{self._org_id or entity.org_id or 'public'}"
        try:
            return bool(limiter(key, 1.0, 5))
        except redis.RedisError as exc:
            logger.warning(
                "akshare: rate limiter unavailable ({error}); allowing the call",
                error=type(exc).__name__,
            )
            degrade.note(2, "akshare")
            return True

    def _fetch_rows(
        self, code: str, end_date: str | None, result: ProviderResult | SearchResult
    ) -> list[dict[str, Any]] | None:
        rows: list[dict[str, Any]] = []
        pages = 1
        page = 1
        while page <= pages:
            params = _params(code, end_date, page)
            try:
                response = self.client.get(AKSHARE_PATH, params=params, headers=AKSHARE_HEADERS)
            except TransientError:
                self._record(result, "top10_holders", "error")
                raise
            except httpx.HTTPError as exc:
                self._record(result, "top10_holders", "error", detail=str(exc))
                raise TransientError(f"akshare top10_holders: {type(exc).__name__}") from exc

            if response.status_code == 429 or response.status_code >= 500:
                self._record(result, "top10_holders", "error", status_code=response.status_code)
                raise TransientError(f"akshare top10_holders: HTTP {response.status_code}")
            if response.status_code >= 400:
                self._record(result, "top10_holders", "error", status_code=response.status_code)
                result.skipped.append(
                    Skipped(
                        provider="akshare",
                        reason="error",
                        detail=f"HTTP {response.status_code}",
                    )
                )
                return None

            try:
                body = response.json()
            except ValueError:
                self._record(result, "top10_holders", "error", status_code=response.status_code)
                result.skipped.append(Skipped(provider="akshare", reason="error", detail="invalid JSON"))
                return None

            if not isinstance(body, dict) or not _success(body):
                self._record(result, "top10_holders", "error", status_code=response.status_code)
                detail = "success=false"
                if isinstance(body, dict):
                    detail = str(body.get("message") or detail)
                result.skipped.append(Skipped(provider="akshare", reason="error", detail=detail))
                return None

            self._record(result, "top10_holders", "ok", status_code=response.status_code)
            payload = body.get("result") or {}
            data = payload.get("data") if isinstance(payload, dict) else None
            if isinstance(data, list):
                rows.extend(item for item in data if isinstance(item, dict))
            try:
                pages = max(1, int(payload.get("pages") or 1)) if isinstance(payload, dict) else 1
            except (TypeError, ValueError):
                pages = 1
            page += 1

        return rows

    def _record(
        self,
        result: ProviderResult | SearchResult,
        operation: str,
        outcome: str,
        *,
        status_code: int | None = None,
        detail: str | None = None,
    ) -> None:
        record = ProviderCallRecord(
            provider="akshare",
            operation=operation,
            outcome=outcome,
            status_code=status_code,
            detail=detail,
        )
        result.calls.append(record)  # type: ignore[arg-type]
        if self._call_sink is not None:
            self._call_sink(record)
        else:
            record_provider_call(record)


# --------------------------------------------------------------------------------------
# Entity / response helpers
# --------------------------------------------------------------------------------------


def stock_code(entity: EntityView) -> str | None:
    """Return ``600519.SH`` when the entity carries an A-share code, else ``None``."""
    candidates: list[Any] = [entity.uscc]
    attrs = entity.attrs or {}
    for key in ("stock_code", "stockCode", "secu_code", "secuCode", "ticker", "listing_code"):
        candidates.append(attrs.get(key))
    aliases = attrs.get("aliases")
    if isinstance(aliases, list):
        candidates.extend(aliases)
    for raw in candidates:
        if isinstance(raw, dict):
            raw = raw.get("alias") or raw.get("value") or raw.get("code")
        if not isinstance(raw, str):
            continue
        code = stock_code_from_text(raw)
        if code is not None:
            return code
    return listed_code_by_name(entity.name) if entity.kind != "person" else None


def normalise_company_name(name: str) -> str:
    return _NAME_NOISE.sub("", unicodedata.normalize("NFKC", name or "")).lower()


def listed_code_by_name(name: str) -> str | None:
    """Exact full-name match only: a wrong company is worse than no lookup."""
    if not name:
        return None
    index = _listed_index()
    return index.get(normalise_company_name(name)) if index else None


def _listed_index() -> dict[str, str]:
    global _LISTED_INDEX
    path = LISTED_INDEX_PATH
    fresh = path.exists() and time.time() - path.stat().st_mtime < LISTED_INDEX_MAX_AGE_S
    if _LISTED_INDEX is not None and fresh:
        return _LISTED_INDEX
    if not fresh:
        try:
            rows = _download_listed_index()
            path.write_text(json.dumps(rows, ensure_ascii=False), encoding="utf-8")
        except Exception as exc:  # best-effort hint: enrich must never fail because the index is unreachable
            logger.warning("akshare: listed-company index refresh failed: {}", type(exc).__name__)
    try:
        rows = json.loads(path.read_text(encoding="utf-8")) if path.exists() else {}
    except (OSError, ValueError):
        rows = {}
    _LISTED_INDEX = {str(key): str(value) for key, value in rows.items()}
    return _LISTED_INDEX


def _download_listed_index() -> dict[str, str]:
    rows: dict[str, str] = {}
    with httpx.Client(timeout=30.0, headers={"Referer": "https://emweb.securities.eastmoney.com/"}) as client:
        page, pages = 1, 1
        while page <= pages:
            response = client.get(
                LISTED_INDEX_URL,
                params={
                    "reportName": "RPT_F10_BASIC_ORGINFO",
                    "columns": "SECUCODE,ORG_NAME",
                    "pageSize": "500",
                    "pageNumber": str(page),
                    "source": "HSF10",
                    "client": "PC",
                },
            )
            response.raise_for_status()
            result = response.json().get("result") or {}
            pages = int(result.get("pages") or 0)
            for row in result.get("data") or []:
                code = stock_code_from_text(str(row.get("SECUCODE") or ""))
                name = normalise_company_name(str(row.get("ORG_NAME") or ""))
                if code and name:
                    rows[name] = code
            page += 1
    if not rows:
        raise ValueError("empty listed-company index")
    return rows


def stock_code_from_text(value: str) -> str | None:
    text = value.strip()
    match = _STOCK_CODE_RE.match(text)
    if match is None:
        return None
    prefix, digits, suffix = (part.lower() if part else None for part in match.groups())
    if not isinstance(digits, str):
        return None
    market = suffix or prefix
    if market is None:
        if digits.startswith(("6", "9")):
            market = "sh"
        elif digits.startswith(("4", "8")):
            market = "bj"
        else:
            market = "sz"
    return f"{digits}.{market.upper()}"


def _end_date(entity: EntityView) -> str | None:
    attrs = entity.attrs or {}
    for key in ("end_date", "report_date", "reportDate"):
        raw = attrs.get(key)
        if isinstance(raw, str) and raw.strip():
            return raw.strip()[:10]
    return None


def _params(code: str, end_date: str | None, page: int) -> dict[str, str]:
    filters = f'(SECUCODE="{code}")'
    if end_date:
        filters += f"(END_DATE='{end_date}')"
    return {
        "sortColumns": "HOLD_NUM",
        "sortTypes": "-1",
        "pageSize": str(PAGE_SIZE),
        "pageNumber": str(page),
        "reportName": REPORT_NAME,
        "columns": "ALL",
        "filter": filters,
    }


def _success(body: dict[str, Any]) -> bool:
    success = body.get("success")
    code = body.get("code")
    return (success is True or success == "true") and code in (0, "0", None)


def _holder(row: dict[str, Any]) -> dict[str, Any] | None:
    name = _text(row.get("HOLDER_NAME"))
    if not name:
        return None
    ratio_raw = row.get("FREE_HOLDNUM_RATIO")
    if ratio_raw is None:
        ratio_raw = row.get("HOLD_RATIO")
    holder: dict[str, Any] = {
        "holder_name": name,
        "holder_type": _holder_type(row),
    }
    ratio = _ratio(ratio_raw)
    if ratio is not None:
        holder["ratio"] = ratio
    return holder


def _holder_type(row: dict[str, Any]) -> str:
    raw = str(row.get("IS_HOLDORG") or row.get("HOLDER_TYPE") or "").strip()
    if raw in {"1", "机构", "公司", "company"}:
        return "company"
    if raw in {"0", "自然人", "natural_person"}:
        return "natural_person"
    return "other"


def _ratio(raw: Any) -> dict[str, str] | None:
    if raw is None:
        return None
    try:
        percent = Decimal(str(raw))
    except InvalidOperation:
        return None
    value = percent / Decimal(100)
    return {"value": _decimal(value), "raw_text": f"{raw}%"}


def _decimal(value: Decimal) -> str:
    text = format(value, "f")
    if "." in text:
        text = text.rstrip("0").rstrip(".")
    return text or "0"


def _text(value: Any) -> str | None:
    if isinstance(value, str):
        stripped = value.strip()
        return stripped or None
    if isinstance(value, (int, float)):
        return str(value)
    return None


__all__ = [
    "AKSHARE_API",
    "AKSHARE_BASE",
    "AkshareProvider",
    "stock_code",
    "stock_code_from_text",
]
