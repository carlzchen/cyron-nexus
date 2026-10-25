"""`ingest.collect_project` integration tests (T14 AC1-AC3 and the collect edge cases).

Postgres and MinIO use the shared container fixtures; exchange HTTP is respx-mocked with synthetic
SSE responses. Each test creates its own org/project ids, so it can run next to other workers.
"""

from __future__ import annotations

import hashlib
import re
import uuid
from typing import Any

import httpx
import pytest
import respx
from sqlalchemy import create_engine, func, select, text

from nexus_common import storage
from nexus_common.db import session_scope
from nexus_common.errors import TransientError
from nexus_common.models import Document, Project, ProjectDocument, ProjectGroup
from nexus_ingest.adapters.sse import SSE_API, SSE_STATIC
from nexus_ingest.tasks import collect_project

pytestmark = pytest.mark.integration

ORG_OWNER = "svc:test"


# --------------------------------------------------------------------------- fixtures / helpers


@pytest.fixture
def stack(database: dict[str, str], minio: dict[str, str], resilience: str) -> dict[str, str]:
    del minio, resilience
    return database


def create_project(
    pg_urls: dict[str, str], *, exchange: str = "sse", external_ref: str = "SH-2024-0012"
) -> tuple[uuid.UUID, uuid.UUID]:
    org_id = uuid.uuid4()
    engine = create_engine(pg_urls["owner"])
    with engine.begin() as connection:
        connection.execute(
            text(
                "INSERT INTO orgs (id, code, name, kind, created_by, updated_by) "
                "VALUES (:id, :code, 'Ingest Test Org', 'broker', :actor, :actor)"
            ),
            {"id": org_id, "code": f"org-{org_id.hex[:12]}", "actor": ORG_OWNER},
        )
    engine.dispose()

    with session_scope(org_id) as session:
        group = ProjectGroup(
            org_id=org_id,
            code="g1",
            name="Ingest Test Group",
            created_by=ORG_OWNER,
            updated_by=ORG_OWNER,
        )
        session.add(group)
        session.flush()
        project = Project(
            org_id=org_id,
            group_id=group.id,
            scenario="cn_ipo",
            exchange=exchange,
            board="star",
            external_ref=external_ref,
            issuer_key=f"{exchange}:{external_ref}",
            title="上海高凯科技股份有限公司",
            created_by=ORG_OWNER,
            updated_by=ORG_OWNER,
        )
        session.add(project)
        session.flush()
        project_id = project.id
    return org_id, project_id


def add_public_document(
    *, source_url: str, content: bytes, title: str = "上海高凯科技股份有限公司招股说明书（申报稿）"
) -> uuid.UUID:
    sha256 = hashlib.sha256(content).hexdigest()
    with session_scope(None) as session:
        document = Document(
            source="sse",
            doc_type="prospectus_filing",
            title=title,
            object_key=storage.public_doc_key("sse", sha256, "pdf"),
            sha256=sha256,
            mime_type="application/pdf",
            is_synthetic=False,
            parse_status="pending",
            org_id=None,
            source_url=source_url,
            created_by=ORG_OWNER,
            updated_by=ORG_OWNER,
        )
        session.add(document)
        session.flush()
        return document.id


def link_document(
    org_id: uuid.UUID, project_id: uuid.UUID, document_id: uuid.UUID, inquiry_round: int | None = None
) -> None:
    with session_scope(org_id) as session:
        session.add(
            ProjectDocument(
                org_id=org_id,
                project_id=project_id,
                document_id=document_id,
                inquiry_round=inquiry_round,
                created_by=ORG_OWNER,
                updated_by=ORG_OWNER,
            )
        )


def sse_file(title: str, file_type: str, file_path: str, published_at: str) -> dict[str, Any]:
    return {
        "fileId": f"file-{uuid.uuid4().hex[:8]}",
        "fileType": file_type,
        "fileName": title,
        "publishDate": published_at,
        "filePath": file_path,
    }


def static_url(file_path: str) -> str:
    return f"{SSE_STATIC}{file_path}"


def sse_list_response(files: list[dict[str, Any]]) -> dict[str, Any]:
    return {"pageHelp": {"pageNo": 1, "pageSize": 100, "total": len(files), "data": files}}


def run_collect(org_id: uuid.UUID, project_id: uuid.UUID, run_no: int = 1) -> dict[str, Any]:
    return collect_project.run(
        org_id=str(org_id),
        actor=ORG_OWNER,
        project_id=str(project_id),
        run_no=run_no,
        trace_id=uuid.uuid4().hex,
    )


