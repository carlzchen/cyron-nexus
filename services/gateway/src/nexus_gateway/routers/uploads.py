"""Private document uploads (contracts/openapi.yaml tags: uploads).

The gateway validates size/type, writes the bytes to the ``private-<org_id>`` bucket with SSE-S3, then asks
the vault service to register the batch. Plaintext never leaves the object store and the gateway never touches
bank account secrets.
"""

from __future__ import annotations

import hashlib
import uuid
from typing import Annotated, Any, Literal, cast

from fastapi import APIRouter, Depends, Request
from loguru import logger
from sqlalchemy import select

from nexus_common import storage
from nexus_common.auth import Principal
from nexus_common.config import get_settings
from nexus_common.db import session_scope
from nexus_common.errors import NexusError
from nexus_common.models import Document, UploadBatch
from nexus_common.upload_status import effective_upload_status
from nexus_contracts.generated.api import (
    DocType,
    ParseStatus,
    UploadBatchPage,
    UploadBatchStatus,
    UploadedFile,
)
from nexus_contracts.generated.api import UploadBatch as UploadBatchOut
from nexus_gateway.deps import (
    RequestIdJSONResponse,
    gateway_principal,
    require_project_member,
    validate_request_id,
)
from nexus_gateway.middleware import (
    call_internal,
    load_project_checked,
    parse_multipart,
    rate_limit,
    safe_filename,
    write_audit,
)

router = APIRouter(
    tags=["uploads"],
    dependencies=[Depends(validate_request_id), Depends(rate_limit())],
)

