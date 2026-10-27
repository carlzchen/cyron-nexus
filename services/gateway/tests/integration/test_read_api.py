"""Integration tests for the read-only gateway routes (T22 AC1–AC4 + PAGE_NOT_FOUND edge case).

Every test seeds its own organisation/project with random ids and talks to the real FastAPI app
against the shared pg container; only MinIO is replaced by a presign spy so the tests stay fast and
deterministic while still asserting the TTL that the route asks storage for.
"""

from __future__ import annotations

import hashlib
import uuid
from collections.abc import Iterator
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, text
from sqlalchemy.engine import Engine

from nexus_common.auth import make_dev_token
from nexus_common.db import reset_engine, session_scope
from nexus_common.models import (
    AuditLog,
    Document,
    Entity,
    ExtractionRun,
    Fact,
    GraphEdge,
    Org,
    Page,
    Project,
    ProjectDocument,
    ProjectGroup,
    ProjectMember,
    User,
)
from nexus_contracts.generated.api import (
    EdgeEvidence,
    EdgeStrength,
    GraphBackend,
    Provider,
    RelType,
    Subgraph,
)
from nexus_contracts.generated.api import (
    GraphEdge as GraphEdgeOut,
)
from nexus_gateway.app import create_app
from nexus_gateway.routers import documents as documents_module
from nexus_gateway.routers import graph as graph_module

pytestmark = pytest.mark.integration


