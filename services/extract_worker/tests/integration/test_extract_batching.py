"""X17: batched extraction calls, split-on-invalid, re-extraction replaces facts, latest prospectus only."""

from __future__ import annotations

import datetime
import uuid

import pytest
from sqlalchemy import update

from nexus_common.context import task_context
from nexus_common.db import session_scope
from nexus_common.errors import NexusError
from nexus_common.llm.testing import FakeLLM
from nexus_common.models import Document
from nexus_extract_worker import tasks
from nexus_extract_worker.repo import contracts
from nexus_extract_worker.repo.resolution import load_project_facts

pytestmark = pytest.mark.integration

COMPANY = "发行人甲股份有限公司"
SENTENCES = [
    "张伟担任发行人甲股份有限公司董事。",
    "李四担任发行人甲股份有限公司监事。",
    "王五担任发行人甲股份有限公司财务总监。",
]
# One paragraph per sentence -> with a tiny slice budget every sentence becomes its own slice.
PAGE_TEXT = "\n\n".join(SENTENCES)


def _officer(name: str, position: str, positions: list[str]) -> dict:
    return {
        "kind": "officer",
        "payload": {
            "person_name": name,
            "company_name": COMPANY,
            "positions": positions,
            "position_text": position,
        },
        "quote": f"{name}担任{COMPANY}{position}",
        "page_start": 1,
        "page_end": 1,
    }


def _run(org_id: uuid.UUID, project_id: uuid.UUID, document_id: uuid.UUID) -> dict:
    return tasks.extract_document.run(
        org_id=str(org_id),
        actor="svc:extract-worker",
        project_id=str(project_id),
        run_no=1,
        trace_id="test-trace",
        document_id=str(document_id),
    )


@pytest.fixture
def tiny_slices(monkeypatch: pytest.MonkeyPatch) -> None:
    """Slice budget of 20 tokens: the three sentences become three slices."""
    model, _ = contracts.extract_route()
    monkeypatch.setattr(tasks.contracts, "extract_route", lambda: (model, 20))


def _setup(seed) -> tuple[uuid.UUID, uuid.UUID, uuid.UUID]:
    org_id = seed.org()
    project_id = seed.project(org_id)
    document_id = seed.document(org_id, project_id, public=True)
    seed.section(org_id, document_id, kind="officers", pages={1: PAGE_TEXT}, public=True)
    return org_id, project_id, document_id


def test_three_slices_go_out_in_one_call_and_all_facts_keep_their_pages(seed, tiny_slices) -> None:
    org_id, project_id, document_id = _setup(seed)
    response = {
        "facts": [
            _officer("张伟", "董事", ["director"]),
            _officer("李四", "监事", ["supervisor"]),
            _officer("王五", "财务总监", ["cfo"]),
        ]
    }
    with FakeLLM.installed() as fake:
        fake.add("extract", response)
        result = _run(org_id, project_id, document_id)

    assert len(fake.calls) == 1
    user = fake.calls[0]["messages"][1]["content"]
    assert user.count('"page_start"') == 3  # three slices in one request
    assert result["facts_total"] == 3
    assert result["facts_verified"] == 3


def test_unusable_batch_is_split_and_retried(seed, tiny_slices) -> None:
    org_id, project_id, document_id = _setup(seed)
    with FakeLLM.installed() as fake:
        fake.add("extract", "not json")  # first attempt
        fake.add("extract", "still not json")  # schema repair retry -> LLM_OUTPUT_INVALID
        fake.add("extract", {"facts": [_officer("张伟", "董事", ["director"])]})  # first half
        fake.add("extract", {"facts": [_officer("李四", "监事", ["supervisor"])]})  # second half
        result = _run(org_id, project_id, document_id)

    assert len(fake.calls) == 4
    assert result["facts_total"] == 2


def test_single_slice_that_stays_unusable_still_fails(seed) -> None:
    org_id, project_id, document_id = _setup(seed)
    with FakeLLM.installed() as fake:
        fake.add("extract", "not json")
        with pytest.raises(NexusError, match="LLM_OUTPUT_INVALID"):
            _run(org_id, project_id, document_id)


def test_new_prompt_version_replaces_older_facts(seed, monkeypatch: pytest.MonkeyPatch) -> None:
    org_id, project_id, document_id = _setup(seed)
    with FakeLLM.installed() as fake:
        fake.add("extract", {"facts": [_officer("张伟", "董事", ["director"])]})
        _run(org_id, project_id, document_id)
    assert [f.payload["person_name"] for f in seed.facts(org_id, document_id)] == ["张伟"]

    monkeypatch.setattr(tasks, "PROMPT_VERSION", "v9")
    monkeypatch.setattr(tasks.contracts, "prompt_text", lambda kind, version: f"{kind} prompt")
    with FakeLLM.installed() as fake:
        fake.add("extract", {"facts": [_officer("李四", "监事", ["supervisor"])]})
        _run(org_id, project_id, document_id)

    assert [f.payload["person_name"] for f in seed.facts(org_id, document_id)] == ["李四"]


def test_facts_of_superseded_prospectus_versions_are_not_resolved(seed) -> None:
    org_id = seed.org()
    project_id = seed.project(org_id)
    old_doc = seed.document(org_id, project_id, public=True)
    new_doc = seed.document(org_id, project_id, public=True)
    with task_context(None, "svc:test"), session_scope(None) as session:
        for doc_id, day in ((old_doc, 1), (new_doc, 20)):
            session.execute(
                update(Document).where(Document.id == doc_id).values(published_at=datetime.date(2026, 4, day))
            )
    for doc_id in (old_doc, new_doc):
        seed.section(org_id, doc_id, kind="officers", pages={1: PAGE_TEXT}, public=True)
        with FakeLLM.installed() as fake:
            fake.add("extract", {"facts": [_officer("张伟", "董事", ["director"])]})
            _run(org_id, project_id, doc_id)

    with session_scope(org_id) as session:
        documents = {fact.document_id for fact in load_project_facts(session, project_id)}
    assert documents == {new_doc}


def test_candidate_whose_two_keys_resolve_to_one_entity_is_skipped(seed) -> None:
    """Real project 1004348: two resolution keys merged onto one existing entity broke entity_candidates CHECK."""
    from types import SimpleNamespace

    org_id = seed.org()
    same = uuid.uuid4()
    resolution = SimpleNamespace(
        candidates=[
            SimpleNamespace(entity_a_key="person:a", entity_b_key="person:b", kind="possibly_same_person")
        ]
    )
    created = tasks._persist_candidates(
        resolution,  # type: ignore[arg-type]
        entity_ids={"person:a": same, "person:b": same},
        private_keys=set(),
        fact_ids={},
        org_id=org_id,
    )
    assert created == 0
