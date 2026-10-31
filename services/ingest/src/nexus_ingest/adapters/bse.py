"""北交所（BSE）采集器。

接口照 spec 10.1 与最终审查录制的真实响应（``tests/fixtures/bse/real_*.json``）：
项目列表 ``infoResult.do``（``keyword`` + 从 0 开始的 ``page``）、详情 ``infoDetailResult.do``
（只认 ``id``，不认 ``itemNo``）、下载 ``https://www.bse.cn`` + ``destFilePath``。

两个接口都是 ``POST`` + form，且必须同时带 ``X-Requested-With: XMLHttpRequest``、Referer
和浏览器 User-Agent；缺 ``X-Requested-With`` 时 nginx 直接返回 403 HTML。响应体包在 JSONP
外衣 ``null(...)`` 里（录制文件已剥掉外衣，测试里会重新包回去），先剥外衣再解析 JSON。
"""

from __future__ import annotations

import datetime as dt
import json
import re
from collections.abc import Mapping
from typing import Any

import httpx
from loguru import logger

from nexus_common.errors import NexusError, TransientError
from nexus_common.http import client as make_client
from nexus_contracts.generated.internal import Board, Exchange, IssuerCandidate, IssuerCandidatePage

from .base import (
    INQUIRY_DOC_TYPES,
    INQUIRY_LETTER,
    INQUIRY_RESPONSE,
    OTHER,
    PROSPECTUS_FILING,
    PROSPECTUS_HEARING,
    PROSPECTUS_REGISTRATION,
    RemoteFile,
    get_bytes,
    infer_inquiry_round,
    optional_text,
    parse_date,
    require_int,
    require_list,
    require_text,
    sort_remote_files,
    upstream,
)

BSE_BASE = "https://www.bse.cn"
BSE_API = f"{BSE_BASE}/projectNewsController"
BSE_SEARCH_URL = f"{BSE_API}/infoResult.do"
BSE_DETAIL_URL = f"{BSE_API}/infoDetailResult.do"
BSE_REFERER = "https://www.bse.cn/projectNews/projectNews.html"
BSE_REQUESTED_WITH = "XMLHttpRequest"
#: The endpoint rejects the default httpx User-Agent as well; use a normal desktop browser string.
BSE_USER_AGENT = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36"
)

ANNOUNCEMENT = "announcement"
ALLOTMENT_RESULT = "allotment_result"

#: ``status`` → 交易所审核状态文本. Unknown codes are kept verbatim (see ``_audit_status``).
_BSE_STATUS: dict[str, str] = {
    "P01": "已受理",
    "P02": "已问询",
    "P03": "上市委会议",
    "P04": "提交注册",
    "P05": "注册生效",
    "P06": "中止",
    "P07": "终止",
}

#: ``get_issuer`` scans the project list because the detail endpoint only accepts ``id``.
#: BSE returns about 874 projects in total, so a bounded scan is enough to locate one itemNo.
_LOOKUP_PAGE_SIZE = 100
_LOOKUP_MAX_PAGES = 20

_JSONP_RE = re.compile(r"^\s*(?:null|[A-Za-z_$][\w$.]*)\s*\((.*)\)\s*;?\s*$", re.DOTALL)

#: Prospectus versions are only meaningful when the title is actually a prospectus
#: (招股说明书, or 公开发行说明书 for NEEQ 精选层 / BSE filings).
#: ``发行保荐书（上会稿）`` must stay ``other`` instead of becoming a prospectus.
_PROSPECTUS_MARKERS: tuple[tuple[str, str], ...] = (
    ("注册稿", PROSPECTUS_REGISTRATION),
    ("上会稿", PROSPECTUS_HEARING),
    ("审议稿", PROSPECTUS_HEARING),
    ("申报稿", PROSPECTUS_FILING),
)
_PROSPECTUS_TITLES = ("招股说明书", "招股意向书", "公开发行说明书")


