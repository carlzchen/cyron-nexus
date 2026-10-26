"""港交所（HKEXnews）采集器。

接口照 spec 10.1、plan-m2m4.md T60 与真实录制样本（``tests/fixtures/hkex/``）：

- 申请版本 / 聆讯后资料集列表 ``ncms/json/eds/appactive_app_sehk_c.json``：当日全量申请人，
  接口不支持搜索参数，适配器拉一次后本地按申请人名子串过滤并分页；
- 代码 → 内部 ``stockId``：``search/prefix.do``（JSONP，录制文件已剥外衣）；
- 公告 / 配发结果：``search/titleSearchServlet.do``，空 ``result`` 视为“无公告”，记
  ``skipped(not_applicable)``，不抛错（fixture README 记录了这一真实响应）；
- 下载：``https://www1.hkexnews.hk/app/`` + ``u1``。

每个 HTTP 请求只带浏览器 User-Agent，不需要 Referer / Cookie。类别字段是繁体中文，分类时同时
认繁简两种写法，避免英文版 / 简中版接口把同一份文件判成 ``other``。
"""

from __future__ import annotations

import datetime as dt
import json
import re
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

import httpx
from loguru import logger

from nexus_common.errors import NexusError
from nexus_common.http import client as make_client
from nexus_contracts.generated.internal import Board, Exchange, IssuerCandidate, IssuerCandidatePage

from .base import (
    OTHER,
    RemoteFile,
    get_bytes,
    get_json,
    optional_text,
    require_int,
    require_list,
    require_text,
    send,
    sort_remote_files,
    upstream,
)

HKEX_BASE = "https://www1.hkexnews.hk"
HKEX_APPACTIVE_URL = f"{HKEX_BASE}/ncms/json/eds/appactive_app_sehk_c.json"
HKEX_PREFIX_URL = f"{HKEX_BASE}/search/prefix.do"
HKEX_TITLE_SEARCH_URL = f"{HKEX_BASE}/search/titleSearchServlet.do"
HKEX_FILE_BASE = f"{HKEX_BASE}/app/"
#: The endpoint rejects the default httpx User-Agent; only a browser UA is required.
HKEX_USER_AGENT = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36"
)

#: contracts/openapi.yaml#/components/schemas/DocType values used by the HKEX adapter.
PHIP = "phip"
PROSPECTUS_HK = "prospectus_hk"
ALLOTMENT_RESULT = "allotment_result"
ANNOUNCEMENT = "announcement"

#: ``ls[].nF`` / ``ls[].nS1`` keywords; both traditional (繁) and simplified (简) spellings.
_APPLICATION_VERSION = ("申請版本", "申请版本")
_POST_HEARING = ("聆訊後資料集", "聆讯后数据集")
_ALLOTMENT_RESULT = ("配發結果", "配发结果")
#: 修訂版 is a later version even though it carries no 第N次呈交 marker.
_REVISED = ("修訂版", "修订版")

_JSONP_RE = re.compile(r"^\s*(?:[A-Za-z_$][\w$.]*)\s*\((.*)\)\s*;?\s*$", re.DOTALL)
_SUBMISSION_RE = re.compile(r"第\s*([一二三四五六七八九十百\d]+)\s*次呈交")
_CN_DIGITS = {"一": 1, "二": 2, "三": 3, "四": 4, "五": 5, "六": 6, "七": 7, "八": 8, "九": 9}


@dataclass(frozen=True, slots=True)
class Skipped:
    """A lookup that legitimately has no data (e.g. a stock has no allotment announcement)."""

    reason: str
    detail: str


