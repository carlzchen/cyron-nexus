"""上交所（科创板、主板）采集器。

接口照 spec 10.1：项目列表 ``SH_XM_LB``、文件列表 ``GP_COMMON_FILE_SEARCH``、下载
``static.sse.com.cn`` + ``filePath``；所有请求必须带 Referer。参数名与响应结构取自
kuaichengzhang/ipo-monitor 的实测接口，录制样本见 ``tests/fixtures/sse/``（合成样本）。
"""

from __future__ import annotations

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
    map_board,
    optional_date,
    optional_text,
    require_date,
    require_field,
    require_int,
    require_list,
    require_text,
    sort_remote_files,
    upstream,
)

SSE_API = "https://query.sse.com.cn/commonSoaQuery.do"
SSE_STATIC = "https://static.sse.com.cn"
SSE_REFERER = "https://www.sse.com.cn/"

# spec 10.1 文件类型代号：I0011 申报稿、I0012 上会稿、I0013 注册稿；问询函/回复用 I0020/I0021。
FILE_TYPE_DOC_TYPES: dict[str, str] = {
    "I0011": "prospectus_filing",
    "I0012": "prospectus_hearing",
    "I0013": "prospectus_registration",
    "I0020": "inquiry_letter",
    "I0021": "inquiry_response",
}

BOARDS: dict[str, BoardName] = {
    "科创板": "star",
    "主板": "main",
    "star": "star",
    "main": "main",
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
            params={"sqlId": "SH_XM_LB", "companyFullName": q, **_page_params(page, size)},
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
            title = require_text(row, "fileName", context=context)
            file_path = require_text(row, "filePath", context=context)
            file_type = optional_text(row, "fileType")
            doc_type = FILE_TYPE_DOC_TYPES.get((file_type or "").upper()) or doc_type_from_title(title)
            inquiry_round = infer_inquiry_round(title) if doc_type in INQUIRY_DOC_TYPES else None
            files.append(
                RemoteFile(
                    title=title,
                    url=_static_url(file_path),
                    doc_type=doc_type,
                    published_at=optional_date(row, "publishDate", context=context),
                    inquiry_round=inquiry_round,
                )
            )
        # Duplicate versions (same fileName, different publishDate) are intentionally kept.
        return sort_remote_files(files)

    def download(self, f: RemoteFile) -> bytes:
        return get_bytes(self.client, f.url, headers=self._headers(), context="sse download")

    # -- internals ------------------------------------------------------------------

    def _headers(self) -> dict[str, str]:
        return {"Referer": SSE_REFERER, "Accept": "application/json, text/plain, */*"}

    def _candidate(self, row: Any, *, context: str) -> IssuerCandidate:
        if not isinstance(row, Mapping):
            raise upstream(context, "field 'pageHelp.data[]' is not an object")
        board = map_board(require_text(row, "board", context=context), mapping=BOARDS, context=context)
        return IssuerCandidate(
            exchange=Exchange("sse"),
            external_ref=require_text(row, "stockAuditNum", context=context),
            name=require_text(row, "companyFullName", context=context),
            board=Board(board),
            audit_status=require_text(row, "currStatus", context=context),
            sponsor=optional_text(row, "sponsor"),
            accepted_on=optional_date(row, "auditApplyDate", context=context),
            updated_on=require_date(row, "updateDate", context=context),
        )


def _page_params(page: int, size: int) -> dict[str, str]:
    return {
        "pageHelp.pageNo": str(page),
        "pageHelp.pageSize": str(size),
        "pageHelp.beginPage": str(page),
        "pageHelp.cacheSize": "1",
        "pageHelp.endPage": str(page),
    }


def _static_url(file_path: str) -> str:
    path = file_path.strip()
    if not path.startswith("/"):
        path = f"/{path}"
    return f"{SSE_STATIC}{path}"
