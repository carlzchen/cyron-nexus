"""深交所（创业板、主板）采集器。

接口照 spec 10.1 与最终审查录制的真实响应（``tests/fixtures/szse/real_*.json``）：
项目列表 ``/api/ras/projectrends/query?bizType=1``（搜索参数 ``keywords``、分页从 0 开始）、
详情 ``details?id=``、下载 ``reportdocs.static.szse.cn`` + ``dfpth``；所有请求带 Referer
与 X-Requested-With。``enquiryResponseAttachment`` 是问询回复，其余 ``*Attachment`` 分组按标题
分类。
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
    INQUIRY_RESPONSE,
    BoardName,
    RemoteFile,
    doc_type_from_title,
    get_bytes,
    get_json,
    infer_inquiry_round,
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
    "16": "chinext",
    "12": "main",
}

#: (详情响应内的附件字段, 该字段固定的 doc_type)；``None`` 表示按标题分类。
_ATTACHMENTS: tuple[tuple[str, str | None], ...] = (
    ("disclosureMaterials", None),
    ("enquiryResponseAttachment", INQUIRY_RESPONSE),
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
                "keywords": q,
                "pageIndex": str(page - 1),
                "pageSize": str(size),
            },
            headers=self._headers(),
            context=context,
        )
        rows = require_list(payload, "data", context=context)
        total = require_int(payload, "totalSize", context=context)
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
            files.extend(self._section_files(data, section, fixed_doc_type, context=context))
        # Any other *Attachment section (meeting conclusion, termination notice, ...) is
        # classified from its title.
        for section in data:
            if not isinstance(section, str):
                continue
            if section == "enquiryResponseAttachment" or not section.endswith("Attachment"):
                continue
            files.extend(self._section_files(data, section, None, context=context))
        # Duplicate versions (same document, different dates) are intentionally kept.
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

    def _section_files(
        self,
        data: Mapping[str, Any],
        section: str,
        fixed_doc_type: str | None,
        *,
        context: str,
    ) -> list[RemoteFile]:
        files: list[RemoteFile] = []
        for row in _optional_list(data, section, context=context):
            if not isinstance(row, Mapping):
                raise upstream(context, f"field '{section}[]' is not an object")
            title = _title(row, context=context)
            file_path = require_text(row, "dfpth", context=context)
            doc_type = fixed_doc_type or doc_type_from_title(title)
            inquiry_round = infer_inquiry_round(title) if doc_type in INQUIRY_DOC_TYPES else None
            files.append(
                RemoteFile(
                    title=title,
                    url=_static_url(file_path),
                    doc_type=doc_type,
                    published_at=optional_date(row, "ddt", context=context),
                    inquiry_round=inquiry_round,
                )
            )
        return files

    def _candidate(self, row: Any, *, context: str) -> IssuerCandidate:
        if not isinstance(row, Mapping):
            raise upstream(context, "field 'data' is not an object")
        board_code = require_text(row, "boardCode", context=context)
        if board_code not in BOARDS:
            raise upstream(context, f"field 'boardCode' has unsupported value {board_code!r}")
        return IssuerCandidate(
            exchange=Exchange("szse"),
            external_ref=str(require_int(row, "prjid", context=context)),
            name=require_text(row, "cmpnm", context=context),
            board=Board(BOARDS[board_code]),
            audit_status=require_text(row, "prjst", context=context),
            sponsor=optional_text(row, "sprinst"),
            accepted_on=optional_date(row, "acptdt", context=context),
            updated_on=require_date(row, "updtdt", context=context),
        )


def _title(row: Mapping[str, Any], *, context: str) -> str:
    """``dfnm`` is the display name (usually ``....pdf``); fall back to ``dftitle`` when absent."""
    title = optional_text(row, "dfnm") or require_text(row, "dftitle", context=context)
    return title[:-4] if title.lower().endswith(".pdf") else title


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
