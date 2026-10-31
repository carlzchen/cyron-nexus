"""Collector protocol and shared adapter plumbing (plan.md T09).

Adapters only talk to an injected ``httpx.Client``; they never touch the database
(architecture.md section 2). Every upstream failure that is not retryable becomes
``NexusError("UPSTREAM_UNAVAILABLE")`` with the offending field named in ``detail``;
timeouts, connection errors, 429 and 5xx become ``TransientError`` so the Celery
task can retry them (contracts/tasks.yaml).
"""

from __future__ import annotations

import datetime as dt
import re
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any, Literal, Protocol

import httpx

from nexus_common.errors import NexusError, TransientError
from nexus_contracts.generated.internal import IssuerCandidate, IssuerCandidatePage

BoardName = Literal["star", "main", "chinext", "bse", "hk_main"]

PROSPECTUS_FILING = "prospectus_filing"
PROSPECTUS_HEARING = "prospectus_hearing"
PROSPECTUS_REGISTRATION = "prospectus_registration"
INQUIRY_LETTER = "inquiry_letter"
INQUIRY_RESPONSE = "inquiry_response"
OTHER = "other"

# Nothing in the contract fixes the order of a collected file list, but
# contracts/openapi.yaml#/components/schemas/ProjectDocument says documents are sorted by
# doc_type, inquiry_round, published_at. Keep the adapter output consistent with that.
_DOC_TYPE_ORDER: dict[str, int] = {
    PROSPECTUS_FILING: 0,
    PROSPECTUS_HEARING: 1,
    PROSPECTUS_REGISTRATION: 2,
    INQUIRY_LETTER: 3,
    INQUIRY_RESPONSE: 4,
    OTHER: 9,
}

# Round-less inquiry documents (e.g. 审核中心意见落实函) sort after every numbered round.
_NO_ROUND = 99


@dataclass(frozen=True, slots=True)
class RemoteFile:
    """One downloadable exchange document; maps to a ``documents`` / ``project_documents`` row."""

    title: str
    url: str
    doc_type: str  # contracts/openapi.yaml#/components/schemas/DocType
    published_at: dt.date | None = None
    inquiry_round: int | None = None


class Collector(Protocol):
    """Unified exchange collector (plan.md T09). Only sse and szse exist in M1."""

    exchange: str

    def search(self, q: str, page: int, size: int) -> IssuerCandidatePage: ...

    def get_issuer(self, external_ref: str) -> IssuerCandidate: ...

    def list_files(self, external_ref: str) -> list[RemoteFile]: ...

    def download(self, f: RemoteFile) -> bytes: ...


# --------------------------------------------------------------------------------------
# HTTP
# --------------------------------------------------------------------------------------


def send(
    client: httpx.Client,
    url: str,
    *,
    params: dict[str, str] | None = None,
    headers: Mapping[str, str],
    context: str,
) -> httpx.Response:
    """GET ``url`` and translate transport / status failures into Nexus errors."""
    try:
        response = client.get(url, params=params, headers=dict(headers))
        response.raise_for_status()
    except httpx.HTTPStatusError as exc:
        status = exc.response.status_code
        if status == 429 or status >= 500:
            raise TransientError(f"{context}: HTTP {status}") from exc
        raise upstream(context, f"HTTP {status}") from exc
    except httpx.HTTPError as exc:
        raise TransientError(f"{context}: {type(exc).__name__}: {exc}") from exc
    return response


def get_json(
    client: httpx.Client,
    url: str,
    *,
    params: dict[str, str] | None = None,
    headers: Mapping[str, str],
    context: str,
) -> Any:
    response = send(client, url, params=params, headers=headers, context=context)
    try:
        return response.json()
    except ValueError as exc:
        raise upstream(context, "response body is not valid JSON") from exc


def get_bytes(
    client: httpx.Client,
    url: str,
    *,
    headers: Mapping[str, str],
    context: str,
) -> bytes:
    return send(client, url, headers=headers, context=context).content


# --------------------------------------------------------------------------------------
# Response validation
# --------------------------------------------------------------------------------------


def upstream(context: str, detail: str) -> NexusError:
    return NexusError("UPSTREAM_UNAVAILABLE", f"{context}: {detail}")


def require_field(obj: Any, key: str, *, context: str) -> Any:
    if not isinstance(obj, Mapping) or obj.get(key) in (None, ""):
        raise upstream(context, f"response is missing field '{key}'")
    return obj[key]


def require_text(obj: Any, key: str, *, context: str) -> str:
    value = require_field(obj, key, context=context)
    if not isinstance(value, str) or not value.strip():
        raise upstream(context, f"field '{key}' is not a non-empty string")
    return value.strip()


