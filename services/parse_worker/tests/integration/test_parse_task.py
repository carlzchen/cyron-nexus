"""Integration tests for parse.parse_document (T15 AC1-AC3 and the needs_manual edge case).

Real Postgres (RLS + pgvector), real MinIO, and model_server faked with respx - the same shape as
production: public documents are written by a platform session (``org_id IS NULL``), embeddings go through
the ``model_server`` breaker, and a failing model_server only degrades retrieval.
"""

from __future__ import annotations

import hashlib
import json
import os
import uuid
from collections.abc import Iterator

import httpx
import psycopg
import pymupdf
import pytest
import respx
from sqlalchemy import select, update

from nexus_common import storage
from nexus_common.config import get_settings
from nexus_common.db import Repository, reset_engine, session_scope
from nexus_common.models import Chunk, DocTable, Document, Page, Project, ProjectGroup, Section
from nexus_common.resilience import reset_breakers
from nexus_common.resilience._redis import redis_client, reset_clients
from nexus_parse_worker import tasks as parse_tasks
from nexus_parse_worker.repo import persistence
from nexus_parse_worker.service import parsers

pytestmark = pytest.mark.integration

MINIO_IMAGE = os.environ.get("NEXUS_TEST_MINIO_IMAGE", "pgsty/minio:latest")
RESULT_KEYS = {
    "document_id",
    "parse_status",
    "pages",
    "pages_needing_attention",
    "sections",
    "tables",
    "chunks",
    "embedded",
    "degraded_level",
}


class GroupRepo(Repository[ProjectGroup]):
    model = ProjectGroup


class ProjectRepo(Repository[Project]):
    model = Project


class DocumentRepo(Repository[Document]):
    model = Document


class PageRepo(Repository[Page]):
    model = Page


# --------------------------------------------------------------------------------------- fixtures


@pytest.fixture(scope="module")
def minio_config() -> Iterator[dict[str, str]]:
    from testcontainers.community.minio import MinioContainer

    with MinioContainer(image=MINIO_IMAGE) as container:
        yield container.get_config()