class HkexCollector:
    """``Collector`` implementation for 香港交易所（HKEXnews）."""

    exchange = "hkex"

    def __init__(self, client: httpx.Client | None = None) -> None:
        # Production passes nexus_common.http.client("hkex") (120s read); tests pass a respx client.
        self._client = client
        self._missing: list[dict[str, str | None]] = []
        self._skipped: list[Skipped] = []

    @property
    def client(self) -> httpx.Client:
        if self._client is None:
            self._client = make_client("hkex")
        return self._client

    @property
    def missing(self) -> list[dict[str, str | None]]:
        """Entries skipped by the last ``list_files`` call (same shape as ingest ``missing``)."""
        return list(self._missing)

    @property
    def skipped(self) -> list[Skipped]:
        """Lookups skipped by the last announcement call (``not_applicable``, not an upstream error)."""
        return list(self._skipped)

    # -- Collector ------------------------------------------------------------------

    def search(self, q: str, page: int, size: int) -> IssuerCandidatePage:
        """Filter the full daily applicant list locally, then slice one page.

        ``appactive_app_sehk_c.json`` has no search parameter: every call downloads the whole
        list (343 applicants when recorded) and matching happens here.
        """
        context = "hkex search"
        query = q.strip().casefold()
        applicants = self._applicants(context=context)
        if query:
            matched = [
                row for row in applicants if query in require_text(row, "a", context=context).casefold()
            ]
        else:
            matched = applicants

        start = max(page - 1, 0) * max(size, 0)
        window = matched[start : start + size] if size > 0 else []
        return IssuerCandidatePage(
            items=[self._candidate(row, context=context) for row in window],
            page=page,
            size=size,
            total=len(matched),
        )

    def get_issuer(self, external_ref: str) -> IssuerCandidate:
        context = "hkex get_issuer"
        return self._candidate(self._find_applicant(external_ref, context=context), context=context)

    def list_files(self, external_ref: str) -> list[RemoteFile]:
        context = "hkex list_files"
        self._missing = []
        row = self._find_applicant(external_ref, context=context)
        files: list[RemoteFile] = []
        for entry in _entries(row, context=context):
            title = _category_text(entry, context=context)
            path = optional_text(entry, "u1")
            if path is None:
                # Only the multi-file index (u2) exists: there is no PDF to download.
                self._missing.append({"title": title, "url": None, "reason": "unsupported_type"})
                logger.warning("hkex: skip file without u1 title={!r}", title)
                continue
            files.append(
                RemoteFile(
                    title=title,
                    url=_file_url(path),
                    doc_type=_doc_type_from_category(title),
                    published_at=_optional_app_date(entry.get("d"), field="d", context=context),
                )
            )
        # Duplicate versions (same applicant, several 呈交) are intentionally kept and sorted by date.
        return sort_remote_files(files)

    def download(self, f: RemoteFile) -> bytes:
        return get_bytes(self.client, f.url, headers=self._headers(), context="hkex download")

    # -- HKEXnews extras ------------------------------------------------------------

    def resolve_stock_id(self, code: str) -> int | None:
        """Map a 5-digit stock code to the internal ``stockId`` used by titleSearchServlet.

        ``prefix.do`` also returns derivative codes (``25137`` for a stock code ``02513``); only
        the exact ``code`` match is accepted, and no match is ``None`` (not an error).
        """
        context = "hkex resolve_stock_id"
        ref = code.strip()
        if not ref:
            return None
        response = send(
            self.client,
            HKEX_PREFIX_URL,
            params={"callback": "callback", "lang": "EN", "type": "A", "name": ref, "market": "SEHK"},
            headers=self._headers(),
            context=context,
        )
        payload = _decode_jsonp(response.text, context=context)
        if not isinstance(payload, Mapping):
            raise upstream(context, "response is not an object")
        rows = require_list(payload, "stockInfo", context=context)
        for row in rows:
            if not isinstance(row, Mapping):
                raise upstream(context, "field 'stockInfo[]' is not an object")
            if optional_text(row, "code") == ref:
                return require_int(row, "stockId", context=context)
        return None

    def list_announcements(
        self,
        stock_code: str,
        *,
        from_date: dt.date | None = None,
        to_date: dt.date | None = None,
        row_range: int = 100,
    ) -> list[RemoteFile]:
        """Announcements for one listed stock, via HKEXnews titleSearchServlet.

        The default window is the last 365 days. An empty ``result`` means “no announcement”
        (recorded real response: ``{"result":"[]","recordCnt":0,...}``), so it becomes
        ``skipped(not_applicable)`` instead of an upstream failure.
        """
        context = "hkex list_announcements"
        self._skipped = []
        code = stock_code.strip()
        stock_id = self.resolve_stock_id(code)
        if stock_id is None:
            self._skipped.append(
                Skipped(reason="not_applicable", detail=f"unknown HKEX stock code {stock_code!r}")
            )
            return []

        end = to_date or dt.date.today()
        start = from_date or end - dt.timedelta(days=365)
        payload = get_json(
            self.client,
            HKEX_TITLE_SEARCH_URL,
            params={
                "sortDir": "0",
                "sortByOption": "0",
                "RowRange": str(row_range),
                "Lang": "EN",
                "stockId": str(stock_id),
                "documentType": "-1",
                "t1code": "40000",
                "t2Gcode": "-2",
                "t2code": "-2",
                "category": "0",
                "market": "SEHK",
                "from": start.strftime("%Y%m%d"),
                "to": end.strftime("%Y%m%d"),
                "MB-Daterange": "0",
                "searchType": "0",
            },
            headers=self._headers(),
            context=context,
        )

        rows = _result_rows(payload, context=context)
        if not rows:
            self._skipped.append(
                Skipped(
                    reason="not_applicable",
                    detail=(
                        f"no announcement for stock {code} between {start.isoformat()} and {end.isoformat()}"
                    ),
                )
            )
            return []

        files: list[RemoteFile] = []
        for row in rows:
            if not isinstance(row, Mapping):
                raise upstream(context, "field 'result[]' is not an object")
            title = optional_text(row, "TITLE") or optional_text(row, "title")
            link = optional_text(row, "FILE_LINK") or optional_text(row, "fileLink")
            if title is None or link is None:
                missing_title = title or "<untitled>"
                self._missing.append({"title": missing_title, "url": None, "reason": "unsupported_type"})
                logger.warning("hkex: skip announcement without TITLE/FILE_LINK title={!r}", missing_title)
                continue
            files.append(
                RemoteFile(
                    title=title,
                    url=_announcement_url(link),
                    doc_type=_announcement_doc_type(title),
                    published_at=_optional_announcement_date(row, context=context),
                )
            )
        return sort_remote_files(files)

    def list_allotment_results(
        self,
        stock_code: str,
        *,
        from_date: dt.date | None = None,
        to_date: dt.date | None = None,
        row_range: int = 100,
    ) -> list[RemoteFile]:
        """配發結果公告 only; an absent one is ``skipped(not_applicable)`` (AC4)."""
        announcements = self.list_announcements(
            stock_code, from_date=from_date, to_date=to_date, row_range=row_range
        )
        results = [f for f in announcements if f.doc_type == ALLOTMENT_RESULT]
        if not results and not self._skipped:
            self._skipped.append(
                Skipped(
                    reason="not_applicable",
                    detail=f"no allotment result announcement for stock {stock_code!r}",
                )
            )
        return results

    # -- internals ------------------------------------------------------------------

    def _headers(self) -> dict[str, str]:
        return {
            "User-Agent": HKEX_USER_AGENT,
            "Accept": "application/json, text/javascript, */*; q=0.01",
        }

    def _applicants(self, *, context: str) -> list[Any]:
        payload = get_json(self.client, HKEX_APPACTIVE_URL, headers=self._headers(), context=context)
        return require_list(payload, "app", context=context)

    def _find_applicant(self, external_ref: str, *, context: str) -> Mapping[str, Any]:
        ref = external_ref.strip()
        if not ref:
            raise NexusError("ISSUER_NOT_FOUND", "hkex: external_ref is empty")
        for row in self._applicants(context=context):
            if not isinstance(row, Mapping):
                raise upstream(context, "field 'app[]' is not an object")
            raw_id = row.get("id")
            if raw_id is not None and str(raw_id).strip() == ref:
                return row
        raise NexusError("ISSUER_NOT_FOUND", f"hkex: no applicant with id {external_ref!r}")

    def _candidate(self, row: Any, *, context: str) -> IssuerCandidate:
        if not isinstance(row, Mapping):
            raise upstream(context, "field 'app[]' is not an object")
        app_id = require_int(row, "id", context=context)
        name = require_text(row, "a", context=context)
        segment = require_text(row, "s", context=context).upper()
        # contracts/openapi.yaml#/components/schemas/Board only has hk_main for Hong Kong, so GEM
        # applicants (s=G) use the same board value.
        if segment not in {"A", "G"}:
            raise upstream(context, f"field 's' has unsupported value {segment!r}")

        accepted_on = _optional_app_date(row.get("d"), field="d", context=context)
        updated_on = _latest_date(row, context=context) or accepted_on
        if updated_on is None:
            raise upstream(context, "response is missing field 'd'")

        return IssuerCandidate(
            exchange=Exchange("hkex"),
            external_ref=str(app_id),
            name=name,
            board=Board("hk_main"),
            audit_status=_audit_status(row, context=context),
            sponsor=None,
            accepted_on=accepted_on,
            updated_on=updated_on,
        )