class BseCollector:
    """``Collector`` implementation for 北京证券交易所."""

    exchange = "bse"

    def __init__(self, client: httpx.Client | None = None) -> None:
        # Production passes nexus_common.http.client("bse") (120s read); tests pass a respx client.
        self._client = client
        self._missing: list[dict[str, str | None]] = []

    @property
    def client(self) -> httpx.Client:
        if self._client is None:
            self._client = make_client("bse")
        return self._client

    @property
    def missing(self) -> list[dict[str, str | None]]:
        """Entries skipped by the last ``list_files`` call (same shape as ingest ``missing``)."""
        return list(self._missing)

    # -- Collector ------------------------------------------------------------------

    def search(self, q: str, page: int, size: int) -> IssuerCandidatePage:
        context = "bse search"
        rows, total = self._search_rows(q, page, size, context=context)
        return IssuerCandidatePage(
            items=[self._candidate(row, context=context) for row in rows],
            page=page,
            size=size,
            total=total,
        )

    def get_issuer(self, external_ref: str) -> IssuerCandidate:
        context = "bse get_issuer"
        row = self._find_row(external_ref, context=context)
        return self._candidate(row, context=context)

    def list_files(self, external_ref: str) -> list[RemoteFile]:
        context = "bse list_files"
        self._missing = []
        detail = self._detail(external_ref, context=context)
        files: list[RemoteFile] = []

        disclosure = detail.get("xxgkInfo")
        if disclosure is not None:
            if not isinstance(disclosure, Mapping):
                raise upstream(context, "field 'xxgkInfo' is not an object")
            for material_type, versions in disclosure.items():
                if not isinstance(versions, Mapping):
                    raise upstream(context, f"field 'xxgkInfo.{material_type}' is not an object")
                for version, rows in versions.items():
                    if not isinstance(rows, list):
                        raise upstream(
                            context,
                            f"field 'xxgkInfo.{material_type}.{version}' is not a list",
                        )
                    files.extend(
                        self._row_files(
                            rows,
                            context=f"{context} xxgkInfo.{material_type}.{version}",
                        )
                    )

        for section in ("wxhfhInfo", "hyggjgInfo", "hztzInfo"):
            rows = detail.get(section)
            if rows is None:
                continue
            if not isinstance(rows, list):
                raise upstream(context, f"field '{section}' is not a list")
            files.extend(self._row_files(rows, context=f"{context} {section}"))

        # Duplicate versions (same document, different publish dates) are intentionally kept.
        return sort_remote_files(files)

    def download(self, f: RemoteFile) -> bytes:
        return get_bytes(self.client, f.url, headers=self._headers(), context="bse download")

    # -- internals ------------------------------------------------------------------

    def _headers(self) -> dict[str, str]:
        return {
            "X-Requested-With": BSE_REQUESTED_WITH,
            "Referer": BSE_REFERER,
            "User-Agent": BSE_USER_AGENT,
            "Accept": "application/json, text/javascript, */*; q=0.01",
        }

    def _post_json(self, url: str, data: Mapping[str, str], *, context: str) -> Any:
        """POST a form and decode the (possibly JSONP-wrapped) body.

        BSE answers 403 with an nginx HTML page when the browser headers are missing, and it may
        also answer HTML during maintenance. Both are retryable: a JSON decode error would make the
        Celery task fail non-retryably instead of being retried and recorded in ``missing``.
        """
        try:
            response = self.client.post(url, data=dict(data), headers=self._headers())
        except httpx.HTTPError as exc:
            raise TransientError(f"{context}: {type(exc).__name__}: {exc}") from exc

        status = response.status_code
        if status == 403 or status == 429 or status >= 500:
            raise TransientError(f"{context}: HTTP {status}")
        if status >= 400:
            # A 404 on the detail endpoint is not retryable; ``list_files`` turns it into
            # ISSUER_NOT_FOUND and the collect task records the single file as missing.
            raise upstream(context, f"HTTP {status}")

        return _decode_body(response.text, context=context)

    def _search_rows(self, q: str, page: int, size: int, *, context: str) -> tuple[list[Any], int]:
        payload = self._post_json(
            BSE_SEARCH_URL,
            {"page": str(max(page - 1, 0)), "pageSize": str(size), "keyword": q},
            context=context,
        )
        if payload in (None, []):
            # No result page at all is a valid empty result (page/size are 1-based in the interface).
            return [], 0
        if not isinstance(payload, list):
            raise upstream(context, "response is not a list")
        first = payload[0] if payload else None
        if not isinstance(first, Mapping):
            raise upstream(context, "field '[0]' is not an object")
        list_info = first.get("listInfo")
        if not isinstance(list_info, Mapping):
            raise upstream(context, "response is missing field 'listInfo'")
        rows = require_list(list_info, "content", context=context)
        total = require_int(list_info, "totalElements", context=context)
        return rows, total

    def _find_row(self, external_ref: str, *, context: str) -> Mapping[str, Any]:
        ref = external_ref.strip()
        if not ref:
            raise NexusError("ISSUER_NOT_FOUND", "bse: external_ref is empty")

        # First try the documented keyword search with the GF number / id itself.
        found = self._scan_for_row(ref, ref, context=context)
        if found is not None:
            return found

        # The endpoint's keyword search may only match company names. Fall back to a bounded
        # full scan (BSE has < 1000 audit projects) so ``get_issuer('GF...')`` still works.
        found = self._scan_for_row("", ref, context=context)
        if found is not None:
            return found

        raise NexusError("ISSUER_NOT_FOUND", f"bse: no audit project with id {external_ref!r}")

    def _scan_for_row(self, q: str, ref: str, *, context: str) -> Mapping[str, Any] | None:
        rows, total = self._search_rows(q, 1, _LOOKUP_PAGE_SIZE, context=context)
        found = _matching_row(rows, ref)
        if found is not None:
            return found

        page = 2
        while len(rows) < total and page <= _LOOKUP_MAX_PAGES:
            rows, total = self._search_rows(q, page, _LOOKUP_PAGE_SIZE, context=context)
            found = _matching_row(rows, ref)
            if found is not None:
                return found
            page += 1
        return None

    def _detail_id(self, external_ref: str, *, context: str) -> str:
        ref = external_ref.strip()
        if ref.isdigit():
            return ref
        row = self._find_row(ref, context=context)
        return str(require_int(row, "id", context=context))

    def _detail(self, external_ref: str, *, context: str) -> Mapping[str, Any]:
        detail_id = self._detail_id(external_ref, context=context)
        payload = self._post_json(BSE_DETAIL_URL, {"id": detail_id}, context=context)
        if not isinstance(payload, list) or not payload:
            raise NexusError("ISSUER_NOT_FOUND", f"bse: no detail for audit project {external_ref!r}")
        first = payload[0]
        # The recorded API returns ``[{}]`` (not 404) when an unsupported key such as itemNo is sent.
        if not isinstance(first, Mapping) or not first:
            raise NexusError("ISSUER_NOT_FOUND", f"bse: no detail for audit project {external_ref!r}")
        return first

    def _row_files(self, rows: list[Any], *, context: str) -> list[RemoteFile]:
        files: list[RemoteFile] = []
        for row in rows:
            if not isinstance(row, Mapping):
                raise upstream(context, "file row is not an object")
            title = require_text(row, "disclosureTitle", context=context)
            path = optional_text(row, "destFilePath")
            if path is None:
                # No downloadable object: skip it, and expose the same entry shape the ingest
                # service uses for `missing` so the caller can report why it is absent.
                self._missing.append({"title": title, "url": None, "reason": "unsupported_type"})
                logger.warning("bse: skip file without destFilePath title={!r}", title)
                continue

            doc_type = _doc_type_from_title(title)
            inquiry_round = infer_inquiry_round(title) if doc_type in INQUIRY_DOC_TYPES else None
            files.append(
                RemoteFile(
                    title=title,
                    url=_absolute_url(path),
                    doc_type=doc_type,
                    published_at=_file_date(row, context=context),
                    inquiry_round=inquiry_round,
                )
            )
        return files

    def _candidate(self, row: Any, *, context: str) -> IssuerCandidate:
        if not isinstance(row, Mapping):
            raise upstream(context, "field 'listInfo.content[]' is not an object")
        status = require_text(row, "status", context=context)
        updated_on = _jackson_date(row.get("updateDate"), field="updateDate", context=context)
        if updated_on is None:
            raise upstream(context, "response is missing field 'updateDate'")
        return IssuerCandidate(
            exchange=Exchange("bse"),
            external_ref=require_text(row, "itemNo", context=context),
            name=require_text(row, "companyName", context=context),
            board=Board("bse"),
            audit_status=_audit_status(status),
            sponsor=optional_text(row, "sponsorOrg"),
            accepted_on=_jackson_date(row.get("receiveDate"), field="receiveDate", context=context),
            updated_on=updated_on,
        )