@pytest.fixture(autouse=True)
def dev_auth_secrets(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    from nexus_common.config import get_settings

    monkeypatch.setenv("NEXUS_DEV_JWT_SECRET", "t" * 40)
    monkeypatch.setenv("NEXUS_SERVICE_TOKEN", "s" * 32)
    get_settings.cache_clear()
    yield
    monkeypatch.undo()
    get_settings.cache_clear()


@pytest.fixture
def db(pg_urls: dict[str, str]) -> Iterator[dict[str, str]]:
    reset_engine()
    yield pg_urls
    reset_engine()


@pytest.fixture
def owner_engine(db: dict[str, str]) -> Iterator[Engine]:
    engine = create_engine(db["owner"])
    try:
        yield engine
    finally:
        engine.dispose()


@dataclass(frozen=True)
class Seed:
    org: Org
    group: ProjectGroup
    project: Project
    other_project: Project
    public_doc: Document
    private_doc: Document
    other_doc: Document
    issuer: Entity
    edge_neighbor: Entity
    other_only_entity: Entity
    edge: GraphEdge


def _add(session: Any, model_cls: type[Any], **values: Any) -> Any:
    values.setdefault("created_by", "user:seed")
    values.setdefault("updated_by", "user:seed")
    row = model_cls(**values)
    session.add(row)
    session.flush()
    session.refresh(row)
    return row


def _create_org(owner_engine: Engine) -> Org:
    code = f"org-{uuid.uuid4().hex[:12]}"
    with owner_engine.begin() as conn:
        row = conn.execute(
            text(
                "INSERT INTO orgs (code, name, kind, created_by, updated_by) "
                "VALUES (:code, :name, 'broker', 'user:seed', 'user:seed') "
                "RETURNING id, code, name"
            ),
            {"code": code, "name": f"Org {code}"},
        ).one()
    return Org(id=row.id, code=row.code, name=row.name)


def _document(
    session: Any,
    *,
    org_id: uuid.UUID | None,
    source: str,
    doc_type: str,
    title: str,
    object_key: str,
) -> Document:
    digest = hashlib.sha256(uuid.uuid4().bytes).hexdigest()
    return _add(
        session,
        Document,
        org_id=org_id,
        source=source,
        doc_type=doc_type,
        title=title,
        object_key=object_key,
        sha256=digest,
        mime_type="application/pdf",
        is_synthetic=False,
        parse_status="parsed",
        page_count=6,
    )


def _project(
    session: Any,
    *,
    org_id: uuid.UUID,
    group_id: uuid.UUID,
    title: str,
    issuer_id: uuid.UUID | None,
) -> Project:
    return _add(
        session,
        Project,
        org_id=org_id,
        group_id=group_id,
        scenario="cn_ipo",
        exchange="sse",
        issuer_key=f"sse:{uuid.uuid4().hex[:8]}",
        title=title,
        confidentiality="normal",
        status="created",
        issuer_entity_id=issuer_id,
    )


def _entity(session: Any, *, org_id: uuid.UUID, kind: str, name: str) -> Entity:
    return _add(session, Entity, org_id=org_id, kind=kind, name=name, attrs={})


def _extraction_run(
    session: Any,
    *,
    org_id: uuid.UUID,
    project_id: uuid.UUID,
    document: Document,
    fact_kind: str = "shareholder",
) -> ExtractionRun:
    return _add(
        session,
        ExtractionRun,
        org_id=org_id,
        project_id=project_id,
        document_id=document.id,
        fact_kind=fact_kind,
        model="fake-llm",
        prompt_version="v1",
        chunk_count=1,
        status="succeeded",
        degraded_level=0,
    )


def _fact(
    session: Any,
    *,
    document: Document,
    extraction_run_id: uuid.UUID,
    subject_id: uuid.UUID | None,
    quote: str,
    fact_kind: str = "shareholder",
) -> Fact:
    return _add(
        session,
        Fact,
        org_id=document.org_id,
        document_id=document.id,
        extraction_run_id=extraction_run_id,
        kind=fact_kind,
        payload={"ratio": "0.500000"},
        quote=quote,
        page_start=1,
        page_end=1,
        verify_status="verified",
        conflict=False,
        merge_key=hashlib.sha256(quote.encode()).hexdigest()[:32],
        subject_entity_id=subject_id,
    )


def _seed(owner_engine: Engine) -> Seed:
    org = _create_org(owner_engine)
    with session_scope(org.id) as session:
        group = _add(session, ProjectGroup, org_id=org.id, code="g1", name="Group 1")
        issuer = _entity(session, org_id=org.id, kind="company", name="Acme Issuer")
        edge_neighbor = _entity(session, org_id=org.id, kind="company", name="Neighbour Ltd")
        other_only_entity = _entity(session, org_id=org.id, kind="company", name="Other Project Co")
        project = _project(
            session, org_id=org.id, group_id=group.id, title="Current IPO", issuer_id=issuer.id
        )
        other_project = _project(
            session,
            org_id=org.id,
            group_id=group.id,
            title="Other IPO",
            issuer_id=None,
        )
        private_doc = _document(
            session,
            org_id=org.id,
            source="upload",
            doc_type="inquiry_response",
            title="Private Reply",
            object_key="uploads/private.pdf",
        )
        _add(
            session,
            ProjectDocument,
            org_id=org.id,
            project_id=project.id,
            document_id=private_doc.id,
            inquiry_round=2,
        )
        _add(
            session,
            Page,
            org_id=org.id,
            document_id=private_doc.id,
            page_no=1,
            text_="private page",
            text_source="text_layer",
            parser="pymupdf",
            status="ok",
            image_object_key=f"page-images/{private_doc.id}/1.png",
        )
        edge_key = hashlib.sha256(uuid.uuid4().bytes).hexdigest()
        edge = _add(
            session,
            GraphEdge,
            org_id=org.id,
            edge_key=edge_key,
            src_entity_id=issuer.id,
            dst_entity_id=edge_neighbor.id,
            rel_type="HOLDS",
            strength="strong",
            props={"ratio": "0.500000"},
            fact_ids=[],
            provider="document",
        )

    # Public documents/pages/facts are platform data: RLS only lets a platform session write org_id IS NULL.
    with session_scope(None) as session:
        public_doc = _document(
            session,
            org_id=None,
            source="sse",
            doc_type="prospectus_filing",
            title="Public Prospectus",
            object_key="sse/aa/public.pdf",
        )
        other_doc = _document(
            session,
            org_id=None,
            source="sse",
            doc_type="announcement",
            title="Other Prospectus",
            object_key="sse/bb/other.pdf",
        )
        for page_no in range(1, 7):
            _add(
                session,
                Page,
                org_id=None,
                document_id=public_doc.id,
                page_no=page_no,
                text_=f"page {page_no}",
                text_source="text_layer",
                parser="pymupdf",
                status="low_confidence" if page_no == 2 else "ok",
            )

    # Extraction runs are org-scoped even for public documents; facts themselves follow the document.
    with session_scope(org.id) as session:
        _add(
            session,
            ProjectDocument,
            org_id=org.id,
            project_id=project.id,
            document_id=public_doc.id,
            inquiry_round=1,
        )
        _add(
            session,
            ProjectDocument,
            org_id=org.id,
            project_id=other_project.id,
            document_id=other_doc.id,
        )
        current_run = _extraction_run(session, org_id=org.id, project_id=project.id, document=public_doc)
        other_run = _extraction_run(session, org_id=org.id, project_id=other_project.id, document=other_doc)

    with session_scope(None) as session:
        _fact(
            session,
            document=public_doc,
            extraction_run_id=current_run.id,
            subject_id=issuer.id,
            quote="Acme Issuer holds 50% of the company.",
        )
        _fact(
            session,
            document=other_doc,
            extraction_run_id=other_run.id,
            subject_id=other_only_entity.id,
            quote="Other Project Co holds 10% of the company.",
        )

    return Seed(
        org=org,
        group=group,
        project=project,
        other_project=other_project,
        public_doc=public_doc,
        private_doc=private_doc,
        other_doc=other_doc,
        issuer=issuer,
        edge_neighbor=edge_neighbor,
        other_only_entity=other_only_entity,
        edge=edge,
    )


def _token(seed: Seed, *, roles: list[str] | None = None, groups: list[str] | None = None) -> str:
    return make_dev_token(
        sub=f"sub-{uuid.uuid4().hex}",
        org_code=seed.org.code,
        roles=roles or ["analyst"],
        groups=groups or ["g1"],
    )


def _client() -> TestClient:
    return TestClient(create_app())


def _get(seed: Seed, path: str, **kwargs: Any) -> Any:
    with _client() as client:
        return client.get(path, headers={"Authorization": f"Bearer {_token(seed)}"}, **kwargs)


def _get_as_member(seed: Seed, path: str) -> Any:
    sub = f"member-{uuid.uuid4().hex}"
    with session_scope(seed.org.id) as session:
        user = _add(
            session, User, org_id=seed.org.id, keycloak_sub=sub, display_name=sub, email=f"{sub}@dev.local"
        )
        _add(
            session,
            ProjectMember,
            org_id=seed.org.id,
            project_id=seed.project.id,
            user_id=user.id,
            member_role="analyst",
        )
    token = make_dev_token(sub=sub, org_code=seed.org.code, roles=["analyst"], groups=["g1"])
    with _client() as client:
        return client.get(path, headers={"Authorization": f"Bearer {token}"})


@pytest.fixture
def presign_spy(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    captured: dict[str, Any] = {}

    def fake_presign(bucket: str, key: str, ttl: timedelta) -> str:
        captured.update(bucket=bucket, key=key, ttl=ttl)
        return f"https://minio.test/{bucket}/{key}"

    monkeypatch.setattr(documents_module.storage, "presigned_get", fake_presign)
    return captured


def test_ac1_private_file_url_is_at_most_60s_and_is_audited(
    owner_engine: Engine, presign_spy: dict[str, Any]
) -> None:
    seed = _seed(owner_engine)

    response = _get_as_member(
        seed, f"/api/v1/projects/{seed.project.id}/documents/{seed.private_doc.id}/file"
    )

    assert response.status_code == 200
    body = response.json()
    assert presign_spy["bucket"] == f"private-{seed.org.id}"
    assert presign_spy["key"] == seed.private_doc.object_key
    assert presign_spy["ttl"] <= timedelta(seconds=60)
    expires_at = datetime.fromisoformat(body["expires_at"].replace("Z", "+00:00"))
    remaining = expires_at - datetime.now(UTC)
    assert timedelta(0) < remaining <= timedelta(seconds=60)

    with session_scope(seed.org.id) as session:
        audit = session.query(AuditLog).filter(AuditLog.target_id == str(seed.private_doc.id)).one()
    assert audit.target_type == "document"
    assert audit.result == "ok"
    assert audit.detail["ttl_seconds"] == 60


@pytest.mark.parametrize("suffix", ["file", "pages/1"])
def test_other_project_document_routes_are_not_found(owner_engine: Engine, suffix: str) -> None:
    seed = _seed(owner_engine)

    response = _get(
        seed,
        f"/api/v1/projects/{seed.project.id}/documents/{seed.other_doc.id}/{suffix}",
    )

    assert response.status_code == 404
    assert response.json()["code"] == "DOCUMENT_NOT_FOUND"


def test_private_page_image_presign_is_at_most_60s_and_is_audited(
    owner_engine: Engine, presign_spy: dict[str, Any]
) -> None:
    seed = _seed(owner_engine)

    response = _get_as_member(
        seed,
        f"/api/v1/projects/{seed.project.id}/documents/{seed.private_doc.id}/pages/1",
    )

    assert response.status_code == 200
    assert presign_spy["bucket"] == f"private-{seed.org.id}"
    assert presign_spy["key"] == f"page-images/{seed.private_doc.id}/1.png"
    assert presign_spy["ttl"] <= timedelta(seconds=60)
    assert response.json()["image_url"] == (
        f"https://minio.test/private-{seed.org.id}/page-images/{seed.private_doc.id}/1.png"
    )

    with session_scope(seed.org.id) as session:
        audit = session.query(AuditLog).filter(AuditLog.target_id == str(seed.private_doc.id)).one()
    assert audit.action == "document.page_image.presign"
    assert audit.result == "ok"
    assert audit.detail["ttl_seconds"] == 60
    assert audit.detail["page"] == 1


def test_edge_outside_project_subgraph_is_not_found(owner_engine: Engine) -> None:
    seed = _seed(owner_engine)
    with session_scope(seed.org.id) as session:
        foreign_src = _entity(session, org_id=seed.org.id, kind="company", name="Foreign Src")
        foreign_dst = _entity(session, org_id=seed.org.id, kind="company", name="Foreign Dst")
        foreign_edge = _add(
            session,
            GraphEdge,
            org_id=seed.org.id,
            edge_key=hashlib.sha256(uuid.uuid4().bytes).hexdigest(),
            src_entity_id=foreign_src.id,
            dst_entity_id=foreign_dst.id,
            rel_type="HOLDS",
            strength="strong",
            props={},
            fact_ids=[],
            provider="document",
        )

    response = _get(
        seed,
        f"/api/v1/projects/{seed.project.id}/graph/edges/{foreign_edge.edge_key}",
    )

    assert response.status_code == 404
    assert response.json()["code"] == "EDGE_NOT_FOUND"


def test_ac2_list_facts_entity_from_another_project_is_empty(owner_engine: Engine) -> None:
    seed = _seed(owner_engine)

    other_only = _get(
        seed,
        f"/api/v1/projects/{seed.project.id}/facts",
        params={"entity_id": str(seed.other_only_entity.id)},
    )
    own_entity = _get(
        seed,
        f"/api/v1/projects/{seed.project.id}/facts",
        params={"entity_id": str(seed.issuer.id)},
    )

    assert other_only.status_code == 200
    assert other_only.json()["total"] == 0
    assert other_only.json()["items"] == []
    assert own_entity.status_code == 200
    assert own_entity.json()["total"] == 1
    item = own_entity.json()["items"][0]
    assert item["subject"]["id"] == str(seed.issuer.id)
    assert item["model"] == "fake-llm"
    assert item["prompt_version"] == "v1"


def test_list_facts_document_from_another_project_is_empty(owner_engine: Engine) -> None:
    seed = _seed(owner_engine)

    response = _get(
        seed,
        f"/api/v1/projects/{seed.project.id}/facts",
        params={"document_id": str(seed.other_doc.id)},
    )

    assert response.status_code == 200
    assert response.json()["total"] == 0


def test_ac3_file_page_parameter_appends_fragment(owner_engine: Engine, presign_spy: dict[str, Any]) -> None:
    seed = _seed(owner_engine)

    response = _get(
        seed,
        f"/api/v1/projects/{seed.project.id}/documents/{seed.public_doc.id}/file",
        params={"page": 5},
    )

    assert response.status_code == 200
    assert response.json()["url"].endswith("#page=5")
    assert presign_spy["bucket"] == "docs-public"
    assert presign_spy["ttl"] == timedelta(minutes=10)


def test_ac4_cross_issuer_lookup_is_not_implemented_in_m1(owner_engine: Engine) -> None:
    seed = _seed(owner_engine)

    response = _get(seed, f"/api/v1/entities/{uuid.uuid4()}/issuers")

    assert response.status_code == 501
    assert response.json()["code"] == "NOT_IMPLEMENTED"


def test_missing_page_on_file_returns_page_not_found(
    owner_engine: Engine, presign_spy: dict[str, Any]
) -> None:
    seed = _seed(owner_engine)

    response = _get(
        seed,
        f"/api/v1/projects/{seed.project.id}/documents/{seed.public_doc.id}/file",
        params={"page": 99},
    )

    assert response.status_code == 404
    assert response.json()["code"] == "PAGE_NOT_FOUND"
    assert presign_spy == {}


def test_missing_page_returns_page_not_found(owner_engine: Engine) -> None:
    seed = _seed(owner_engine)

    response = _get(
        seed,
        f"/api/v1/projects/{seed.project.id}/documents/{seed.public_doc.id}/pages/99",
    )

    assert response.status_code == 404
    assert response.json()["code"] == "PAGE_NOT_FOUND"


def test_list_documents_returns_contract_shape_and_attention_count(owner_engine: Engine) -> None:
    seed = _seed(owner_engine)

    response = _get_as_member(seed, f"/api/v1/projects/{seed.project.id}/documents")

    assert response.status_code == 200
    items = {item["id"]: item for item in response.json()}
    assert set(items) == {str(seed.public_doc.id), str(seed.private_doc.id)}
    assert items[str(seed.public_doc.id)]["pages_needing_attention"] == 1
    assert items[str(seed.private_doc.id)]["pages_needing_attention"] == 0
    assert items[str(seed.private_doc.id)]["inquiry_round"] == 2
    assert set(items[str(seed.public_doc.id)]) == {
        "id",
        "source",
        "doc_type",
        "title",
        "published_at",
        "inquiry_round",
        "page_count",
        "parse_status",
        "is_synthetic",
        "sha256",
        "pages_needing_attention",
    }


def test_get_page_returns_text_and_parse_metadata(owner_engine: Engine) -> None:
    seed = _seed(owner_engine)

    response = _get(
        seed,
        f"/api/v1/projects/{seed.project.id}/documents/{seed.public_doc.id}/pages/2",
    )

    assert response.status_code == 200
    body = response.json()
    assert body["document_id"] == str(seed.public_doc.id)
    assert body["page_no"] == 2
    assert body["text"] == "page 2"
    assert body["status"] == "low_confidence"
    assert body["text_source"] == "text_layer"
    assert body["parser"] == "pymupdf"
    assert body["image_url"] is None


def test_graph_route_forwards_to_graph_service(owner_engine: Engine, monkeypatch: pytest.MonkeyPatch) -> None:
    seed = _seed(owner_engine)
    captured: dict[str, Any] = {}

    class FakeGraphClient:
        def project_subgraph(
            self, project_id: uuid.UUID, depth: int = 3, include_weak: bool = True
        ) -> Subgraph:
            captured.update(project_id=project_id, depth=depth, include_weak=include_weak)
            return Subgraph(nodes=[], edges=[], backend=GraphBackend("pg_snapshot"), truncated=False)

        def get_edge(self, project_id: uuid.UUID, edge_key: str) -> EdgeEvidence:
            captured.update(project_id=project_id, edge_key=edge_key)
            edge = GraphEdgeOut(
                edge_key=edge_key,
                rel_type=RelType("HOLDS"),
                src=seed.issuer.id,
                dst=seed.edge_neighbor.id,
                strength=EdgeStrength("strong"),
                provider=Provider("document"),
                props={"ratio": "0.500000"},
            )
            return EdgeEvidence(edge=edge, facts=[], registry=[])

    class FakeInternal:
        def __init__(self, principal: Any) -> None:
            self.graph = FakeGraphClient()

        def __enter__(self) -> FakeInternal:
            return self

        def __exit__(self, *exc_info: object) -> None:
            return None

    monkeypatch.setattr(graph_module, "Internal", FakeInternal)

    graph_response = _get(
        seed, f"/api/v1/projects/{seed.project.id}/graph", params={"depth": 2, "include_weak": "false"}
    )
    edge_response = _get(
        seed,
        f"/api/v1/projects/{seed.project.id}/graph/edges/{seed.edge.edge_key}",
    )

    assert graph_response.status_code == 200
    assert graph_response.json()["backend"] == "pg_snapshot"
    assert captured["depth"] == 2
    assert captured["include_weak"] is False
    assert edge_response.status_code == 200
    assert edge_response.json()["edge"]["edge_key"] == seed.edge.edge_key
    assert captured["edge_key"] == seed.edge.edge_key


def test_private_document_requires_project_membership(
    owner_engine: Engine, presign_spy: dict[str, Any]
) -> None:
    seed = _seed(owner_engine)
    sub = f"membership-{uuid.uuid4().hex}"
    token = make_dev_token(sub=sub, org_code=seed.org.code, roles=["analyst"], groups=["g1"])
    headers = {"Authorization": f"Bearer {token}"}
    base = f"/api/v1/projects/{seed.project.id}"
    with _client() as client:
        # Authentication creates the local user. Public project access does not require membership.
        public = client.get(f"{base}/documents/{seed.public_doc.id}/file", headers=headers)
        assert public.status_code == 200
        presign_spy.clear()
        denied = client.get(f"{base}/documents/{seed.private_doc.id}/file", headers=headers)
        assert denied.status_code == 403
        assert not presign_spy
        listed = client.get(f"{base}/documents", headers=headers)
        assert listed.status_code == 200
        assert str(seed.public_doc.id) in {item["id"] for item in listed.json()}
        assert str(seed.private_doc.id) not in {item["id"] for item in listed.json()}
        with owner_engine.begin() as conn:
            conn.execute(text("SELECT set_config('app.org_id', :org, true)"), {"org": str(seed.org.id)})
            user_id = conn.execute(
                text("SELECT id FROM users WHERE keycloak_sub = :sub"), {"sub": sub}
            ).scalar_one()
            conn.execute(
                text(
                    "INSERT INTO project_members (org_id, project_id, user_id, member_role, created_by, updated_by) VALUES (:org, :project, :user, 'analyst', 'test', 'test')"
                ),
                {"org": seed.org.id, "project": seed.project.id, "user": user_id},
            )
        allowed = client.get(f"{base}/documents/{seed.private_doc.id}/file", headers=headers)
        assert allowed.status_code == 200
        assert presign_spy["bucket"] == f"private-{seed.org.id}"
