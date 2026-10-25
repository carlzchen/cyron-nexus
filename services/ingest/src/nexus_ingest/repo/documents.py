"""Public document rows and MinIO objects (data-model.md#documents)."""

from __future__ import annotations

import mimetypes
import uuid
from pathlib import PurePosixPath
from urllib.parse import urlsplit

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError

from nexus_common import storage
from nexus_common.db import Repository, session_scope
from nexus_common.models import Document
from nexus_ingest.adapters.base import RemoteFile


class DocumentRepo(Repository[Document]):
    model = Document

    def find_public_by_sha256(self, sha256: str) -> Document | None:
        """Public documents are shared by every organisation (same sha256 -> one row)."""
        stmt = select(Document).where(
            Document.sha256 == sha256.lower(),
            Document.org_id.is_(None),
            Document.is_deleted == 0,
        )
        return self.session.execute(stmt).scalar_one_or_none()


def _extension(url: str) -> str:
    suffix = PurePosixPath(urlsplit(url).path).suffix.lower().lstrip(".")
    return suffix or "pdf"


def _mime_type(url: str) -> str:
    guessed, _ = mimetypes.guess_type(urlsplit(url).path)
    return guessed or "application/pdf"


def ensure_public_document(*, source: str, remote: RemoteFile, data: bytes, sha256: str) -> uuid.UUID:
    """Store the bytes in `docs-public` (once) and return the shared public document id.

    The lookup and the insert both run in a platform session (`session_scope(None)`): public
    documents have `org_id IS NULL`, so any organisation's project reuses the same row (AC3).
    A concurrent inserter that wins the unique index is treated as success.
    """
    try:
        with session_scope(None) as session:
            repo = DocumentRepo(session)
            existing = repo.find_public_by_sha256(sha256)
            if existing is not None:
                return existing.id

            extension = _extension(remote.url)
            key = storage.public_doc_key(source, sha256, extension)
            storage.put_object(
                storage.DOCS_PUBLIC,
                key,
                data,
                _mime_type(remote.url),
                sha256=sha256,
            )
            document = repo.add(
                source=source,
                doc_type=remote.doc_type,
                title=remote.title[:500],
                object_key=key,
                sha256=sha256,
                mime_type=_mime_type(remote.url),
                is_synthetic=False,
                parse_status="pending",
                org_id=None,
                source_url=remote.url,
                published_at=remote.published_at,
            )
            return document.id
    except IntegrityError:
        # Another worker inserted the same public sha256 between our SELECT and INSERT.
        with session_scope(None) as session:
            existing = DocumentRepo(session).find_public_by_sha256(sha256)
            if existing is None:
                raise
            return existing.id
