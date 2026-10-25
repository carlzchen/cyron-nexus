"""深交所（创业板、主板）采集器。

接口照 spec 10.1：项目列表 ``/api/ras/projectrends/query?bizType=1``、详情 ``details?id=``、
下载 ``reportdocs.static.szse.cn`` + ``dfpth``；所有请求带 Referer 与 X-Requested-With。
``enquiryResponseAttachment`` 是问询回复。录制样本见 ``tests/fixtures/szse/``（合成样本）。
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
    require_int,
    require_list,
    require_text,
    sort_remote_files,
    upstream,
)

SZSE_API = "https://www.szse.cn/api/ras/projectrends"
SZSE_STATIC = "https://reportdocs.static.szse.cn"
SZSE_REFERER = "https://www.szse.cn/ipo/project/index.html"
SZSE_REQUESTED_WITH = "XMLHttpRequest"

BOARDS: dict[str, BoardName] = {
    "创业板": "chinext",
    "主板": "main",
    "chinext": "chinext",
    "main": "main",
}

# (详情响应内的附件字段, 该字段的 doc_type)；招股书按标题区分申报稿/上会稿/注册稿。
_ATTACHMENTS: tuple[tuple[str, str | None], ...] = (
    ("prospectusAttachment", None),
    ("enquiryLetterAttachment", "inquiry_letter"),
    ("enquiryResponseAttachment", "inquiry_response"),
)


class SzseCollector:
    """``Collector`` implementation for 深圳证券交易所."""

    exchange = "szse"

    def __init__(self, client: httpx.Client | None = None) -> None:
        # Production passes nexus_common.http.client("szse"); tests pass a respx-backed client.
        self._client = client

    @property
    def client(self) -> httpx.Client:
        if self._client is None:
            self._client = make_client("szse")
        return self._client

    # -- Collector ------------------------------------------------------------------

    def search(self, q: str, page: int, size: int) -> IssuerCandidatePage:
        context = "szse search"
        payload = get_json(
            self.client,
            f"{SZSE_API}/query",
            params={
                "bizType": "1",
                "keyword": q,
                "pageNum": str(page),
                "pageSize": str(size),
            },
            headers=self._headers(),
            context=context,
        )
        rows = require_list(payload, "data", context=context)
        total = require_int(payload, "total", context=context)
        return IssuerCandidatePage(
            items=[self._candidate(row, context=context) for row in rows],
            page=page,
            size=size,
            total=total,
        )

    def get_issuer(self, external_ref: str) -> IssuerCandidate:
        data = self._details(external_ref, context="szse get_issuer")
        return self._candidate(data, context="szse get_issuer")

    def list_files(self, external_ref: str) -> list[RemoteFile]:
        context = "szse list_files"
        data = self._details(external_ref, context=context)
        files: list[RemoteFile] = []
        for section, fixed_doc_type in _ATTACHMENTS:
            rows = _optional_list(data, section, context=context)
            for row in rows:
                if not isinstance(row, Mapping):
                    raise upstream(context, f"field '{section}[]' is not an object")
                title = require_text(row, "fileName", context=context)
                file_path = require_text(row, "filePath", context=context)
                doc_type = fixed_doc_type or doc_type_from_title(title)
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
        return get_bytes(self.client, f.url, headers=self._headers(), context="szse download")

    # -- internals ------------------------------------------------------------------

    def _headers(self) -> dict[str, str]:
        return {
            "Referer": SZSE_REFERER,
            "X-Requested-With": SZSE_REQUESTED_WITH,
            "Accept": "application/json, text/plain, */*",
        }

    def _details(self, external_ref: str, *, context: str) -> Mapping[str, Any]:
        payload = get_json(
            self.client,
            f"{SZSE_API}/details",
            params={"id": external_ref},
            headers=self._headers(),
            context=context,
        )
        if not isinstance(payload, Mapping) or payload.get("data") in (None, {}, []):
            raise NexusError("ISSUER_NOT_FOUND", f"szse: no audit project with id {external_ref!r}")
        data = payload["data"]
        if not isinstance(data, Mapping):
            raise upstream(context, "field 'data' is not an object")
        return data

    def _candidate(self, row: Any, *, context: str) -> IssuerCandidate:
        if not isinstance(row, Mapping):
            raise upstream(context, "field 'data' is not an object")
        board = map_board(require_text(row, "jbzl", context=context), mapping=BOARDS, context=context)
        return IssuerCandidate(
            exchange=Exchange("szse"),
            external_ref=require_text(row, "prjid", context=context),
            name=require_text(row, "cmpnm", context=context),
            board=Board(board),
            audit_status=require_text(row, "auditst", context=context),
            sponsor=optional_text(row, "sponsor"),
            accepted_on=optional_date(row, "slrq", context=context),
            updated_on=require_date(row, "gxrq", context=context),
        )


def _optional_list(data: Mapping[str, Any], key: str, *, context: str) -> list[Any]:
    """Attachment sections are optional (a project may have no replies yet); present ones must be lists."""
    value = data.get(key)
    if value is None or value == []:
        return []
    if not isinstance(value, list):
        raise upstream(context, f"field '{key}' is not a list")
    return value


def _static_url(file_path: str) -> str:
    path = file_path.strip()
    if not path.startswith("/"):
        path = f"/{path}"
    return f"{SZSE_STATIC}{path}"
