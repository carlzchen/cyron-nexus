"""T16 acceptance: resolve_project links facts to entities and sets the issuer entity."""

from __future__ import annotations

import pytest

from nexus_common.llm.testing import FakeLLM
from nexus_extract_worker.tasks import extract_document, resolve_project

pytestmark = pytest.mark.integration

COMPANY = "山东天岳先进科技股份有限公司"
PAGE_TEXT = f"张伟担任{COMPANY}董事。张伟持有{COMPANY}10.00%的股份。"


def test_ac3_resolve_project_backfills_facts_and_sets_issuer(seed) -> None:
    org_id = seed.org()
    project_id = seed.project(org_id, title=COMPANY)
    document_id = seed.document(org_id, project_id, public=True)
    seed.section(
        org_id,
        document_id,
        kind="officers",
        pages={1: PAGE_TEXT},
        public=True,
        title="董事、监事、高级管理人员",
    )

    with FakeLLM.installed() as fake:
        fake.add(
            "extract",
            {
                "facts": [
                    {
                        "kind": "officer",
                        "payload": {
                            "person_name": "张伟",
                            "company_name": COMPANY,
                            "positions": ["director"],
                            "position_text": "董事",
                        },
                        "quote": f"张伟担任{COMPANY}董事",
                        "page_start": 1,
                        "page_end": 1,
                    }
                ]
            },
        )
        extracted = extract_document.run(
            org_id=str(org_id),
            actor="svc:extract-worker",
            project_id=str(project_id),
            run_no=1,
            trace_id="test-trace",
            document_id=str(document_id),
        )
    assert extracted["facts_total"] == 1

    result = resolve_project.run(
        org_id=str(org_id),
        actor="svc:extract-worker",
        project_id=str(project_id),
        run_no=1,
        trace_id="test-trace",
    )

    facts = seed.facts(org_id, document_id)
    assert len(facts) == 1
    fact = facts[0]
    assert fact.subject_entity_id is not None
    assert fact.object_entity_id is not None
    assert fact.subject_entity_id != fact.object_entity_id

    project = seed.project_row(org_id, project_id)
    assert project.issuer_entity_id == fact.object_entity_id

    public_entities = seed.all_entities(org_id, public=True)
    by_id = {entity.id: entity for entity in public_entities}
    subject = by_id[fact.subject_entity_id]
    issuer = by_id[project.issuer_entity_id]
    assert subject.kind == "person"
    assert subject.name == "张伟"
    assert subject.person_scope_key == project.issuer_key
    assert issuer.kind == "company"
    assert issuer.name == COMPANY
    assert issuer.org_id is None

    assert result["facts_linked"] == 1
    assert result["entities_matched"] == 0
    assert result["entities_created"] >= 2
    assert result["degraded_level"] == 0


def test_resolve_project_is_idempotent_when_facts_are_unchanged(seed) -> None:
    org_id = seed.org()
    project_id = seed.project(org_id, title=COMPANY)
    document_id = seed.document(org_id, project_id, public=True)
    seed.section(org_id, document_id, kind="officers", pages={1: PAGE_TEXT}, public=True)

    with FakeLLM.installed() as fake:
        fake.add(
            "extract",
            {
                "facts": [
                    {
                        "kind": "officer",
                        "payload": {
                            "person_name": "张伟",
                            "company_name": COMPANY,
                            "positions": ["director"],
                            "position_text": "董事",
                        },
                        "quote": f"张伟担任{COMPANY}董事",
                        "page_start": 1,
                        "page_end": 1,
                    }
                ]
            },
        )
        extract_document.run(
            org_id=str(org_id),
            actor="svc:extract-worker",
            project_id=str(project_id),
            run_no=1,
            trace_id="test-trace",
            document_id=str(document_id),
        )

    first = resolve_project.run(
        org_id=str(org_id),
        actor="svc:extract-worker",
        project_id=str(project_id),
        run_no=1,
        trace_id="test-trace",
    )
    entity_count = len(seed.all_entities(org_id, public=True))
    second = resolve_project.run(
        org_id=str(org_id),
        actor="svc:extract-worker",
        project_id=str(project_id),
        run_no=1,
        trace_id="test-trace",
    )

    assert len(seed.all_entities(org_id, public=True)) == entity_count
    assert second["entities_created"] == 0
    assert second["entities_matched"] == first["entities_matched"] + first["entities_created"]
    assert seed.project_row(org_id, project_id).issuer_entity_id is not None


