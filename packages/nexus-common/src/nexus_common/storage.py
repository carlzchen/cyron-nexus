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


def put_object(bucket: str, key: str, data: bytes, content_type: str, sha256: str | None = None) -> None:
    """Create bucket if missing (private-* with SSE), upload, verify sha256 when given (mismatch -> ValueError)."""
    raise NotImplementedError("task common-storage")


def get_object(bucket: str, key: str) -> bytes:
    raise NotImplementedError("task common-storage")


def exists(bucket: str, key: str) -> bool:
    raise NotImplementedError("task common-storage")


def presigned_get(bucket: str, key: str, ttl: timedelta = timedelta(minutes=10)) -> str:
    raise NotImplementedError("task common-storage")
