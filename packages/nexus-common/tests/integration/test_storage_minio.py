"""MinIO integration tests for nexus_common.storage (task T04 AC3, AC4 and the bucket/SSE edge cases).

The container is started on a random port by testcontainers and the `NEXUS_MINIO_*` settings are
pointed at it, so the test is safe to run next to other workers' `make ci`.

The image is overridable via `NEXUS_TEST_MINIO_IMAGE` because the image testcontainers.minio
defaults to (minio/minio) is no longer published on Docker Hub.
"""

from __future__ import annotations

import base64
import hashlib
import os
import uuid
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from urllib.parse import parse_qs, urlparse

import httpx
import pytest
from minio import Minio

from nexus_common import storage
from nexus_common.config import get_settings

MINIO_IMAGE = os.environ.get("NEXUS_TEST_MINIO_IMAGE", "pgsty/minio:latest")
KMS_KEY_NAME = "nexus-test"
KMS_SECRET = base64.b64encode(b"0123456789abcdef0123456789abcdef").decode()


def _env_for(cfg: dict[str, str]) -> dict[str, str]:
    return {
        "NEXUS_MINIO_ENDPOINT": cfg["endpoint"],
        "NEXUS_MINIO_ACCESS_KEY": cfg["access_key"],
        "NEXUS_MINIO_SECRET_KEY": cfg["secret_key"],
        "NEXUS_MINIO_SECURE": "false",
    }


@pytest.fixture(scope="module")
def minio_config() -> Iterator[dict[str, str]]:
    """MinIO with a static KMS key, so SSE-S3 for private buckets can be exercised."""
    from testcontainers.community.minio import MinioContainer

    with MinioContainer(
        image=MINIO_IMAGE, env={"MINIO_KMS_SECRET_KEY": f"{KMS_KEY_NAME}:{KMS_SECRET}"}
    ) as container:
        yield container.get_config()


@pytest.fixture(scope="module")
def minio_config_without_kms() -> Iterator[dict[str, str]]:
    """MinIO with no KMS configured: private uploads must fail closed instead of storing plaintext."""
    from testcontainers.community.minio import MinioContainer

    with MinioContainer(image=MINIO_IMAGE) as container:
        yield container.get_config()


@pytest.fixture
def minio(minio_config: dict[str, str], monkeypatch: pytest.MonkeyPatch) -> Iterator[dict[str, str]]:
    for name, value in _env_for(minio_config).items():
        monkeypatch.setenv(name, value)
    get_settings.cache_clear()
    yield minio_config
    get_settings.cache_clear()


@pytest.fixture
def minio_without_kms(
    minio_config_without_kms: dict[str, str], monkeypatch: pytest.MonkeyPatch
) -> Iterator[dict[str, str]]:
    for name, value in _env_for(minio_config_without_kms).items():
        monkeypatch.setenv(name, value)
    get_settings.cache_clear()
    yield minio_config_without_kms
    get_settings.cache_clear()


def raw_client(cfg: dict[str, str]) -> Minio:
    return Minio(cfg["endpoint"], access_key=cfg["access_key"], secret_key=cfg["secret_key"], secure=False)


def presigned_expiry(url: str) -> tuple[int, datetime]:
    """(X-Amz-Expires in seconds, absolute expiry timestamp from the signed URL)."""
    query = parse_qs(urlparse(url).query)
    expires = int(query["X-Amz-Expires"][0])
    signed_at = datetime.strptime(query["X-Amz-Date"][0], "%Y%m%dT%H%M%SZ").replace(tzinfo=UTC)
    return expires, signed_at + timedelta(seconds=expires)


def test_page_image_location_returns_the_bucket_for_public_and_private_documents() -> None:
    """Edge case: public documents live in `page-images`, private ones under `private-<org>`."""
    document_id = uuid.uuid4()
    org_id = uuid.uuid4()

    public_bucket, public_key = storage.page_image_location(None, document_id, 7)
    assert public_bucket == storage.PAGE_IMAGES == "page-images"
    assert public_key == f"{document_id}/7.png"

    private_bucket, private_key = storage.page_image_location(org_id, document_id, 7)
    assert private_bucket == storage.private_bucket(org_id) == f"private-{org_id}"
    assert private_key == f"page-images/{document_id}/7.png"


@pytest.mark.integration
def test_public_object_roundtrip(minio: dict[str, str]) -> None:
    digest = hashlib.sha256(b"prospectus").hexdigest()
    key = storage.public_doc_key("sse", digest, "pdf")
    storage.put_object(storage.DOCS_PUBLIC, key, b"%PDF-1.7 prospectus", "application/pdf")

    assert key == f"sse/{digest[:2]}/{digest}.pdf"
    assert storage.exists(storage.DOCS_PUBLIC, key) is True
    assert storage.get_object(storage.DOCS_PUBLIC, key) == b"%PDF-1.7 prospectus"