COLLECTOR = BseCollector


# --------------------------------------------------------------------------------------
# Response helpers
# --------------------------------------------------------------------------------------


def _decode_body(body: str, *, context: str) -> Any:
    """Strip an optional JSONP wrapper and parse JSON; HTML/non-JSON is a retryable failure."""
    text = body.lstrip("\ufeff")
    match = _JSONP_RE.match(text)
    if match is not None:
        text = match.group(1)
    try:
        return json.loads(text)
    except (TypeError, ValueError) as exc:
        raise TransientError(f"{context}: response is not JSON (HTML login/403 page?)") from exc


def _matching_row(rows: list[Any], ref: str) -> Mapping[str, Any] | None:
    """Locate a list row by GF ``itemNo`` first, then by the detail primary key ``id``."""
    for row in rows:
        if not isinstance(row, Mapping):
            continue
        if optional_text(row, "itemNo") == ref:
            return row
        raw_id = row.get("id")
        if raw_id is not None and str(raw_id).strip() == ref:
            return row
    return None


def _audit_status(raw: str) -> str:
    """Map a BSE status code to its text; unknown codes are kept as-is."""
    code = raw.strip()
    mapped = _BSE_STATUS.get(code.upper())
    if mapped is not None:
        return mapped
    base_code = code.split("-", 1)[0].upper()
    return _BSE_STATUS.get(base_code, code)


