"""Integration tests for registry.enrich_project (T17 AC4: only candidate entities are queried)."""

from __future__ import annotations

import uuid
from types import SimpleNamespace
from typing import Any

import pytest

import nexus_registry.service.enrich as enrich_module
from nexus_common.db import Repository, reset_engine, session_scope
from nexus_common.models import Document, Entity, ExtractionRun, Fact, Project, ProjectDocument, ProjectGroup
from nexus_registry.tasks import enrich_project

pytestmark = pytest.mark.integration


class ProjectGroupRepo(Repository[ProjectGroup]):
    model = ProjectGroup


class EntityRepo(Repository[Entity]):
    model = Entity


class ProjectRepo(Repository[Project]):
    model = Project


class DocumentRepo(Repository[Document]):
    model = Document


class ExtractionRunRepo(Repository[ExtractionRun]):
    model = ExtractionRun


class ProjectDocumentRepo(Repository[ProjectDocument]):
    model = ProjectDocument


class FactRepo(Repository[Fact]):
    model = Fact


@pytest.fixture(scope="module", autouse=True)
def _fresh_engine(pg_urls: dict[str, str]) -> None:
    reset_engine()
    yield
    reset_engine()


@pytest.fixture
def project_factory(pg_urls: dict[str, str], org_id: uuid.UUID) -> Any:
    """Create a project with one public prospectus and return its ids."""

    def make() -> dict[str, Any]:
        suffix = uuid.uuid4().hex[:8]
        name = f"发行人-{suffix}"
        with session_scope(org_id) as session:
            group = ProjectGroupRepo(session).add(org_id=org_id, code=f"g-{suffix}", name=f"组-{suffix}")
            group_id = group.id
        with session_scope(None) as session:
            issuer = EntityRepo(session).add(
                kind="company", name=name, uscc=f"91310000{suffix.upper()[:6]}ABCD"
            )
            issuer_id = issuer.id
        with session_scope(org_id) as session:
            project = ProjectRepo(session).add(
                org_id=org_id,
                group_id=group_id,
                scenario="cn_ipo",
                exchange="sse",
                issuer_key=f"sse:{suffix}",
                title=f"项目-{suffix}",
                issuer_entity_id=issuer_id,
            )
            project_id = project.id
        with session_scope(None) as session:
            document = DocumentRepo(session).add(
                source="sse",
                doc_type="prospectus_filing",
                title=f"招股书-{suffix}",
                object_key=f"public/{suffix}.pdf",
                sha256=uuid.uuid4().hex + uuid.uuid4().hex,
                mime_type="application/pdf",
                parse_status="parsed",
            )
            document_id = document.id
        with session_scope(org_id) as session:
            run = ExtractionRunRepo(session).add(
                org_id=org_id,
                project_id=project_id,
                document_id=document_id,
                fact_kind="mixed",
                model="fake",
                prompt_version="v1",
                status="succeeded",
            )
            run_id = run.id
            ProjectDocumentRepo(session).add(org_id=org_id, project_id=project_id, document_id=document_id)
        return {
            "project_id": project_id,
            "issuer_id": issuer_id,
            "issuer_name": name,
            "document_id": document_id,
            "run_id": run_id,
        }

    return make


def _entity(name: str) -> uuid.UUID:
    with session_scope(None) as session:
        entity = EntityRepo(session).add(kind="company", name=name)
        return entity.id


def _fact(
    *,
    context: dict[str, Any],
    kind: str,
    payload: dict[str, Any],
    subject: uuid.UUID,
    target: uuid.UUID | None = None,
) -> None:
    with session_scope(None) as session:
        FactRepo(session).add(
            org_id=None,
            document_id=context["document_id"],
            extraction_run_id=context["run_id"],
            kind=kind,
            payload=payload,
            quote="测试引用",
            page_start=1,
            page_end=1,
            verify_status="verified",
            merge_key=f"{kind}:{uuid.uuid4().hex}",
            subject_entity_id=subject,
            object_entity_id=target,
        )