def mock_sse(state: dict[str, list[dict[str, Any]]], downloads: Any) -> None:
    def list_handler(request: httpx.Request) -> httpx.Response:
        if request.url.params.get("sqlId") == "GP_COMMON_FILE_SEARCH":
            return httpx.Response(200, json=sse_list_response(state["files"]))
        return httpx.Response(404, json={"error": "unexpected SSE request"})

    respx.get(SSE_API).mock(side_effect=list_handler)
    respx.get(url__regex=re.escape(SSE_STATIC) + r"/.*").mock(side_effect=downloads)


def download_handler(contents: dict[str, bytes], calls: list[str], timeout_suffix: str | None = None) -> Any:
    def handle(request: httpx.Request) -> httpx.Response:
        calls.append(str(request.url))
        if timeout_suffix is not None and request.url.path.endswith(timeout_suffix):
            raise httpx.ReadTimeout("simulated exchange timeout", request=request)
        return httpx.Response(200, content=contents[request.url.path])

    return handle


# --------------------------------------------------------------------------- AC1


@respx.mock
def test_four_files_one_timeout_stores_three_and_reports_timeout(stack: dict[str, str]) -> None:
    org_id, project_id = create_project(stack)
    files = [
        sse_file("招股说明书（申报稿）", "I0011", "/a/filing.pdf", "2024-03-12"),
        sse_file("招股说明书（上会稿）", "I0012", "/a/hearing.pdf", "2024-05-20"),
        sse_file("第一轮审核问询函", "I0020", "/a/letter.pdf", "2024-04-08"),
        sse_file("第二轮审核问询函的回复", "I0021", "/a/reply-2.pdf", "2024-08-02"),
    ]
    contents = {
        "/a/filing.pdf": b"%PDF-1.7 a filing",
        "/a/hearing.pdf": b"%PDF-1.7 a hearing",
        "/a/letter.pdf": b"%PDF-1.7 a letter",
        "/a/reply-2.pdf": b"%PDF-1.7 a reply",
    }
    state = {"files": files}
    downloads: list[str] = []
    mock_sse(state, download_handler(contents, downloads, timeout_suffix="/a/reply-2.pdf"))

    result = run_collect(org_id, project_id)

    assert len(result["document_ids"]) == 3
    assert len(result["missing"]) == 1
    missing = result["missing"][0]
    assert missing["title"] == "第二轮审核问询函的回复"
    assert missing["url"] == static_url("/a/reply-2.pdf")
    assert missing["reason"] == "timeout"
    assert len(downloads) == 4  # all four were attempted

    with session_scope(None) as session:
        expected_urls = {static_url(path) for path in ("/a/filing.pdf", "/a/hearing.pdf", "/a/letter.pdf")}
        documents = (
            session.execute(select(Document).where(Document.source_url.in_(expected_urls))).scalars().all()
        )
        by_url = {document.source_url: document for document in documents}
        assert set(by_url) == expected_urls
        for path in ("/a/filing.pdf", "/a/hearing.pdf", "/a/letter.pdf"):
            document = by_url[static_url(path)]
            assert document.sha256 == hashlib.sha256(contents[path]).hexdigest()
            assert document.source == "sse"
            assert document.parse_status == "pending"
            assert storage.exists(storage.DOCS_PUBLIC, document.object_key) is True

    with session_scope(org_id) as session:
        links = (
            session.execute(
                select(ProjectDocument).where(
                    ProjectDocument.project_id == project_id, ProjectDocument.is_deleted == 0
                )
            )
            .scalars()
            .all()
        )
        assert len(links) == 3
        project = session.get(Project, project_id)
        assert project is not None
        assert project.completeness == "incomplete"


# --------------------------------------------------------------------------- AC2


@respx.mock
def test_second_run_downloads_only_the_new_inquiry_round(stack: dict[str, str]) -> None:
    org_id, project_id = create_project(stack)
    first = sse_file("招股说明书（申报稿）", "I0011", "/b/filing.pdf", "2024-03-12")
    second = sse_file("第一轮审核问询函的回复", "I0021", "/b/reply-1.pdf", "2024-06-14")
    added = sse_file("第二轮审核问询函的回复", "I0021", "/b/reply-2.pdf", "2024-08-02")
    contents = {
        "/b/filing.pdf": b"%PDF-1.7 b filing",
        "/b/reply-1.pdf": b"%PDF-1.7 b reply one",
        "/b/reply-2.pdf": b"%PDF-1.7 b reply two",
    }
    state = {"files": [first, second]}
    calls: list[str] = []
    mock_sse(state, download_handler(contents, calls))

    first_result = run_collect(org_id, project_id, run_no=1)
    assert len(first_result["document_ids"]) == 2
    assert first_result["missing"] == []
    assert len(calls) == 2
    with session_scope(org_id) as session:
        first_links = (
            session.execute(
                select(ProjectDocument).where(
                    ProjectDocument.project_id == project_id, ProjectDocument.is_deleted == 0
                )
            )
            .scalars()
            .all()
        )
        assert len(first_links) == 2

    calls.clear()
    state["files"] = [first, second, added]

    second_result = run_collect(org_id, project_id, run_no=2)

    assert calls == [static_url("/b/reply-2.pdf")]
    assert len(second_result["document_ids"]) == 3
    assert second_result["missing"] == []
    with session_scope(None) as session:
        urls = [static_url(path) for path in ("/b/filing.pdf", "/b/reply-1.pdf", "/b/reply-2.pdf")]
        documents = session.execute(select(Document).where(Document.source_url.in_(urls))).scalars().all()
        assert len(documents) == 3
    with session_scope(org_id) as session:
        count = session.execute(
            select(func.count())
            .select_from(ProjectDocument)
            .where(ProjectDocument.project_id == project_id, ProjectDocument.is_deleted == 0)
        ).scalar_one()
        assert count == 3