UPLOAD_DOC_TYPES = frozenset({"bank_statement", "contract", "visit_record", "confirmation", "other"})
UploadStatusName = Literal["open", "processing", "imported", "failed"]
DocTypeName = Literal[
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
ParseStatusName = Literal["pending", "parsing", "parsed", "partial", "failed"]
_ALLOWED_SUFFIXES = {
    ".xlsx": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    ".csv": "text/csv",
    ".pdf": "application/pdf",
    ".docx": "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".png": "image/png",
}
UploadDocType = Literal["bank_statement", "contract", "visit_record", "confirmation", "other"]


def _mime(filename: str, _declared: str | None) -> str:
    suffix = "." + filename.rsplit(".", 1)[-1].lower() if "." in filename else ""
    expected = _ALLOWED_SUFFIXES.get(suffix)
    if expected is None:
        raise NexusError("UNSUPPORTED_FILE_TYPE", f"unsupported file type: {suffix or filename}")
    return expected


def _remove_objects(bucket: str, keys: list[str]) -> None:
    for key in keys:
        try:
            storage._client().remove_object(bucket, key)
        except Exception as exc:  # pragma: no cover - cleanup is best effort
            logger.warning("failed to clean up {} after vault error: {}", key, type(exc).__name__)


def _status(value: str) -> UploadBatchStatus:
    return UploadBatchStatus(root=cast(UploadStatusName, value))


def _file_model(document: Document) -> UploadedFile:
    return UploadedFile(
        document_id=document.id,
        title=document.title,
        doc_type=DocType(root=cast(DocTypeName, document.doc_type)),
        sha256=document.sha256,
        mime_type=document.mime_type,
        page_count=document.page_count,
        retention_until=document.retention_until,
        is_synthetic=bool(document.is_synthetic),
        parse_status=ParseStatus(root=cast(ParseStatusName, document.parse_status)),
    )


def _batch_model(session: Any, batch: UploadBatch) -> UploadBatchOut:
    documents = list(
        session.execute(
            select(Document)
            .where(Document.upload_batch_id == batch.id, Document.is_deleted == 0)
            .order_by(Document.created_at, Document.id)
        )
        .scalars()
        .all()
    )
    return UploadBatchOut(
        id=batch.id,
        project_id=batch.project_id,
        status=_status(effective_upload_status(session, batch)),
        note=batch.note,
        file_count=int(batch.file_count),
        files=[_file_model(document) for document in documents],
        created_at=batch.created_at,
    )


def _result_batch_id(result: Any, fallback: uuid.UUID) -> uuid.UUID:
    if isinstance(result, dict) and result.get("batch_id"):
        try:
            return uuid.UUID(str(result["batch_id"]))
        except ValueError:
            return fallback
    return fallback


def _batch_from_result(result: dict[str, Any], project_id: uuid.UUID, batch_id: uuid.UUID) -> UploadBatchOut:
    files = [
        UploadedFile(
            document_id=uuid.UUID(str(item["document_id"])),
            title=str(item["title"]),
            doc_type=DocType(root=cast(DocTypeName, item.get("doc_type") or "other")),
            sha256=str(item["sha256"]),
            mime_type=item.get("mime_type"),
            page_count=item.get("page_count"),
            retention_until=item.get("retention_until"),
            is_synthetic=False,
            parse_status=ParseStatus(root=cast(ParseStatusName, item.get("parse_status") or "pending")),
        )
        for item in result.get("files", [])
    ]
    from datetime import UTC, datetime

    return UploadBatchOut(
        id=batch_id,
        project_id=project_id,
        status=_status("open"),
        note=None,
        file_count=len(files),
        files=files,
        created_at=datetime.now(UTC),
    )


@router.get(
    "/projects/{project_id}/uploads",
    response_model=UploadBatchPage,
    response_class=RequestIdJSONResponse,
    operation_id="listUploadBatches",
)
def list_upload_batches(
    project_id: uuid.UUID,
    current: Annotated[Principal, Depends(gateway_principal)],
) -> UploadBatchPage:
    project = load_project_checked(project_id, current, "read")
    require_project_member(project, current)
    with session_scope(current.org_id) as session:
        batches = list(
            session.execute(
                select(UploadBatch)
                .where(
                    UploadBatch.project_id == project.id,
                    UploadBatch.org_id == current.org_id,
                    UploadBatch.is_deleted == 0,
                )
                .order_by(UploadBatch.created_at.desc(), UploadBatch.id)
            )
            .scalars()
            .all()
        )
        items = [_batch_model(session, batch) for batch in batches]
    return UploadBatchPage(items=items, page=1, size=len(items) or 20, total=len(items))


@router.post(
    "/projects/{project_id}/uploads",
    response_model=UploadBatchOut,
    status_code=202,
    response_class=RequestIdJSONResponse,
    operation_id="uploadPrivateDocuments",
    openapi_extra={
        "requestBody": {
            "required": True,
            "content": {
                "multipart/form-data": {"schema": {"$ref": "#/components/schemas/UploadBatchCreate"}}
            },
        }
    },
)
async def upload_private_documents(
    project_id: uuid.UUID,
    request: Request,
    current: Annotated[Principal, Depends(gateway_principal)],
) -> UploadBatchOut:
    fields, parts = parse_multipart(await request.body(), request.headers.get("content-type", ""))
    doc_type = fields.get("doc_type", "")
    if doc_type not in UPLOAD_DOC_TYPES:
        raise NexusError("VALIDATION_ERROR", "doc_type is required and must be a supported value")
    uploads = [part for part in parts if part.filename is not None]
    if not uploads:
        raise NexusError("VALIDATION_ERROR", "at least one file is required")

    project = load_project_checked(project_id, current, "run")
    require_project_member(project, current)
    settings = get_settings()
    if len(uploads) > settings.upload_max_files:
        raise NexusError("VALIDATION_ERROR", f"at most {settings.upload_max_files} files per batch")
    note = fields.get("note") or None
    is_synthetic = (fields.get("is_synthetic") or "false").lower() in {"1", "true", "yes"}

    batch_id = uuid.uuid4()
    bucket = storage.private_bucket(current.org_id)
    prepared: list[dict[str, Any]] = []
    keys: list[str] = []
    # Validate every file before writing anything: a 413 must leave no object behind (AC3).
    for upload in uploads:
        filename = safe_filename(upload.filename or "upload")
        mime_type = _mime(filename, upload.content_type)
        data = upload.data
        if len(data) > settings.private_max_upload_bytes:
            _remove_objects(bucket, keys)
            raise NexusError(
                "FILE_TOO_LARGE",
                f"{filename} exceeds the {settings.private_max_upload_bytes} byte limit",
            )
        digest = hashlib.sha256(data).hexdigest()
        key = f"uploads/{batch_id}/{uuid.uuid4()}/{filename}"
        storage.put_object(bucket, key, data, mime_type, sha256=digest)
        keys.append(key)
        prepared.append(
            {
                "title": filename,
                "object_key": key,
                "sha256": digest,
                "mime_type": mime_type,
                "doc_type": doc_type,
                "size_bytes": len(data),
                "is_synthetic": is_synthetic,
            }
        )

    try:
        result = call_internal(
            current,
            "vault",
            "POST",
            "/internal/vault/uploads",
            payload={
                "project_id": str(project.id),
                "note": note,
                "files": prepared,
            },
        )
    except NexusError:
        _remove_objects(bucket, keys)
        raise

    write_audit(
        current,
        "upload.create",
        "upload_batch",
        _result_batch_id(result, batch_id),
        project_id=str(project.id),
        file_count=len(prepared),
        doc_type=doc_type,
    )
    returned_id = _result_batch_id(result, batch_id)
    with session_scope(current.org_id) as session:
        batch = session.get(UploadBatch, returned_id)
        if batch is not None:
            return _batch_model(session, batch)
    return _batch_from_result(result if isinstance(result, dict) else {}, project.id, returned_id)


@router.get(
    "/projects/{project_id}/uploads/{batch_id}",
    response_model=UploadBatchOut,
    response_class=RequestIdJSONResponse,
    operation_id="getUploadBatch",
)
def get_upload_batch(
    project_id: uuid.UUID,
    batch_id: uuid.UUID,
    current: Annotated[Principal, Depends(gateway_principal)],
) -> UploadBatchOut:
    project = load_project_checked(project_id, current, "read")
    require_project_member(project, current)
    with session_scope(current.org_id) as session:
        batch = session.execute(
            select(UploadBatch).where(
                UploadBatch.id == batch_id,
                UploadBatch.project_id == project.id,
                UploadBatch.org_id == current.org_id,
                UploadBatch.is_deleted == 0,
            )
        ).scalar_one_or_none()
        if batch is None:
            raise NexusError("UPLOAD_NOT_FOUND", "upload batch not found")
        return _batch_model(session, batch)


__all__ = ["_mime", "router", "safe_filename"]