def _money() -> dict[str, str]:
    return {"value": "1000000", "currency": "CNY", "unit_text": "元"}


def test_ac4_enrich_only_queries_top5_customers_suppliers_and_5pct_shareholders(
    pg_urls: dict[str, str],
    org_id: uuid.UUID,
    project_factory: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    context = project_factory()
    issuer_id = context["issuer_id"]

    customer_top = _entity(f"客户第一-{uuid.uuid4().hex[:6]}")
    customer_rank6 = _entity(f"客户第六-{uuid.uuid4().hex[:6]}")
    supplier_top = _entity(f"供应商第五-{uuid.uuid4().hex[:6]}")
    holder_five_pct = _entity(f"大股东-{uuid.uuid4().hex[:6]}")
    holder_three_pct = _entity(f"小股东-{uuid.uuid4().hex[:6]}")
    unrelated = _entity(f"无关公司-{uuid.uuid4().hex[:6]}")

    _fact(
        context=context,
        kind="top_customer",
        payload={
            "counterparty_name": "客户第一",
            "year": 2024,
            "amount": _money(),
            "is_natural_person": False,
            "rank": 1,
        },
        subject=customer_top,
    )
    _fact(
        context=context,
        kind="top_customer",
        payload={
            "counterparty_name": "客户第六",
            "year": 2024,
            "amount": _money(),
            "is_natural_person": False,
            "rank": 6,
        },
        subject=customer_rank6,
    )
    _fact(
        context=context,
        kind="top_supplier",
        payload={
            "counterparty_name": "供应商第五",
            "year": 2024,
            "amount": _money(),
            "is_natural_person": False,
            "rank": 5,
        },
        subject=supplier_top,
    )
    _fact(
        context=context,
        kind="shareholder",
        payload={
            "holder_name": "大股东",
            "holder_type": "company",
            "company_name": context["issuer_name"],
            "ratio": {"value": "0.10"},
            "is_direct": True,
        },
        subject=holder_five_pct,
        target=issuer_id,
    )
    _fact(
        context=context,
        kind="shareholder",
        payload={
            "holder_name": "小股东",
            "holder_type": "company",
            "company_name": context["issuer_name"],
            "ratio": {"value": "0.03"},
            "is_direct": True,
        },
        subject=holder_three_pct,
        target=issuer_id,
    )

    # A fact on a different project's document must not make `unrelated` a candidate here.
    other = project_factory()
    other_customer = _entity(f"其他项目客户-{uuid.uuid4().hex[:6]}")
    _fact(
        context=other,
        kind="top_customer",
        payload={
            "counterparty_name": "其他项目客户",
            "year": 2023,
            "amount": _money(),
            "is_natural_person": False,
            "rank": 1,
        },
        subject=other_customer,
    )

    calls: list[uuid.UUID] = []

    def fake_lookup(**kwargs: Any) -> Any:
        calls.append(kwargs["entity_id"])
        return SimpleNamespace(
            results=[SimpleNamespace(from_cache=False)],
            skipped=[SimpleNamespace(provider=SimpleNamespace(root="qcc_mcp"))],
        )

    monkeypatch.setattr(enrich_module, "lookup", fake_lookup)

    result = enrich_project.apply(
        kwargs={
            "org_id": str(org_id),
            "actor": "svc:test",
            "project_id": str(context["project_id"]),
            "run_no": 1,
            "trace_id": "a" * 32,
        }
    ).get()

    assert result["candidates"] == 3
    assert result["looked_up"] == 3
    assert result["facts_written"] == 3
    assert result["skipped"] == {"qcc_mcp": 3}
    assert result["degraded_level"] == 0
    assert sorted(calls, key=str) == sorted([customer_top, supplier_top, holder_five_pct], key=str)
    assert customer_rank6 not in calls
    assert holder_three_pct not in calls
    assert unrelated not in calls
    assert other_customer not in calls