def _jackson_date(value: Any, *, field: str, context: str) -> dt.date | None:
    """Read a Jackson-serialized ``java.util.Date``.

    Prefer the wall-clock components (``year`` from 1900, ``month`` 0-based, ``date`` day) so a
    Chinese-midnight timestamp does not shift to the previous UTC day; fall back to ``time`` in
    milliseconds (UTC) when only that field exists.
    """
    if value is None or value == "":
        return None
    if isinstance(value, str):
        return parse_date(value, field=field, context=context)
    if isinstance(value, Mapping):
        year, month, day = value.get("year"), value.get("month"), value.get("date")
        if (
            isinstance(year, int)
            and not isinstance(year, bool)
            and isinstance(month, int)
            and not isinstance(month, bool)
            and isinstance(day, int)
            and not isinstance(day, bool)
        ):
            try:
                # Jackson's month is 0-based; year is years since 1900.
                return dt.date(year + 1900, month + 1, day)
            except ValueError:
                pass
        timestamp = value.get("time")
        if isinstance(timestamp, int) and not isinstance(timestamp, bool):
            return dt.datetime.fromtimestamp(timestamp / 1000, tz=dt.UTC).date()
    raise upstream(context, f"field '{field}' is not a valid Jackson date: {value!r}")


def _file_date(row: Mapping[str, Any], *, context: str) -> dt.date | None:
    """``publishDate`` (``YYYY-MM-DD``) first, then the ``pubDate`` timestamp."""
    publish_date = row.get("publishDate")
    if publish_date not in (None, ""):
        if isinstance(publish_date, str):
            return parse_date(publish_date, field="publishDate", context=context)
        return _jackson_date(publish_date, field="publishDate", context=context)
    return _jackson_date(row.get("pubDate"), field="pubDate", context=context)


def _doc_type_from_title(title: str) -> str:
    """Classify BSE titles.

    BSE assigns every attached document a version tag (``上会稿``/``注册稿``/``申报稿``), not just
    the prospectus. Only 招股说明书 / 公开发行说明书 titles become a prospectus; 发行保荐书（上会稿）
    and 法律意见书（注册稿） stay ``other``.
    """
    if any(word in title for word in _PROSPECTUS_TITLES):
        for marker, doc_type in _PROSPECTUS_MARKERS:
            if marker in title:
                return doc_type
        return PROSPECTUS_FILING
    if "问询" in title and ("回复" in title or "答复" in title):
        return INQUIRY_RESPONSE
    if "落实函" in title and "回复" in title:
        return INQUIRY_RESPONSE
    if "配售结果" in title:
        return ALLOTMENT_RESULT
    if "问询函" in title or "落实函" in title:
        return INQUIRY_LETTER
    if "上市委" in title or "审议会议" in title or "公告" in title:
        return ANNOUNCEMENT
    return OTHER


def _absolute_url(path: str) -> str:
    stripped = path.strip()
    if stripped.startswith(("http://", "https://")):
        return stripped
    if not stripped.startswith("/"):
        stripped = f"/{stripped}"
    return f"{BSE_BASE}{stripped}"
