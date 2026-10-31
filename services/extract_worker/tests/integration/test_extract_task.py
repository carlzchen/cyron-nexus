"""T16 acceptance: extract_document writes verified/unverified facts and is idempotent per kind."""

from __future__ import annotations

import pytest
from loguru import logger

from nexus_common.llm.testing import FakeLLM
from nexus_extract_worker.tasks import extract_document

pytestmark = pytest.mark.integration

PAGE_TEXT = (
    "张伟担任发行人甲股份有限公司董事。"
    "李四担任发行人甲股份有限公司监事。"
    "王五担任发行人甲股份有限公司财务总监。"
)
COMPANY = "发行人甲股份有限公司"


def _officer(name: str, position: str, positions: list[str], quote: str, page: int = 1) -> dict:
    return {
        "kind": "officer",
        "payload": {
            "person_name": name,
            "company_name": COMPANY,
            "positions": positions,
            "position_text": position,
        },
        "quote": quote,
        "page_start": page,
        "page_end": page,
    }


def _run(seed, org_id, project_id, document_id):
    return extract_document.run(
        org_id=str(org_id),
        actor="svc:extract-worker",
        project_id=str(project_id),
        run_no=1,
        trace_id="test-trace",
        document_id=str(document_id),
    )


def _setup(seed) -> tuple[object, object, object]:
    org_id = seed.org()
    project_id = seed.project(org_id)
    document_id = seed.document(org_id, project_id, public=True)
    seed.section(org_id, document_id, kind="officers", pages={1: PAGE_TEXT}, public=True)
    return org_id, project_id, document_id


def test_ac1_two_verified_and_one_unverified_fact_are_written(seed) -> None:
    org_id, project_id, document_id = _setup(seed)

    response = {
        "facts": [
            _officer(
                "张伟",
                "董事",
                ["director"],
                "张伟担任发行人甲股份有限公司董事",
            ),
            _officer(
                "李四",
                "监事",
                ["supervisor"],
                "李四担任发行人甲股份有限公司监事",
            ),
            _officer(
                "王五",
                "财务总监",
                ["cfo"],
                "王五从未担任任何职务",
            ),
        ]
    }

    with FakeLLM.installed() as fake:
        fake.add("extract", response)
        result = _run(seed, org_id, project_id, document_id)

    facts = seed.facts(org_id, document_id)
    assert len(facts) == 3
    assert result["facts_total"] == 3
    assert result["facts_verified"] == 2
    assert result["facts_unverified"] == 1
    assert sorted(fact.verify_status for fact in facts) == ["unverified", "verified", "verified"]
    assert [fact.page_start for fact in facts] == [1, 1, 1]


def test_ac2_same_document_kind_and_prompt_version_is_skipped(seed) -> None:
    org_id, project_id, document_id = _setup(seed)
    response = {
        "facts": [
            _officer(
                "张伟",
                "董事",
                ["director"],
                "张伟担任发行人甲股份有限公司董事",
            )
        ]
    }

    with FakeLLM.installed() as fake:
        fake.add("extract", response)
        first = _run(seed, org_id, project_id, document_id)
        calls_after_first = len(fake.calls)
        second = _run(seed, org_id, project_id, document_id)

    assert first["facts_total"] == 1
    assert len(fake.calls) == calls_after_first == 1
    # Only the officer run saw chunks; zero-chunk kinds are redone (no LLM call) so a document
    # reclassified or re-sectioned later still gets extracted.
    assert second["runs"] == first["runs"] - 1
    assert second["facts_total"] == 0
    assert len(seed.facts(org_id, document_id)) == 1


def test_ac4_fact_with_payload_violating_facts_schema_is_dropped(seed) -> None:
    org_id, project_id, document_id = _setup(seed)
    valid = _officer(
        "张伟",
        "董事",
        ["director"],
        "张伟担任发行人甲股份有限公司董事",
    )
    invalid = {
        "kind": "officer",
        "payload": {
            "person_name": "李四",
            "company_name": COMPANY,
            # positions / position_text are required by facts.schema.json#/$defs/officer
        },
        "quote": "李四担任发行人甲股份有限公司监事",
        "page_start": 1,
        "page_end": 1,
    }

    messages: list[str] = []
    sink_id = logger.add(lambda message: messages.append(str(message)), level="WARNING")
    try:
        with FakeLLM.installed() as fake:
            fake.add("extract", {"facts": [valid, invalid]})
            result = _run(seed, org_id, project_id, document_id)
    finally:
        logger.remove(sink_id)

    facts = seed.facts(org_id, document_id)
    assert result["facts_total"] == 1
    assert len(facts) == 1
    assert facts[0].payload["person_name"] == "张伟"
    assert any("dropping officer fact with invalid payload" in message for message in messages)


def test_edge_document_without_relevant_section_yields_zero_facts(seed) -> None:
    org_id = seed.org()
    project_id = seed.project(org_id)
    document_id = seed.document(org_id, project_id, public=True)
    seed.section(org_id, document_id, kind="history_restructuring", pages={1: PAGE_TEXT}, public=True)

    with FakeLLM.installed() as fake:
        result = _run(seed, org_id, project_id, document_id)

    assert result["facts_total"] == 0
    assert result["facts_verified"] == 0
    assert fake.calls == []
    assert seed.facts(org_id, document_id) == []