@pytest.mark.integration
def test_private_object_is_stored_with_sse_s3(minio: dict[str, str]) -> None:
    bucket = storage.private_bucket(uuid.uuid4())
    storage.put_object(bucket, "page-images/doc/1.png", b"png", "image/png")

    stat = raw_client(minio).stat_object(bucket, "page-images/doc/1.png")
    assert stat.metadata.get("X-Amz-Server-Side-Encryption") == "AES256"


@pytest.mark.integration
def test_put_object_with_wrong_sha256_raises_and_stores_nothing(minio: dict[str, str]) -> None:
    """AC3: a checksum mismatch is rejected with ValueError and no object is written."""
    bucket = storage.private_bucket(uuid.uuid4())
    wrong_sha256 = hashlib.sha256(b"some other document").hexdigest()

    with pytest.raises(ValueError, match="sha256"):
        storage.put_object(
            bucket, "sse/aa/deadbeef.pdf", b"%PDF-1.7 fake filing", "application/pdf", sha256=wrong_sha256
        )

    assert storage.exists(bucket, "sse/aa/deadbeef.pdf") is False


@pytest.mark.integration
def test_put_object_accepts_a_matching_sha256(minio: dict[str, str]) -> None:
    bucket = storage.private_bucket(uuid.uuid4())
    data = b"%PDF-1.7 genuine filing"
    digest = hashlib.sha256(data).hexdigest()
    key = f"sse/{digest[:2]}/{digest}.pdf"

    storage.put_object(bucket, key, data, "application/pdf", sha256=digest)

    assert storage.get_object(bucket, key) == data


@pytest.mark.integration
def test_presigned_get_on_private_bucket_is_capped_at_60_seconds(minio: dict[str, str]) -> None:
    """AC4: a 10-minute ttl request for a private-* bucket yields a URL valid for at most 60 s."""
    bucket = storage.private_bucket(uuid.uuid4())
    key = "page-images/doc/2.png"
    storage.put_object(bucket, key, b"page-image", "image/png")

    url = storage.presigned_get(bucket, key, ttl=timedelta(minutes=10))

    expires, not_after = presigned_expiry(url)
    assert 0 < expires <= 60
    assert not_after - datetime.now(UTC) <= timedelta(seconds=61)
    # the capped URL is still usable
    response = httpx.get(url, timeout=10)
    assert response.status_code == 200
    assert response.content == b"page-image"


@pytest.mark.integration
def test_presigned_get_on_public_bucket_keeps_the_requested_ttl(minio: dict[str, str]) -> None:
    url = storage.presigned_get(storage.DOCS_PUBLIC, "sse/aa/nothing.pdf", ttl=timedelta(minutes=10))

    expires, _ = presigned_expiry(url)
    assert expires == 600


@pytest.mark.integration
def test_presigned_get_rejects_a_non_positive_ttl(minio: dict[str, str]) -> None:
    with pytest.raises(ValueError, match="ttl"):
        storage.presigned_get(storage.private_bucket(uuid.uuid4()), "k", ttl=timedelta(0))


@pytest.mark.integration
def test_put_object_treats_an_existing_bucket_as_success(minio: dict[str, str]) -> None:
    """Edge case: creating a bucket that already exists must not fail."""
    bucket = storage.private_bucket(uuid.uuid4())
    raw_client(minio).make_bucket(bucket)

    storage.put_object(bucket, "a.png", b"a", "image/png")
    storage.put_object(bucket, "b.png", b"b", "image/png")

    assert storage.exists(bucket, "a.png") is True
    assert storage.exists(bucket, "b.png") is True


@pytest.mark.integration
def test_concurrent_put_object_into_a_new_bucket_all_succeed(minio: dict[str, str]) -> None:
    """Edge case: two workers creating the same bucket at once - "already exists" is success."""
    bucket = storage.private_bucket(uuid.uuid4())

    def upload(index: int) -> None:
        storage.put_object(bucket, f"page-images/{index}.png", b"x", "image/png")

    with ThreadPoolExecutor(max_workers=4) as pool:
        list(pool.map(upload, range(4)))

    assert all(storage.exists(bucket, f"page-images/{index}.png") for index in range(4))


@pytest.mark.integration
def test_private_upload_fails_closed_when_kms_is_not_configured(minio_without_kms: dict[str, str]) -> None:
    """Edge case: private data is never stored unencrypted - SSE refusal surfaces a clear error."""
    bucket = storage.private_bucket(uuid.uuid4())

    with pytest.raises(storage.StorageEncryptionError, match="KMS"):
        storage.put_object(bucket, "page-images/doc/3.png", b"png", "image/png")

    assert storage.exists(bucket, "page-images/doc/3.png") is False


@pytest.mark.integration
def test_public_upload_does_not_require_kms(minio_without_kms: dict[str, str]) -> None:
    key = f"sse/aa/{uuid.uuid4()}.pdf"
    storage.put_object(storage.DOCS_PUBLIC, key, b"%PDF", "application/pdf")

    assert storage.exists(storage.DOCS_PUBLIC, key) is True