def test_kyb_resolves_private_fact_without_replacing_subject(seed) -> None:
    import uuid

    from sqlalchemy import select

    from nexus_common.context import task_context
    from nexus_common.db import session_scope
    from nexus_common.models import Entity, ExtractionRun, Fact, Project

    org_id = seed.org()
    project_id = seed.project(org_id, title="私有合同对方")
    document_id = seed.document(org_id, project_id, public=False, doc_type="contract")
    with task_context(org_id, "svc:test"), session_scope(org_id) as session:
        root = Entity(
            org_id=org_id,
            kind="company",
            name="指定核查主体",
            attrs={},
            created_by="svc:test",
            updated_by="svc:test",
        )
        session.add(root)
        session.flush()
        root_id = root.id
        project = session.get(Project, project_id)
        assert project is not None
        project.scenario = "kyb"
        project.exchange = None
        project.board = None
        project.external_ref = None
        project.issuer_key = f"kyb:{uuid.uuid4().hex[:18].upper()}"
        project.issuer_entity_id = root_id
        run = ExtractionRun(
            org_id=org_id,
            project_id=project_id,
            document_id=document_id,
            fact_kind="contract_term",
            model="local",
            prompt_version="v1",
            status="succeeded",
            created_by="svc:test",
            updated_by="svc:test",
        )
        session.add(run)
        session.flush()
        fact = Fact(
            org_id=org_id,
            document_id=document_id,
            extraction_run_id=run.id,
            kind="contract_term",
            payload={"counterparty_name": "私有合同对方", "signatory": "私有签署人"},
            quote="私有合同",
            page_start=1,
            page_end=1,
            verify_status="verified",
            merge_key=f"private-{uuid.uuid4()}",
            created_by="svc:test",
            updated_by="svc:test",
        )
        session.add(fact)
        session.flush()
        fact_id = fact.id
    result = resolve_project.run(
        org_id=str(org_id), actor="svc:test", project_id=str(project_id), run_no=1, trace_id="test"
    )
    assert result["facts_linked"] == 1
    with session_scope(org_id) as session:
        project = session.get(Project, project_id)
        fact = session.get(Fact, fact_id)
        assert project is not None
        assert fact is not None
        assert project.issuer_entity_id == root_id
        assert fact.subject_entity_id is not None
        subject = session.get(Entity, fact.subject_entity_id)
        assert subject is not None
        assert subject.org_id == org_id
    with session_scope(None) as session:
        assert session.scalar(select(Entity.id).where(Entity.name == "私有合同对方")) is None
    with task_context(org_id, "svc:test"), session_scope(org_id) as session:
        fact = session.get(Fact, fact_id)
        assert fact is not None
        fact.payload = {"counterparty_name": "修正后的合同对方", "signatory": "私有签署人"}
    resolve_project.run(
        org_id=str(org_id), actor="svc:test", project_id=str(project_id), run_no=1, trace_id="test"
    )
    with session_scope(org_id) as session:
        project = session.get(Project, project_id)
        fact = session.get(Fact, fact_id)
        assert project is not None
        assert project.issuer_entity_id == root_id
        assert fact is not None
        assert fact.subject_entity_id is not None
        subject = session.get(Entity, fact.subject_entity_id)
        assert subject is not None
        assert subject.name == "修正后的合同对方"