COLLECTOR = HkexCollector


# --------------------------------------------------------------------------------------
# Response helpers
# --------------------------------------------------------------------------------------


def _decode_jsonp(body: str, *, context: str) -> Any:
    """Strip the ``callback(...)`` wrapper and parse the JSON payload."""
    text = body.lstrip("\ufeff")
    match = _JSONP_RE.match(text)
    if match is not None:
        text = match.group(1)
    try:
        return json.loads(text)
    except (TypeError, ValueError) as exc:
        raise upstream(context, "response is not valid JSON") from exc


def _entries(row: Mapping[str, Any], *, context: str) -> list[Mapping[str, Any]]:
    entries = require_list(row, "ls", context=context)
    for entry in entries:
        if not isinstance(entry, Mapping):
            raise upstream(context, "field 'ls[]' is not an object")
    return entries


def _category_parts(entry: Mapping[str, Any]) -> list[str]:
    return [p for p in (optional_text(entry, key) for key in ("nF", "nS1", "nS2")) if p]


def _category_text(entry: Mapping[str, Any], *, context: str) -> str:
    parts = _category_parts(entry)
    if not parts:
        raise upstream(context, "field 'ls[]' has none of nF/nS1/nS2")
    return "－".join(parts)


def _audit_status(row: Mapping[str, Any], *, context: str) -> str:
    """Latest category text, preferring PHIP over the application version."""
    entries: list[tuple[dt.date, str]] = []
    for entry in _entries(row, context=context):
        parts = _category_parts(entry)
        if not parts:
            continue
        published = _optional_app_date(entry.get("d"), field="d", context=context) or dt.date.min
        entries.append((published, "－".join(parts)))
    for markers in (_POST_HEARING, _APPLICATION_VERSION):
        matches = [item for item in entries if _has_any(item[1], markers)]
        if matches:
            return max(matches, key=lambda item: item[0])[1]
    return "已遞交申請"


