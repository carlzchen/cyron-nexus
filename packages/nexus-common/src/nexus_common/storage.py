"""MinIO object storage (architecture.md 4.8). Worker-owned (task common-storage)."""

from __future__ import annotations

import uuid
from datetime import timedelta

DOCS_PUBLIC = "docs-public"
PAGE_IMAGES = "page-images"


def private_bucket(org_id: uuid.UUID) -> str:
    return f"private-{org_id}"


def exports_bucket(org_id: uuid.UUID) -> str:
    return f"exports-{org_id}"


def public_doc_key(source: str, sha256: str, ext: str) -> str:
    return f"{source}/{sha256[:2]}/{sha256}.{ext.lstrip('.')}"


def page_image_location(
    document_org_id: uuid.UUID | None, document_id: uuid.UUID, page_no: int
) -> tuple[str, str]:
    """(bucket, key) for a page image: public docs -> page-images/<doc>/<n>.png; private docs ->
    private-<org>/page-images/<doc>/<n>.png (review S10)."""
    if document_org_id is None:
        return PAGE_IMAGES, f"{document_id}/{page_no}.png"
    return private_bucket(document_org_id), f"page-images/{document_id}/{page_no}.png"


def put_object(bucket: str, key: str, data: bytes, content_type: str, sha256: str | None = None) -> None:
    """Create bucket if missing (private-* with SSE), upload, verify sha256 when given (mismatch -> ValueError)."""
    raise NotImplementedError("task common-storage")


def get_object(bucket: str, key: str) -> bytes:
    raise NotImplementedError("task common-storage")


def exists(bucket: str, key: str) -> bool:
    raise NotImplementedError("task common-storage")


def presigned_get(bucket: str, key: str, ttl: timedelta = timedelta(minutes=10)) -> str:
    """Private buckets: ttl is capped at 60 s regardless of the argument (review S10). Callers write audit_logs."""
    raise NotImplementedError("task common-storage")