@pytest.fixture
def minio(minio_config: dict[str, str], monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    monkeypatch.setenv("NEXUS_MINIO_ENDPOINT", minio_config["endpoint"])
    monkeypatch.setenv("NEXUS_MINIO_ACCESS_KEY", minio_config["access_key"])
    monkeypatch.setenv("NEXUS_MINIO_SECRET_KEY", minio_config["secret_key"])
    monkeypatch.setenv("NEXUS_MINIO_SECURE", "false")
    get_settings.cache_clear()
    yield
    get_settings.cache_clear()


@pytest.fixture(scope="module", autouse=True)
def _fresh_engine(pg_urls: dict[str, str]) -> Iterator[None]:
    reset_engine()
    yield
    reset_engine()


def _clear_breaker(name: str) -> None:
    client = redis_client()
    for key in client.scan_iter(f"breaker:{name}*"):
        client.delete(key)


@pytest.fixture(autouse=True)
def _fresh_breakers(redis_url: str) -> Iterator[None]:
    """Keep breaker counters from leaking between tests (state lives in the shared Redis container)."""
    reset_clients()
    for name in ("mineru", "model_server"):
        _clear_breaker(name)
    reset_breakers()
    yield
    reset_breakers()


# ------------------------------------------------------------------------------------- fixtures' data


def _dsn(url: str) -> str:
    return url.replace("postgresql+psycopg://", "postgresql://")


def _make_org(pg_urls: dict[str, str]) -> uuid.UUID:
    org_id = uuid.uuid4()
    # orgs has no RLS and nexus_app only has SELECT -> seed with the owner role.
    with psycopg.connect(_dsn(pg_urls["owner"]), autocommit=True) as connection:
        connection.execute(
            "INSERT INTO orgs(id,code,name,kind,created_by,updated_by) VALUES (%s,%s,'n','broker','t','t')",
            (org_id, f"o-{org_id.hex[:8]}"),
        )
    return org_id


def _make_project(org_id: uuid.UUID) -> uuid.UUID:
    suffix = uuid.uuid4().hex[:8]
    with session_scope(org_id) as session:
        group = GroupRepo(session).add(org_id=org_id, code=f"g-{suffix}", name="IPO 组")
        project = ProjectRepo(session).add(
            org_id=org_id,
            group_id=group.id,
            scenario="cn_ipo",
            issuer_key=f"sse:{suffix}",
            title="示例发行人 IPO",
            exchange="sse",
            board="main",
        )
        return project.id


def _upload_public_pdf(pdf: bytes) -> uuid.UUID:
    digest = hashlib.sha256(pdf).hexdigest()
    key = storage.public_doc_key("sse", digest, "pdf")
    storage.put_object(storage.DOCS_PUBLIC, key, pdf, "application/pdf")
    with session_scope(None) as session:
        document = DocumentRepo(session).add(
            source="sse",
            doc_type="prospectus_filing",
            title="公开招股书（合成样本）",
            object_key=key,
            sha256=digest,
            mime_type="application/pdf",
            is_synthetic=True,
        )
        return document.id


def _run(document_id: uuid.UUID, org_id: uuid.UUID, project_id: uuid.UUID) -> dict:
    return parse_tasks.parse_document.apply(
        kwargs={
            "org_id": str(org_id),
            "actor": "svc:parse-worker",
            "project_id": str(project_id),
            "run_no": 1,
            "trace_id": uuid.uuid4().hex,
            "document_id": str(document_id),
        }
    ).get(disable_sync_subtasks=False)


# -------------------------------------------------------------------------------------------- PDFs


def _draw_table(page: pymupdf.Page, rows: list[list[str]], y0: float = 150.0) -> None:
    x0, row_height, column_width = 72.0, 20.0, 150.0
    width = column_width * len(rows[0])
    height = row_height * len(rows)
    for row_no in range(len(rows) + 1):
        page.draw_line((x0, y0 + row_no * row_height), (x0 + width, y0 + row_no * row_height))
    for column_no in range(len(rows[0]) + 1):
        page.draw_line((x0 + column_no * column_width, y0), (x0 + column_no * column_width, y0 + height))
    for row_no, row in enumerate(rows):
        for column_no, value in enumerate(row):
            page.insert_text(
                (x0 + column_no * column_width + 3, y0 + row_no * row_height + 14),
                value,
                fontsize=8,
                fontname="china-s",
            )


def _prospectus_pdf() -> bytes:
    doc = pymupdf.open()
    first = doc.new_page()
    first.insert_text((72, 72), "第一节 释义", fontsize=16, fontname="china-s")
    first.insert_text(
        (72, 108),
        "在本招股说明书中，除非文义另有所指，下列词语具有如下含义。",
        fontsize=11,
        fontname="china-s",
    )
    second = doc.new_page()
    second.insert_text((72, 72), "第二节 股本", fontsize=16, fontname="china-s")
    second.insert_text(
        (72, 108),
        "下表列示本次发行前后发行人的股本结构情况。",
        fontsize=11,
        fontname="china-s",
    )
    _draw_table(second, [["股东", "持股数"], ["甲", "100"], ["乙", "200"]])
    return doc.tobytes()


def _pdf_with_image_only_page() -> bytes:
    doc = pymupdf.open()
    text_page = doc.new_page()
    text_page.insert_text(
        (72, 72),
        "第一节 释义 本页有足够多的正文文字用于建立章节与检索切片。",
        fontsize=12,
        fontname="china-s",
    )
    image_page = doc.new_page()
    pixmap = pymupdf.Pixmap(pymupdf.csRGB, pymupdf.IRect(0, 0, 40, 40), 0)
    pixmap.set_rect(pixmap.irect, (210, 210, 210))
    image_page.insert_image(pymupdf.Rect(50, 50, 250, 250), pixmap=pixmap)
    return doc.tobytes()


# ----------------------------------------------------------------------------------- model_server


def _embed_url() -> str:
    return f"{get_settings().model_server_url.rstrip('/')}/embed"


def _unit_vector(seed: int) -> list[float]:
    vector = [0.0] * 1024
    vector[seed % 1024] = 1.0
    return vector


def _embed_ok(request: httpx.Request) -> httpx.Response:
    payload = json.loads(request.content.decode())
    vectors = [_unit_vector(index) for index, _ in enumerate(payload["texts"])]
    return httpx.Response(200, json={"model": "bge-m3", "dim": 1024, "vectors": vectors})


def _raise_parser(*_args: object, **_kwargs: object) -> list[parsers.ParsedPage]:
    raise RuntimeError("parser unavailable in this test")


@pytest.fixture(autouse=True)
def _pymupdf_only_parser(monkeypatch: pytest.MonkeyPatch) -> None:
    """MinerU/Docling are T10 concerns; force the PyMuPDF branch so this file tests T15's persistence."""
    monkeypatch.setattr(parsers, "_parse_with_mineru", _raise_parser)
    monkeypatch.setattr(parsers, "_parse_with_docling", _raise_parser)


# ------------------------------------------------------------------------------------------ tests


@respx.mock
def test_ac1_public_pdf_writes_pages_sections_tables_and_chunks(pg_urls: dict[str, str], minio: None) -> None:
    """AC1: a public PDF produces pages/sections/doc_tables/chunks, all with org_id IS NULL."""
    embed = respx.post(_embed_url()).mock(side_effect=_embed_ok)
    org_id = _make_org(pg_urls)
    project_id = _make_project(org_id)
    document_id = _upload_public_pdf(_prospectus_pdf())

    result = _run(document_id, org_id, project_id)

    assert embed.called
    assert set(result) == RESULT_KEYS
    assert result["document_id"] == str(document_id)
    assert result["parse_status"] == "parsed"
    assert result["pages"] == 2
    assert result["pages_needing_attention"] == 0
    assert result["sections"] == 2
    assert result["tables"] == 1
    assert result["chunks"] >= 2
    assert result["embedded"] == result["chunks"]
    assert result["degraded_level"] == 0

    with session_scope(None) as session:
        document = session.get(Document, document_id)
        assert document is not None
        assert document.org_id is None
        assert document.parse_status == "parsed"
        assert document.page_count == 2

        pages = list(session.scalars(select(Page).where(Page.document_id == document_id)).all())
        assert [page.page_no for page in pages] == [1, 2]
        assert {page.org_id for page in pages} == {None}
        assert {page.text_source for page in pages} == {"text_layer"}
        assert {page.parser for page in pages} == {"pymupdf"}
        assert all(page.image_object_key for page in pages)
        assert all(storage.exists(storage.PAGE_IMAGES, str(page.image_object_key)) for page in pages)

        sections = list(session.scalars(select(Section).where(Section.document_id == document_id)).all())
        assert {section.org_id for section in sections} == {None}
        assert {section.kind for section in sections} == {"definitions", "shareholders"}
        assert [section.ordinal for section in sections] == [0, 1]

        tables = list(session.scalars(select(DocTable).where(DocTable.document_id == document_id)).all())
        assert len(tables) == 1
        assert tables[0].org_id is None
        assert tables[0].cells == [["股东", "持股数"], ["甲", "100"], ["乙", "200"]]
        assert tables[0].markdown.startswith("| 股东 | 持股数 |")
        assert tables[0].section_id == sections[1].id

        chunks = list(session.scalars(select(Chunk).where(Chunk.document_id == document_id)).all())
        assert len(chunks) == result["chunks"]
        assert {chunk.org_id for chunk in chunks} == {None}
        assert all(chunk.token_count > 0 for chunk in chunks)
        assert all(chunk.bm25_tokens.strip() for chunk in chunks)
        assert all(chunk.embedding is not None for chunk in chunks)
        assert any(chunk.is_table for chunk in chunks)


@respx.mock
def test_ac2_second_run_does_not_write_duplicates_and_returns_stats(
    pg_urls: dict[str, str], minio: None
) -> None:
    """AC2: running parse_document again on a parsed public document is a no-op that returns statistics."""
    respx.post(_embed_url()).mock(side_effect=_embed_ok)
    org_id = _make_org(pg_urls)
    project_id = _make_project(org_id)
    document_id = _upload_public_pdf(_prospectus_pdf())

    first = _run(document_id, org_id, project_id)
    with session_scope(None) as session:
        page_ids = sorted(
            str(row) for row in session.scalars(select(Page.id).where(Page.document_id == document_id))
        )
        chunk_ids = sorted(
            str(row) for row in session.scalars(select(Chunk.id).where(Chunk.document_id == document_id))
        )
        section_ids = sorted(
            str(row) for row in session.scalars(select(Section.id).where(Section.document_id == document_id))
        )

    second = _run(document_id, org_id, project_id)

    assert second == first
    with session_scope(None) as session:
        assert (
            sorted(
                str(row) for row in session.scalars(select(Page.id).where(Page.document_id == document_id))
            )
            == page_ids
        )
        assert (
            sorted(
                str(row) for row in session.scalars(select(Chunk.id).where(Chunk.document_id == document_id))
            )
            == chunk_ids
        )
        assert (
            sorted(
                str(row)
                for row in session.scalars(select(Section.id).where(Section.document_id == document_id))
            )
            == section_ids
        )
        assert (
            len(session.scalars(select(Page).where(Page.document_id == document_id)).all()) == first["pages"]
        )
        assert (
            len(session.scalars(select(Chunk).where(Chunk.document_id == document_id)).all())
            == first["chunks"]
        )


def test_ac2_already_parsed_document_short_circuits_without_reparsing(
    pg_urls: dict[str, str], minio: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    """AC2: a document another project parsed already (parse_status=parsed) is never parsed again."""
    org_id = _make_org(pg_urls)
    project_id = _make_project(org_id)
    document_id = _upload_public_pdf(_prospectus_pdf())
    with session_scope(None) as session:
        session.execute(
            update(Document).where(Document.id == document_id).values(parse_status="parsed", page_count=1)
        )
        PageRepo(session).add(
            document_id=document_id,
            org_id=None,
            page_no=1,
            text_="已被其他项目解析的页面",
            text_source="text_layer",
            parser="pymupdf",
            status="ok",
        )

    def _must_not_parse(_data: bytes) -> list[parsers.ParsedPage]:
        raise AssertionError("parse_pdf must not run for an already parsed public document")

    monkeypatch.setattr(parse_tasks, "parse_pdf", _must_not_parse)

    result = _run(document_id, org_id, project_id)

    assert result == {
        "document_id": str(document_id),
        "parse_status": "parsed",
        "pages": 1,
        "pages_needing_attention": 0,
        "sections": 0,
        "tables": 0,
        "chunks": 0,
        "embedded": 0,
        "degraded_level": 0,
    }
    with session_scope(None) as session:
        assert session.execute(select(Chunk).where(Chunk.document_id == document_id)).all() == []


@respx.mock
def test_ac3_model_server_down_keeps_chunks_without_embeddings_and_reports_level_1(
    pg_urls: dict[str, str], minio: None
) -> None:
    """AC3: model_server unavailable -> embedding NULL, BM25 text kept, degraded_level = 1."""
    respx.post(_embed_url()).mock(return_value=httpx.Response(503))
    org_id = _make_org(pg_urls)
    project_id = _make_project(org_id)
    document_id = _upload_public_pdf(_prospectus_pdf())

    result = _run(document_id, org_id, project_id)

    assert result["parse_status"] == "parsed"
    assert result["chunks"] >= 2
    assert result["embedded"] == 0
    assert result["degraded_level"] == 1

    with session_scope(None) as session:
        chunks = list(session.scalars(select(Chunk).where(Chunk.document_id == document_id)).all())
        assert len(chunks) == result["chunks"]
        assert all(chunk.embedding is None for chunk in chunks)
        assert all(chunk.bm25_tokens.strip() for chunk in chunks)


@respx.mock
def test_edge_page_needing_manual_makes_the_document_partial(pg_urls: dict[str, str], minio: None) -> None:
    """Edge case: one page without a text layer -> parse_status=partial, page status needs_manual."""
    respx.post(_embed_url()).mock(side_effect=_embed_ok)
    org_id = _make_org(pg_urls)
    project_id = _make_project(org_id)
    document_id = _upload_public_pdf(_pdf_with_image_only_page())

    result = _run(document_id, org_id, project_id)

    assert result["parse_status"] == "partial"
    assert result["pages"] == 2
    assert result["pages_needing_attention"] == 1

    with session_scope(None) as session:
        document = session.get(Document, document_id)
        assert document is not None
        assert document.parse_status == "partial"
        pages = list(
            session.scalars(select(Page).where(Page.document_id == document_id).order_by(Page.page_no)).all()
        )
        assert [page.status for page in pages] == ["ok", "needs_manual"]
        assert pages[1].text_source == "none"
        assert pages[1].ocr_engine is None
        chunks = list(session.scalars(select(Chunk).where(Chunk.document_id == document_id)).all())
        assert chunks
        assert all(chunk.page_start == 1 and chunk.page_end == 1 for chunk in chunks)


@respx.mock
def test_reparse_soft_deletes_rows_the_new_parse_no_longer_produces(
    pg_urls: dict[str, str], minio: None
) -> None:
    """Planner regression (X11/T15): a shorter re-parse must not leave the old tail live."""
    respx.post(_embed_url()).mock(side_effect=_embed_ok)
    org_id = _make_org(pg_urls)
    project_id = _make_project(org_id)
    document_id = _upload_public_pdf(_prospectus_pdf())
    first = _run(document_id, org_id, project_id)
    assert first["chunks"] >= 2
    assert first["pages"] >= 2

    with session_scope(None) as session:
        persistence.retire_leftovers(
            session,
            document_id,
            page_nos={1},
            section_ordinals={0},
            table_ordinals=set(),
            chunk_ordinals={0},
        )

    with session_scope(None) as session:
        live_pages = session.scalars(
            select(Page.page_no).where(Page.document_id == document_id, Page.is_deleted == 0)
        ).all()
        live_chunks = session.scalars(
            select(Chunk.ordinal).where(Chunk.document_id == document_id, Chunk.is_deleted == 0)
        ).all()
        all_chunks = session.scalars(select(Chunk.id).where(Chunk.document_id == document_id)).all()
    assert list(live_pages) == [1]
    assert list(live_chunks) == [0]
    assert len(all_chunks) == first["chunks"]  # soft delete keeps ids resolvable
