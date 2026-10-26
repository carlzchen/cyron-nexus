"""Private object access for the vault service (bucket ``private-<org_id>``).

The gateway writes the uploaded bytes; vault only reads/verifies them and (for retention) deletes
them. Keeping the MinIO calls in this module gives the rest of the service a narrow, mockable
boundary (tests replace these functions instead of starting a container).
"""

from __future__ import annotations

import io
import uuid

from minio import Minio
from minio.error import S3Error

from nexus_common.config import get_settings
from nexus_common.storage import private_bucket

_MISSING = frozenset({"NoSuchKey", "NoSuchObject", "NoSuchBucket"})

_client_cache: tuple[tuple[str, str, bool], Minio] | None = None


def _client() -> Minio:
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


def object_key(org_id: uuid.UUID, key: str) -> str:
    """Strip a redundant ``private-<org_id>/`` prefix from the object key recorded by the gateway."""
    bucket = private_bucket(org_id)
    cleaned = key.lstrip("/")
    if cleaned.startswith(f"{bucket}/"):
        return cleaned[len(bucket) + 1 :]
    return cleaned


def read_object(org_id: uuid.UUID, key: str) -> bytes:
    """Bytes of one private upload; a missing object is an upstream failure, not a silent empty file."""
    response = _client().get_object(private_bucket(org_id), object_key(org_id, key))
    try:
        return response.read()
    finally:
        response.close()
        response.release_conn()


def stat_size(org_id: uuid.UUID, key: str) -> int:
    """Object size in bytes (0 when the object is already gone)."""
    try:
        stat = _client().stat_object(private_bucket(org_id), object_key(org_id, key))
    except S3Error as exc:
        if exc.code in _MISSING:
            return 0
        raise
    return int(stat.size or 0)


def delete_object(org_id: uuid.UUID, key: str) -> None:
    """Physical delete; deleting an already-missing object is success (idempotent purge)."""
    try:
        _client().remove_object(private_bucket(org_id), object_key(org_id, key))
    except S3Error as exc:
        if exc.code in _MISSING:
            return
        raise


def put_object(org_id: uuid.UUID, key: str, data: bytes, content_type: str) -> None:
    """Only used by tests/demo seeding; uploads arrive through the gateway."""
    _client().put_object(
        private_bucket(org_id),
        object_key(org_id, key),
        io.BytesIO(data),
        length=len(data),
        content_type=content_type,
    )


__all__ = ["delete_object", "object_key", "put_object", "read_object", "stat_size"]
