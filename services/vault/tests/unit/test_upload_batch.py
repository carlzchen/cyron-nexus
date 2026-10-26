"""Unit tests for the private upload batch (retention, object keys, sha verification, AC5 guard)."""

from __future__ import annotations

import datetime
import uuid
from collections.abc import Iterator
from types import SimpleNamespace
from typing import Any

import pytest

from nexus_common.errors import NexusError
from nexus_common.llm import FakeLLM, set_document_org_lookup
from nexus_common.storage import private_bucket
from nexus_vault.service import objects, uploads
from nexus_vault.service.private_llm import ensure_local_model_available

ORG_ID = uuid.uuid4()


@pytest.fixture(autouse=True)
def _document_org() -> Iterator[None]:
    set_document_org_lookup(lambda _: ORG_ID)
    yield
    set_document_org_lookup(None)


def test_retention_until_defaults_to_365_days() -> None:
    class _EmptySession:
        def get(self, model: object, key: object) -> None:
            del model, key
            return None

    assert uploads.retention_days(_EmptySession(), ORG_ID) == uploads.DEFAULT_RETENTION_DAYS == 365


def test_retention_until_uses_org_settings() -> None:
    class _SettingsSession:
        def get(self, model: object, key: object) -> Any:
            del model, key
            return SimpleNamespace(private_retention_days=30)

    days = uploads.retention_days(_SettingsSession(), ORG_ID)
    today = datetime.datetime.now(datetime.UTC).date()
    assert days == 30
    assert today + datetime.timedelta(days=days) == today + datetime.timedelta(days=30)


def test_private_bucket_key() -> None:
    assert private_bucket(ORG_ID) == f"private-{ORG_ID}"
    assert objects.object_key(ORG_ID, "uploads/2024/a.xlsx") == "uploads/2024/a.xlsx"


def test_private_object_key_strips_bucket_prefix() -> None:
    key = f"private-{ORG_ID}/uploads/2024/a.xlsx"
    assert objects.object_key(ORG_ID, key) == "uploads/2024/a.xlsx"
    assert objects.object_key(ORG_ID, f"/{key}") == "uploads/2024/a.xlsx"
    # a key that merely contains the bucket name but does not start with it is left alone
    assert objects.object_key(ORG_ID, "uploads/private-other/a.xlsx") == "uploads/private-other/a.xlsx"


def test_sha256_mismatch_is_rejected(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(objects, "read_object", lambda org, key: b"tampered")
    upload = SimpleNamespace(title="a.xlsx", object_key="uploads/a.xlsx", sha256="0" * 64)
    with pytest.raises(NexusError) as error:
        uploads._verify_object(ORG_ID, upload, max_bytes=10_000)
    assert error.value.code == "VALIDATION_ERROR"
    assert "sha256 mismatch" in error.value.detail


def test_same_title_different_content_is_independent(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Same file name, different bytes -> two different sha256, both accepted (each object is its own document)."""
    import hashlib

    blobs = {"uploads/a.xlsx": b"first-content", "uploads/a-copy.xlsx": b"second-content"}
    monkeypatch.setattr(objects, "read_object", lambda org, key: blobs[key])
    first = SimpleNamespace(
        title="流水.xlsx",
        object_key="uploads/a.xlsx",
        sha256=hashlib.sha256(blobs["uploads/a.xlsx"]).hexdigest(),
    )
    second = SimpleNamespace(
        title="流水.xlsx",
        object_key="uploads/a-copy.xlsx",
        sha256=hashlib.sha256(blobs["uploads/a-copy.xlsx"]).hexdigest(),
    )
    uploads._verify_object(ORG_ID, first, max_bytes=10_000)
    uploads._verify_object(ORG_ID, second, max_bytes=10_000)
    assert first.sha256 != second.sha256


def test_file_too_large_is_rejected(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(objects, "read_object", lambda org, key: b"x" * 20)
    upload = SimpleNamespace(title="a.xlsx", object_key="uploads/a.xlsx", sha256="0" * 64)
    with pytest.raises(NexusError) as error:
        uploads._verify_object(ORG_ID, upload, max_bytes=10)
    assert error.value.code == "FILE_TOO_LARGE"


def test_local_model_unavailable_raises_without_cloud() -> None:
    """AC5 core: private probe fails closed -> LOCAL_MODEL_UNAVAILABLE, no DeepSeek call."""
    with FakeLLM.installed() as fake:
        fake.add("map_columns", RuntimeError("connect refused by local vLLM"))
        with pytest.raises(NexusError) as error:
            ensure_local_model_available(org_id=ORG_ID, document_id=uuid.uuid4())
    assert error.value.code == "LOCAL_MODEL_UNAVAILABLE"
    assert fake.calls, "the probe must actually try the local route"
    assert all("deepseek" not in call["model"] for call in fake.calls)
