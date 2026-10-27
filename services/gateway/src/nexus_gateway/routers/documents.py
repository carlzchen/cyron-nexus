"""documents, pages, file. Contract: contracts/openapi.yaml (tags: documents)."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta
from typing import Annotated, Any, Literal, cast

from fastapi import APIRouter, Depends, Path, Query
from sqlalchemy import func, select

from nexus_common import storage
from nexus_common.auth import Principal
from nexus_common.context import trace_id_var
from nexus_common.db import session_scope
from nexus_common.errors import NexusError
from nexus_common.models import AuditLog, Document, ProjectDocument
from nexus_common.models import Page as PageRow
from nexus_contracts.generated.api import (
    DocSource,
    DocType,
    PageStatus,
    ParserName,
    ParseStatus,
    SignedUrl,
    TextSource,
)
from nexus_contracts.generated.api import (
    Page as PageOut,
)
from nexus_contracts.generated.api import (
    ProjectDocument as ProjectDocumentOut,
)
from nexus_gateway.deps import (
    RateLimitState,
    RequestIdJSONResponse,
    gateway_principal,
    is_project_member,
    load_in_project,
    load_project,
    rate_limited,
    rate_limited_response,
    require_project_member,
    validate_request_id,
)

router = APIRouter(tags=["documents"], dependencies=[Depends(validate_request_id)])

#: Public prospectuses are shareable; private uploads are capped both here and in storage.presigned_get.
PUBLIC_FILE_TTL = timedelta(minutes=10)
PRIVATE_FILE_TTL = timedelta(seconds=60)
PAGE_IMAGE_TTL = timedelta(minutes=10)

_DocSource = Literal["sse", "szse", "bse", "hkex", "upload"]
_DocType = Literal[
    "prospectus_filing",
    "prospectus_hearing",
    "prospectus_registration",
    "prospectus_hk",
    "phip",
    "inquiry_letter",
    "inquiry_response",
    "allotment_result",
    "announcement",
    "bank_statement",
    "contract",
    "visit_record",
    "confirmation",
    "other",
]
_ParseStatus = Literal["pending", "parsing", "parsed", "partial", "failed"]
_PageStatus = Literal["ok", "low_confidence", "needs_manual"]
_TextSource = Literal["text_layer", "ocr", "none"]
_ParserName = Literal["mineru", "docling", "pymupdf", "none"]


def _document_bucket(document: Document) -> str:
    """Source-file bucket: public documents are shared, uploads live in ``private-<org>``."""
    if document.org_id is None:
        return storage.DOCS_PUBLIC
    return storage.private_bucket(document.org_id)


def _is_private(document: Document) -> bool:
    return document.org_id is not None


def _presign(bucket: str, key: str, ttl: timedelta) -> str:
    return storage.presigned_get(bucket, key, ttl=ttl)


def _expires_at(ttl: timedelta) -> datetime:
    return datetime.now(UTC) + ttl


def _audit_presign(
    principal: Principal,
    document: Document,
    *,
    action: str,
    ttl: timedelta,
    page: int | None = None,
) -> None:
    """Every private presigned URL is auditable (architecture.md 4.8 / US-22)."""
    actor = principal.actor or f"user:{principal.user_id or principal.org_id}"
    detail: dict[str, Any] = {
        "document_id": str(document.id),
        "ttl_seconds": int(ttl.total_seconds()),
    }
    if page is not None:
        detail["page"] = page
    with session_scope(principal.org_id) as session:
        session.add(
            AuditLog(
                actor=actor,
                action=action,
                target_type="document",
                target_id=str(document.id),
                result="ok",
                detail=detail,
                org_id=principal.org_id,
                trace_id=trace_id_var.get() or None,
                created_by=actor,
            )
        )


def _project_document(
    document: Document, link: ProjectDocument, pages_needing_attention: int
) -> ProjectDocumentOut:
    return ProjectDocumentOut(
        id=document.id,
        source=DocSource(root=cast(_DocSource, document.source)),
        doc_type=DocType(root=cast(_DocType, document.doc_type)),
        title=document.title,
        published_at=document.published_at,
        inquiry_round=link.inquiry_round,
        page_count=document.page_count,
        parse_status=ParseStatus(root=cast(_ParseStatus, document.parse_status)),
        is_synthetic=bool(document.is_synthetic),
        sha256=document.sha256,
        pages_needing_attention=pages_needing_attention,
    )


def _page_out(document: Document, page: PageRow, principal: Principal) -> PageOut:
    image_url: str | None = None
    if page.image_object_key:
        private = _is_private(document)
        ttl = PRIVATE_FILE_TTL if private else PAGE_IMAGE_TTL
        bucket, key = storage.page_image_location(document.org_id, document.id, page.page_no)
        image_url = _presign(bucket, key, ttl)
        if private:
            _audit_presign(
                principal,
                document,
                action="document.page_image.presign",
                ttl=ttl,
                page=page.page_no,
            )
    return PageOut(
        document_id=page.document_id,
        page_no=page.page_no,
        printed_page_no=page.printed_page_no,
        text=page.text_,
        text_source=TextSource(root=cast(_TextSource, page.text_source)),
        parser=ParserName(root=cast(_ParserName, page.parser)),
        ocr_engine=page.ocr_engine,
        ocr_confidence=str(page.ocr_confidence) if page.ocr_confidence is not None else None,
        status=PageStatus(root=cast(_PageStatus, page.status)),
        image_url=image_url,
    )


def _page_row(session: Any, document_id: uuid.UUID, page_no: int) -> PageRow:
    page = session.execute(
        select(PageRow).where(
            PageRow.document_id == document_id,
            PageRow.page_no == page_no,
            PageRow.is_deleted == 0,
        )
    ).scalar_one_or_none()
    if page is None:
        raise NexusError("PAGE_NOT_FOUND", f"page {page_no} not found")
    return page


@router.get(
    "/projects/{project_id}/documents",
    response_model=list[ProjectDocumentOut],
    response_class=RequestIdJSONResponse,
    operation_id="listProjectDocuments",
)
def list_project_documents(
    project_id: uuid.UUID,
    current: Annotated[Principal, Depends(gateway_principal)],
    limit: Annotated[RateLimitState, Depends(rate_limited(enforce=False))],
) -> list[ProjectDocumentOut] | RequestIdJSONResponse:
    if limit.retry_after is not None:
        return rate_limited_response(limit.retry_after)
    project = load_project(project_id, current, "read")
    with session_scope(project.org_id) as session:
        rows = session.execute(
            select(Document, ProjectDocument)
            .join(ProjectDocument, ProjectDocument.document_id == Document.id)
            .where(
                ProjectDocument.project_id == project.id,
                ProjectDocument.is_deleted == 0,
                Document.is_deleted == 0,
            )
            .order_by(
                Document.doc_type,
                ProjectDocument.inquiry_round,
                Document.published_at,
                Document.id,
            )
        ).all()
        if not is_project_member(project, current):
            rows = [row for row in rows if not _is_private(row[0])]
        document_ids = [document.id for document, _ in rows]
        attention: dict[uuid.UUID, int] = {}
        if document_ids:
            attention = {
                document_id: int(count)
                for document_id, count in session.execute(
                    select(PageRow.document_id, func.count())
                    .where(
                        PageRow.document_id.in_(document_ids),
                        PageRow.is_deleted == 0,
                        PageRow.status != "ok",
                    )
                    .group_by(PageRow.document_id)
                ).all()
            }
        return [_project_document(document, link, attention.get(document.id, 0)) for document, link in rows]


@router.get(
    "/projects/{project_id}/documents/{document_id}/pages/{page_no}",
    response_model=PageOut,
    response_class=RequestIdJSONResponse,
    operation_id="getPage",
)
def get_page(
    project_id: uuid.UUID,
    document_id: uuid.UUID,
    page_no: Annotated[int, Path(ge=1)],
    current: Annotated[Principal, Depends(gateway_principal)],
    limit: Annotated[RateLimitState, Depends(rate_limited(enforce=False))],
) -> PageOut | RequestIdJSONResponse:
    if limit.retry_after is not None:
        return rate_limited_response(limit.retry_after)
    project = load_project(project_id, current, "read")
    document = load_in_project(project, "document", document_id)
    if _is_private(document):
        require_project_member(project, current)
    with session_scope(project.org_id) as session:
        page = _page_row(session, document.id, page_no)
        return _page_out(document, page, current)


@router.get(
    "/projects/{project_id}/documents/{document_id}/file",
    response_model=SignedUrl,
    response_class=RequestIdJSONResponse,
    operation_id="getDocumentFile",
)
def get_document_file(
    project_id: uuid.UUID,
    document_id: uuid.UUID,
    current: Annotated[Principal, Depends(gateway_principal)],
    limit: Annotated[RateLimitState, Depends(rate_limited(enforce=False))],
    page: Annotated[int | None, Query(ge=1)] = None,
) -> SignedUrl | RequestIdJSONResponse:
    if limit.retry_after is not None:
        return rate_limited_response(limit.retry_after)
    project = load_project(project_id, current, "read")
    document = load_in_project(project, "document", document_id)
    if _is_private(document):
        require_project_member(project, current)
    if page is not None:
        with session_scope(project.org_id) as session:
            _page_row(session, document.id, page)

    private = _is_private(document)
    ttl = PRIVATE_FILE_TTL if private else PUBLIC_FILE_TTL
    url = _presign(_document_bucket(document), document.object_key, ttl)
    if page is not None:
        url = f"{url}#page={page}"
    if private:
        _audit_presign(
            current,
            document,
            action="document.file.presign",
            ttl=ttl,
            page=page,
        )
    return SignedUrl(url=url, expires_at=_expires_at(ttl))


__all__ = ["router"]