def optional_text(obj: Mapping[str, Any], key: str) -> str | None:
    value = obj.get(key)
    if value is None or value == "":
        return None
    return str(value).strip() or None


def require_list(obj: Any, key: str, *, context: str) -> list[Any]:
    value = require_field(obj, key, context=context)
    if not isinstance(value, list):
        raise upstream(context, f"field '{key}' is not a list")
    return value


def require_int(obj: Any, key: str, *, context: str) -> int:
    value = require_field(obj, key, context=context)
    if isinstance(value, bool):
        raise upstream(context, f"field '{key}' is not an integer")
    if isinstance(value, int):
        return value
    if isinstance(value, str) and value.strip().isdigit():
        return int(value.strip())
    raise upstream(context, f"field '{key}' is not an integer")


_DATE_FORMATS = ("%Y-%m-%d", "%Y/%m/%d", "%Y%m%d", "%Y-%m-%d %H:%M:%S", "%Y-%m-%dT%H:%M:%S")


def parse_date(value: Any, *, field: str, context: str) -> dt.date:
    if isinstance(value, dt.datetime):
        return value.date()
    if isinstance(value, dt.date):
        return value
    if isinstance(value, str):
        text = value.strip()
        for fmt in _DATE_FORMATS:
            try:
                return dt.datetime.strptime(text, fmt).date()
            except ValueError:
                continue
    raise upstream(context, f"field '{field}' is not a valid date: {value!r}")


def require_date(obj: Any, key: str, *, context: str) -> dt.date:
    return parse_date(require_field(obj, key, context=context), field=key, context=context)


def optional_date(obj: Mapping[str, Any], key: str, *, context: str) -> dt.date | None:
    value = obj.get(key)
    if value is None or value == "":
        return None
    return parse_date(value, field=key, context=context)


def map_board(raw: str, *, mapping: Mapping[str, BoardName], context: str) -> BoardName:
    key = raw.strip()
    if key in mapping:
        return mapping[key]
    lowered = key.lower()
    for source, board in mapping.items():
        if source.lower() == lowered:
            return board
    raise upstream(context, f"field 'board' has unsupported value {raw!r}")


# --------------------------------------------------------------------------------------
# Document classification
# --------------------------------------------------------------------------------------

# Ordered: the first keyword found wins. 问询回复 must be checked before 问询函.
_TITLE_DOC_TYPES: tuple[tuple[str, str], ...] = (
    ("注册稿", PROSPECTUS_REGISTRATION),
    ("上会稿", PROSPECTUS_HEARING),
    ("申报稿", PROSPECTUS_FILING),
    ("招股说明书", PROSPECTUS_FILING),
    ("公开发行说明书", PROSPECTUS_FILING),
    ("招股意向书", PROSPECTUS_FILING),
    ("问询函的回复", INQUIRY_RESPONSE),
    ("问询函回复", INQUIRY_RESPONSE),
    ("问询回复", INQUIRY_RESPONSE),
    ("落实函的回复", INQUIRY_RESPONSE),
    ("审核问询函", INQUIRY_LETTER),
    ("问询函", INQUIRY_LETTER),
    ("落实函", INQUIRY_RESPONSE),
    ("配售结果", "allotment_result"),
    ("公告", "announcement"),
)

INQUIRY_DOC_TYPES = frozenset({INQUIRY_LETTER, INQUIRY_RESPONSE})
_CN_DIGITS = {"一": 1, "二": 2, "三": 3, "四": 4, "五": 5, "六": 6, "七": 7, "八": 8, "九": 9}
_ROUND_RE = re.compile(r"第\s*([一二三四五六七八九十百\d]+)\s*轮")


def doc_type_from_title(title: str) -> str:
    for keyword, doc_type in _TITLE_DOC_TYPES:
        if keyword in title:
            return doc_type
    return OTHER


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


def infer_inquiry_round(title: str) -> int | None:
    """Round number from a document title: 第一轮/二轮/3轮 → 1/2/3.

    首轮 counts as round 1. ``审核中心意见落实函`` carries no number, so its round is
    ``None`` (the contract allows null) and it sorts after every numbered round.
    """
    match = _ROUND_RE.search(title)
    if match:
        return _cn_number(match.group(1))
    if "首轮" in title:
        return 1
    return None


def sort_remote_files(files: list[RemoteFile]) -> list[RemoteFile]:
    """doc_type, then inquiry_round (round-less last), then published_at, then title."""
    return sorted(
        files,
        key=lambda f: (
            _DOC_TYPE_ORDER.get(f.doc_type, _DOC_TYPE_ORDER[OTHER]),
            _NO_ROUND if f.inquiry_round is None else f.inquiry_round,
            f.published_at or dt.date.min,
            f.title,
        ),
    )
