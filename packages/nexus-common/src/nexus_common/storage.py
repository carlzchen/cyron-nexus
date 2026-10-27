"""MinIO object storage (architecture.md 4.8). Worker-owned (task common-storage)."""

from __future__ import annotations

import hashlib
import io
import uuid
from datetime import timedelta

from loguru import logger
from minio import Minio
from minio.error import S3Error
from minio.sse import SseS3

from nexus_common.config import get_settings

DOCS_PUBLIC = "docs-public"
PAGE_IMAGES = "page-images"

PRIVATE_PREFIX = "private-"
PRIVATE_PRESIGN_TTL_CAP = timedelta(seconds=60)

_BUCKET_ALREADY_EXISTS = frozenset({"BucketAlreadyOwnedByYou", "BucketAlreadyExists"})
_MISSING_OBJECT = frozenset({"NoSuchKey", "NoSuchObject", "NoSuchBucket"})

_client_cache: tuple[tuple[str, str, bool], Minio] | None = None


class StorageEncryptionError(RuntimeError):
    """SSE-S3 was refused by the object store (usually: no KMS configured). Fail closed, never store plaintext."""


def _is_private(bucket: str) -> bool:
    return bucket.startswith(PRIVATE_PREFIX)


def _client() -> Minio:
    """Process-level client, rebuilt when the MinIO settings change (tests point them at containers)."""
    global _client_cache
    settings = get_settings()
    cache_key = (settings.minio_endpoint, settings.minio_access_key, settings.minio_secure)
    if _client_cache is None or _client_cache[0] != cache_key:
        _client_cache = (
            cache_key,
            Minio(
                settings.minio_endpoint,
                access_key=settings.minio_access_key,
                secret_key=settings.minio_secret_key.get_secret_value(),
                secure=settings.minio_secure,
            ),
        )
    return _client_cache[1]


def _ensure_bucket(client: Minio, bucket: str) -> None:
    """Create the bucket; a concurrent creator winning the race is success, not an error."""
    try:
        client.make_bucket(bucket)
        logger.debug("created bucket {}", bucket)
    except S3Error as exc:
        if exc.code not in _BUCKET_ALREADY_EXISTS:
            raise
        logger.debug("bucket {} already exists", bucket)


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
    if sha256 is not None:
        actual = hashlib.sha256(data).hexdigest()
        if actual != sha256.lower():
            raise ValueError(
                f"sha256 mismatch for {bucket}/{key}: expected {sha256.lower()}, computed {actual}"
            )
    client = _client()
    _ensure_bucket(client, bucket)
    sse = SseS3() if _is_private(bucket) else None
    try:
        client.put_object(
            bucket,
            key,
            io.BytesIO(data),
            length=len(data),
            content_type=content_type,
            sse=sse,
        )
    except S3Error as exc:
        if sse is not None and _is_encryption_failure(exc):
            raise StorageEncryptionError(
                f"object store refused SSE-S3 for private bucket {bucket!r} ({exc.code}: {exc.message}); "
                "configure KMS on MinIO — private data is never stored unencrypted"
            ) from exc
        raise


def _is_encryption_failure(exc: S3Error) -> bool:
    code = exc.code or ""
    message = exc.message or ""
    if "ServerSideEncryption" in code or "KMS" in code.upper():
        return True
    text = f"{code} {message}".lower()
    return "kms" in text or "server side encryption" in text or "encryption" in text


def get_object(bucket: str, key: str) -> bytes:
    response = _client().get_object(bucket, key)
    try:
        return response.read()
    finally:
        response.close()
        response.release_conn()


def get_object_bounded(bucket: str, key: str, max_bytes: int) -> bytes:
    """Read at most max_bytes from object storage, including when metadata is inaccurate."""
    response = _client().get_object(bucket, key)
    try:
        data = response.read(max_bytes + 1)
        if len(data) > max_bytes:
            raise ValueError("object exceeds allowed size")
        return data
    finally:
        response.close()
        response.release_conn()


def exists(bucket: str, key: str) -> bool:
    try:
        _client().stat_object(bucket, key)
    except S3Error as exc:
        if exc.code in _MISSING_OBJECT:
            return False
        raise
    return True


def presigned_get(bucket: str, key: str, ttl: timedelta = timedelta(minutes=10)) -> str:
    """Private buckets: ttl is capped at 60 s regardless of the argument (review S10). Callers write audit_logs."""
    if ttl <= timedelta(0):
        raise ValueError("ttl must be positive")
    if _is_private(bucket):
        ttl = min(ttl, PRIVATE_PRESIGN_TTL_CAP)
    return _presign_client().presigned_get_object(bucket, key, expires=ttl)


_presign_cache: tuple[tuple[str, str, bool], Minio] | None = None


def _presign_client() -> Minio:
    """Client used only for signing URLs handed to browsers (final review: URLs pointed at minio:9000).

    Signing is local (no request is sent); region is fixed so the client never calls the public host.
    """
    global _presign_cache
    settings = get_settings()
    endpoint = settings.minio_public_endpoint or settings.minio_endpoint
    if endpoint == settings.minio_endpoint:
        return _client()
    cache_key = (endpoint, settings.minio_access_key, settings.minio_secure)
    if _presign_cache is None or _presign_cache[0] != cache_key:
        _presign_cache = (
            cache_key,
            Minio(
                endpoint,
                access_key=settings.minio_access_key,
                secret_key=settings.minio_secret_key.get_secret_value(),
                secure=settings.minio_secure,
                region="us-east-1",
            ),
        )
    return _presign_cache[1]