# --------------------------------------------------------------------------- idempotency


@respx.mock
def test_repeating_the_same_run_no_reuses_the_saved_result_without_downloading_again(
    stack: dict[str, str],
) -> None:
    org_id, project_id = create_project(stack)
    file = sse_file("招股说明书（申报稿）", "I0011", "/idem/filing.pdf", "2024-03-12")
    state = {"files": [file]}
    calls: list[str] = []
    mock_sse(state, download_handler({"/idem/filing.pdf": b"%PDF-1.7 idem filing"}, calls))

    first = run_collect(org_id, project_id, run_no=1)
    assert first["missing"] == []
    assert len(calls) == 1

    calls.clear()
    second = run_collect(org_id, project_id, run_no=1)

    assert second == first
    assert calls == []


# --------------------------------------------------------------------------- AC3


@respx.mock
def test_document_already_collected_by_another_org_is_reused(stack: dict[str, str]) -> None:
    first_org, first_project = create_project(stack, external_ref="SH-2024-0001")
    second_org, second_project = create_project(stack, external_ref="SH-2024-0002")

    content = b"%PDF-1.7 shared prospectus"
    existing_id = add_public_document(source_url=static_url("/shared/first-mirror.pdf"), content=content)
    link_document(first_org, first_project, existing_id)

    file = sse_file(
        "上海高凯科技股份有限公司招股说明书（申报稿）", "I0011", "/shared/second-mirror.pdf", "2024-03-12"
    )
    state = {"files": [file]}
    calls: list[str] = []
    mock_sse(state, download_handler({"/shared/second-mirror.pdf": content}, calls))

    result = run_collect(second_org, second_project)

    assert result["document_ids"] == [str(existing_id)]
    assert result["missing"] == []
    assert calls == [static_url("/shared/second-mirror.pdf")]
    with session_scope(None) as session:
        documents = (
            session.execute(select(Document).where(Document.sha256 == hashlib.sha256(content).hexdigest()))
            .scalars()
            .all()
        )
        assert len(documents) == 1
        assert documents[0].id == existing_id
    with session_scope(second_org) as session:
        links = (
            session.execute(
                select(ProjectDocument).where(
                    ProjectDocument.project_id == second_project, ProjectDocument.is_deleted == 0
                )
            )
            .scalars()
            .all()
        )
        assert [link.document_id for link in links] == [existing_id]


# --------------------------------------------------------------------------- edge cases


@respx.mock
def test_unknown_download_failure_is_raised_instead_of_hidden_as_missing(stack: dict[str, str]) -> None:
    org_id, project_id = create_project(stack)
    file = sse_file("招股说明书（申报稿）", "I0011", "/unknown/filing.pdf", "2024-03-12")
    state = {"files": [file]}

    def explode(_: httpx.Request) -> httpx.Response:
        raise ValueError("unexpected parser bug")

    mock_sse(state, explode)

    with pytest.raises(ValueError, match="unexpected parser bug"):
        run_collect(org_id, project_id)


@respx.mock
def test_all_files_failing_raises_transient_error(stack: dict[str, str]) -> None:
    org_id, project_id = create_project(stack)
    files = [
        sse_file("招股说明书（申报稿）", "I0011", "/c/filing.pdf", "2024-03-12"),
        sse_file("审核问询函的回复", "I0021", "/c/reply.pdf", "2024-06-14"),
    ]
    state = {"files": files}

    def fail(request: httpx.Request) -> httpx.Response:
        return httpx.Response(503, request=request)

    mock_sse(state, fail)

    with pytest.raises(TransientError):
        run_collect(org_id, project_id)

    with session_scope(None) as session:
        urls = [static_url("/c/filing.pdf"), static_url("/c/reply.pdf")]
        count = session.execute(
            select(func.count()).select_from(Document).where(Document.source_url.in_(urls))
        ).scalar_one()
        assert count == 0
    with session_scope(org_id) as session:
        project = session.get(Project, project_id)
        assert project is not None
        assert project.completeness == "incomplete"
