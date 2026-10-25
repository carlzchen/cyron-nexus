"""Object storage for one document: the source PDF and the rendered page images (plan.md T15).

Public documents live in the shared ``docs-public``/``page-images`` buckets; private uploads use
``private-<org>`` (nexus_common.storage decides, including SSE-S3 for private buckets).
"""

from __future__ import annotations

import pymupdf
from loguru import logger

from nexus_common import storage
from nexus_common.models import Document

#: ~108 dpi: readable in the document viewer without inflating the page-images bucket.
PAGE_IMAGE_ZOOM = 1.5


def document_bucket(document: Document) -> str:
    """Bucket holding the source file: public documents share one bucket, uploads are per-org."""
    if document.org_id is None:
        return storage.DOCS_PUBLIC
    return storage.private_bucket(document.org_id)


def load_pdf(document: Document) -> bytes:
    return storage.get_object(document_bucket(document), document.object_key)


def write_page_images(document: Document, pdf_bytes: bytes) -> dict[int, str]:
    """Render every page to PNG via ``storage.page_image_location``; returns page_no -> object key.

    A single page that cannot be rendered must not lose the parsed text, so failures are logged and the
    page simply keeps ``image_object_key = NULL``.
    """
    keys: dict[int, str] = {}
    with pymupdf.open(stream=pdf_bytes, filetype="pdf") as pdf:
        for page_no, page in enumerate(pdf, start=1):
            try:
                pixmap = page.get_pixmap(matrix=pymupdf.Matrix(PAGE_IMAGE_ZOOM, PAGE_IMAGE_ZOOM), alpha=False)
                bucket, key = storage.page_image_location(document.org_id, document.id, page_no)
                storage.put_object(bucket, key, pixmap.tobytes("png"), "image/png")
                keys[page_no] = key
            except Exception as exc:  # one broken page image must not fail the parse
                logger.warning("page {} image skipped: {}", page_no, type(exc).__name__)
    return keys
