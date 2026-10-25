"""上交所（科创板）采集器。

接口照 spec 10.1 与最终审查录制的真实响应（``tests/fixtures/sse/real_*.json``）：
项目列表 ``SH_XM_LB``（搜索参数 ``stockAuditName``）、文件列表 ``GP_COMMON_FILE_SEARCH``、
下载 ``https://static.sse.com.cn/stock`` + ``filePath``；所有请求必须带 Referer。

SH_XM_LB 当前只返回科创板项目（``issueMarketType`` 全为 1），其他值视为上游异常，
避免把主板项目错标成科创板。
"""

from __future__ import annotations

import datetime as dt
from collections.abc import Mapping
from typing import Any

import httpx

from nexus_common.errors import NexusError
from nexus_common.http import client as make_client
from nexus_contracts.generated.internal import Board, Exchange, IssuerCandidate, IssuerCandidatePage

from .base import (
    INQUIRY_DOC_TYPES,
    BoardName,
    RemoteFile,
    doc_type_from_title,
    get_bytes,
    get_json,
    infer_inquiry_round,
    optional_text,
    parse_date,
    require_field,
    require_int,
    require_list,
    require_text,
    sort_remote_files,
    upstream,
)

SSE_API = "https://query.sse.com.cn/commonSoaQuery.do"
SSE_STATIC = "https://static.sse.com.cn"
SSE_STOCK_PREFIX = "/stock"
SSE_REFERER = "https://kcb.sse.com.cn/"

#: ``currStatus`` → 交易所状态文本（数字含义来自真实响应的数量分布，UAT 时复核）。
_AUDIT_STATUS: dict[int, str] = {
    1: "已受理",
    2: "已问询",
    3: "上市委会议",
    4: "提交注册",
    5: "注册生效",
    6: "不予注册",
    7: "中止",
    8: "终止",
}


class SseCollector:
    """``Collector`` implementation for 上海证券交易所."""

    exchange = "sse"

    def __init__(self, client: httpx.Client | None = None) -> None:
        # Production passes nexus_common.http.client("sse"); tests pass a respx-backed client.
        self._client = client

    @property
    def client(self) -> httpx.Client:
        if self._client is None:
            self._client = make_client("sse")
        return self._client

    # -- Collector ------------------------------------------------------------------

    def search(self, q: str, page: int, size: int) -> IssuerCandidatePage:
        context = "sse search"
        payload = get_json(
            self.client,
            SSE_API,
            params={"sqlId": "SH_XM_LB", "stockAuditName": q, **_page_params(page, size)},
            headers=self._headers(),
            context=context,
        )
        page_help = require_field(payload, "pageHelp", context=context)
        rows = require_list(page_help, "data", context=context)
        total = require_int(page_help, "total", context=context)
        return IssuerCandidatePage(
            items=[self._candidate(row, context=context) for row in rows],
            page=page,
            size=size,
            total=total,
        )

    def get_issuer(self, external_ref: str) -> IssuerCandidate:
        context = "sse get_issuer"
        payload = get_json(
            self.client,
            SSE_API,
            params={"sqlId": "SH_XM_LB", "stockAuditNum": external_ref, **_page_params(1, 1)},
            headers=self._headers(),
            context=context,
        )
        page_help = require_field(payload, "pageHelp", context=context)
        rows = require_list(page_help, "data", context=context)
        for row in rows:
            if isinstance(row, Mapping) and str(row.get("stockAuditNum", "")).strip() == external_ref:
                return self._candidate(row, context=context)
        raise NexusError("ISSUER_NOT_FOUND", f"sse: no audit project with id {external_ref!r}")

    def list_files(self, external_ref: str) -> list[RemoteFile]:
        context = "sse list_files"
        payload = get_json(
            self.client,
            SSE_API,
            params={"sqlId": "GP_COMMON_FILE_SEARCH", "auditId": external_ref, **_page_params(1, 100)},
            headers=self._headers(),
            context=context,
        )
        page_help = require_field(payload, "pageHelp", context=context)
        rows = require_list(page_help, "data", context=context)
        files: list[RemoteFile] = []
        for row in rows:
            if not isinstance(row, Mapping):
                raise upstream(context, "field 'pageHelp.data[]' is not an object")
            real_title = optional_text(row, "fileTitle")
            # Real responses always carry fileTitle; fileName is the physical file name.
            title = real_title or require_text(row, "fileName", context=context)
            file_path = require_text(row, "filePath", context=context)
            doc_type = doc_type_from_title(title)
            inquiry_round = infer_inquiry_round(title) if doc_type in INQUIRY_DOC_TYPES else None
            files.append(
                RemoteFile(
                    title=title,
                    url=_static_url(file_path, with_stock_prefix=real_title is not None),
                    doc_type=doc_type,
                    published_at=_compact_date(
                        row, "fileUpdTime", context=context, required=False, fallback_key="publishDate"
                    ),
                    inquiry_round=inquiry_round,
                )
            )
        # Duplicate versions (same file, different fileUpdTime) are intentionally kept.
        return sort_remote_files(files)

    def download(self, f: RemoteFile) -> bytes:
        return get_bytes(self.client, f.url, headers=self._headers(), context="sse download")

    # -- internals ------------------------------------------------------------------

    def _headers(self) -> dict[str, str]:
        return {"Referer": SSE_REFERER, "Accept": "application/json, text/plain, */*"}

    def _candidate(self, row: Any, *, context: str) -> IssuerCandidate:
        if not isinstance(row, Mapping):
            raise upstream(context, "field 'pageHelp.data[]' is not an object")
        market_type = require_int(row, "issueMarketType", context=context)
        if market_type != 1:
            raise upstream(context, f"field 'issueMarketType' has unsupported value {market_type!r}")
        board: BoardName = "star"
        status_code = require_int(row, "currStatus", context=context)
        updated_on = _compact_date(row, "updateDate", context=context, required=True)
        assert updated_on is not None  # required=True already raised otherwise
        return IssuerCandidate(
            exchange=Exchange("sse"),
            external_ref=str(require_int(row, "stockAuditNum", context=context)),
            name=require_text(row, "stockAuditName", context=context),
            board=Board(board),
            audit_status=_AUDIT_STATUS.get(status_code, str(status_code)),
            sponsor=_sponsor(row),
            accepted_on=_compact_date(row, "auditApplyDate", context=context),
            updated_on=updated_on,
        )