def _doc_type_from_category(text: str) -> str:
    if _has_any(text, _APPLICATION_VERSION):
        # 申請版本 → phip for the first submission, prospectus_hk for every later version.
        return PHIP if _is_first_submission(text) else PROSPECTUS_HK
    if _has_any(text, _POST_HEARING):
        return PHIP
    if _has_any(text, _ALLOTMENT_RESULT):
        return ALLOTMENT_RESULT
    if "公告" in text:
        return ANNOUNCEMENT
    return OTHER


def _announcement_doc_type(title: str) -> str:
    if _has_any(title, _ALLOTMENT_RESULT):
        return ALLOTMENT_RESULT
    return ANNOUNCEMENT


def _is_first_submission(text: str) -> bool:
    if _has_any(text, _REVISED):
        return False
    match = _SUBMISSION_RE.search(text)
    if match is None:
        return True
    return _cn_number(match.group(1)) == 1


def _cn_number(text: str) -> int | None:
    if text.isdigit():
        return int(text)
    if text == "十":
        return 10
    if "十" in text:
        tens_text, _, ones_text = text.partition("十")
        tens = _CN_DIGITS.get(tens_text, 1) if tens_text else 1
        ones = _CN_DIGITS.get(ones_text, 0) if ones_text else 0
        return tens * 10 + ones
    if len(text) == 1:
        return _CN_DIGITS.get(text)
    return None


def _has_any(text: str, markers: tuple[str, ...]) -> bool:
    return any(marker in text for marker in markers)


def _optional_app_date(value: Any, *, field: str, context: str) -> dt.date | None:
    """HKEX application dates are ``DD/MM/YYYY``."""
    if value is None or value == "":
        return None
    if isinstance(value, dt.datetime):
        return value.date()
    if isinstance(value, dt.date):
        return value
    text = str(value).strip()
    for fmt in ("%d/%m/%Y", "%Y-%m-%d", "%Y/%m/%d", "%Y%m%d"):
        try:
            return dt.datetime.strptime(text, fmt).date()
        except ValueError:
            continue
    raise upstream(context, f"field '{field}' is not a valid date: {value!r}")


def _optional_announcement_date(row: Mapping[str, Any], *, context: str) -> dt.date | None:
    raw = optional_text(row, "DATE_TIME") or optional_text(row, "dateTime") or optional_text(row, "DATE")
    if raw is None:
        return None
    return _optional_app_date(raw.split(" ", 1)[0], field="DATE_TIME", context=context)


def _latest_date(row: Mapping[str, Any], *, context: str) -> dt.date | None:
    dates = [
        _optional_app_date(entry.get("d"), field="d", context=context)
        for entry in _entries(row, context=context)
    ]
    present = [date for date in dates if date is not None]
    return max(present) if present else None


def _file_url(path: str) -> str:
    clean = path.strip()
    if clean.startswith(("http://", "https://")):
        return clean
    if clean.startswith("/app/"):
        return f"{HKEX_BASE}{clean}"
    if clean.startswith("app/"):
        return f"{HKEX_BASE}/{clean}"
    return f"{HKEX_FILE_BASE}{clean.lstrip('/')}"


def _announcement_url(link: str) -> str:
    clean = link.strip()
    if clean.startswith(("http://", "https://")):
        return clean
    if not clean.startswith("/"):
        clean = f"/{clean}"
    return f"{HKEX_BASE}{clean}"


def _result_rows(payload: Any, *, context: str) -> list[Any]:
    """``titleSearchServlet`` returns ``result`` as a JSON-encoded string (``"[]"`` when empty)."""
    if not isinstance(payload, Mapping):
        raise upstream(context, "response is not an object")
    raw = payload.get("result")
    if raw is None or raw == "":
        return []
    if isinstance(raw, str):
        try:
            raw = json.loads(raw)
        except (TypeError, ValueError) as exc:
            raise upstream(context, "field 'result' is not valid JSON") from exc
    if not isinstance(raw, list):
        raise upstream(context, "field 'result' is not a list")
    return raw
