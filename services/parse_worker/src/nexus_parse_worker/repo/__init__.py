"""Data access for parse.parse_document (architecture.md 2: service -> repo -> DB / adapters)."""

from nexus_parse_worker.repo.chunks import ChunkRepo
from nexus_parse_worker.repo.documents import DocumentRepo
from nexus_parse_worker.repo.model_server import embed_texts
from nexus_parse_worker.repo.objects import document_bucket, load_pdf, write_page_images
from nexus_parse_worker.repo.pages import PageRepo
from nexus_parse_worker.repo.persistence import (
    ParseStats,
    collect_stats,
    failed_stats,
    persist_document,
    table_markdown,
)
from nexus_parse_worker.repo.sections import SectionRepo
from nexus_parse_worker.repo.tables import DocTableRepo

__all__ = [
    "ChunkRepo",
    "DocTableRepo",
    "DocumentRepo",
    "PageRepo",
    "ParseStats",
    "SectionRepo",
    "collect_stats",
    "document_bucket",
    "embed_texts",
    "failed_stats",
    "load_pdf",
    "persist_document",
    "table_markdown",
    "write_page_images",
]