def _sponsor(row: Mapping[str, Any]) -> str | None:
    """First 保荐机构 entry (``i_intermediaryType == 1``); other intermediary kinds are ignored."""
    intermediaries = row.get("intermediary")
    if not isinstance(intermediaries, list):
        return None
    for entry in intermediaries:
        if not isinstance(entry, Mapping):
            continue
        raw_kind = entry.get("i_intermediaryType")
        if raw_kind is None:
            continue
        try:
            kind = int(raw_kind)
        except (TypeError, ValueError):
            continue
        if kind == 1:
            return optional_text(entry, "i_intermediaryName")
    return None


def _compact_date(
    row: Mapping[str, Any],
    key: str,
    *,
    context: str,
    required: bool = False,
    fallback_key: str | None = None,
) -> dt.date | None:
    """SSE timestamps are ``yyyyMMddHHmmss``; the date is the first eight characters."""
    value = row.get(key)
    if value in (None, "") and fallback_key is not None:
        value = row.get(fallback_key)
    if value in (None, ""):
        if required:
            raise upstream(context, f"response is missing field '{key}'")
        return None
    text = str(value).strip()
    if text.isdigit() and len(text) >= 8:
        text = text[:8]
    return parse_date(text, field=key, context=context)


def _page_params(page: int, size: int) -> dict[str, str]:
    return {
        "pageHelp.pageNo": str(page),
        "pageHelp.pageSize": str(size),
        "pageHelp.beginPage": str(page),
        "pageHelp.cacheSize": "1",
        "pageHelp.endPage": str(page),
    }


def _static_url(file_path: str, *, with_stock_prefix: bool = True) -> str:
    path = file_path.strip()
    if not path.startswith("/"):
        path = f"/{path}"
    prefix = SSE_STOCK_PREFIX if with_stock_prefix else ""
    return f"{SSE_STATIC}{prefix}{path}"
