"""T62 案件内问答：改写、主体识别、混合检索、RRF、rerank、引用逐字校验。

Every acceptance criterion and edge case of the task entry has a test here.  The suite is fully
offline: container-backed loaders are replaced with in-memory fakes and the LLM is FakeLLM.
"""

from __future__ import annotations

import uuid
from collections.abc import Sequence
from dataclasses import dataclass, field
from typing import Any

import pytest
from fastapi.testclient import TestClient

import nexus_common.llm as llm_module
from nexus_agent.routers import qa as qa_router
from nexus_agent.service import qa
from nexus_common import degrade
from nexus_common.auth import Principal, internal_principal
from nexus_common.errors import NexusError
from nexus_common.http import create_service_app
from nexus_common.llm import FakeLLM, set_document_org_lookup

ORG = uuid.uuid4()
USER = uuid.uuid4()
PROJECT = uuid.uuid4()
SESSION = uuid.uuid4()


@dataclass
class FakeProject:
    id: uuid.UUID = PROJECT
    org_id: uuid.UUID = ORG
    status: str = "reviewing"


@dataclass
class FakeSession:
    id: uuid.UUID = SESSION
    project_id: uuid.UUID = PROJECT
    user_id: uuid.UUID = USER


@dataclass
class Recorder:
    turns: list[qa.HistoryTurn] = field(default_factory=list)
    saved: list[tuple[str, Any]] = field(default_factory=list)


@pytest.fixture(autouse=True)
def offline(monkeypatch: pytest.MonkeyPatch) -> None:
    """No database/Redis/model-server/network in unit tests; FakeLLM only."""
    degrade.reset()
    set_document_org_lookup(lambda _document_id: None)
    # The gate runs this file after integration tests that leave the shared "deepseek" breaker open in
    # Redis; keep the QA suite hermetic so AC4 measures only the reranker degradation (L1).
    monkeypatch.setattr(llm_module, "_call_through_breaker", lambda _name, fn: fn())
    monkeypatch.setattr(degrade, "current_level", lambda _org_id: 0)
    monkeypatch.setattr(qa, "load_history", lambda _session_id, _limit=6: [])
    monkeypatch.setattr(qa, "append_history", lambda _session_id, _turn: None)
    monkeypatch.setattr(qa, "load_entity_aliases", lambda _project_id, _org_id: [])
    monkeypatch.setattr(qa, "search_facts", lambda *_args, **_kwargs: [])
    monkeypatch.setattr(qa, "bm25_search", lambda *_args, **_kwargs: [])
    monkeypatch.setattr(qa, "dense_search", lambda *_args, **_kwargs: [])
    monkeypatch.setattr(qa, "load_page_text", lambda *_args, **_kwargs: "")
    monkeypatch.setattr(qa, "save_turn", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(
        qa,
        "_rerank_scores",
        lambda _query, passages: [1.0 - index * 0.1 for index in range(len(passages))],
    )
    yield
    set_document_org_lookup(None)
    degrade.reset()


def _chunks() -> tuple[qa.ChunkHit, ...]:
    document = uuid.uuid4()
    return (
        qa.ChunkHit(
            chunk_id=uuid.uuid4(),
            document_id=document,
            page_start=12,
            page_end=12,
            text="发行人主要客户为华光新材，报告期各期销售占比分别为 12.3%、14.1%。",
        ),
        qa.ChunkHit(
            chunk_id=uuid.uuid4(),
            document_id=document,
            page_start=33,
            page_end=33,
            text="华光新材与发行人之间不存在关联关系，亦不存在其他利益安排。",
        ),
        qa.ChunkHit(
            chunk_id=uuid.uuid4(),
            document_id=document,
            page_start=44,
            page_end=44,
            text="发行人关联方清单未包含华光新材。",
        ),
    )


def _install_retrieval(monkeypatch: pytest.MonkeyPatch) -> tuple[qa.ChunkHit, ...]:
    chunks = _chunks()
    monkeypatch.setattr(qa, "bm25_search", lambda *_args, **_kwargs: list(chunks))
    monkeypatch.setattr(qa, "dense_search", lambda *_args, **_kwargs: [chunks[1], chunks[0]])
    page_text = "\n".join(chunk.text for chunk in chunks)
    monkeypatch.setattr(qa, "load_page_text", lambda *_args, **_kwargs: page_text)
    return chunks


# --------------------------------------------------------------------------- AC1


def test_answer_has_verified_citations(monkeypatch: pytest.MonkeyPatch) -> None:
    """AC1: every citation carries document_id + page and its quote is verbatim on that page."""
    chunks = _install_retrieval(monkeypatch)
    page_text = "\n".join(chunk.text for chunk in chunks)
    recorder = Recorder()
    monkeypatch.setattr(qa, "save_turn", lambda *args, **kwargs: recorder.saved.append((args[2], args[3])))
    monkeypatch.setattr(qa, "append_history", lambda _session_id, turn: recorder.turns.append(turn))

    with FakeLLM.installed() as fake:
        fake.add(
            "qa",
            {
                "sentences": [
                    {
                        "text": "华光新材是发行人的主要客户。",
                        "evidence_id": "E1",
                        "quote": "发行人主要客户为华光新材",
                    }
                ]
            },
        )
        result = qa.answer(FakeProject(), FakeSession(), "第一大客户和发行人有关联吗")

    assert result.answer == "华光新材是发行人的主要客户。"
    assert len(result.citations) >= 1
    for citation in result.citations:
        assert citation.document_id == chunks[0].document_id
        assert citation.page_start == 12
        assert citation.quote in page_text
    assert result.dropped_sentences == 0
    assert recorder.saved
    assert recorder.turns
    # Both qa_messages rows are written by the same service call (user + assistant).
    assert recorder.saved[0][0] == "第一大客户和发行人有关联吗"
    assert recorder.saved[0][1].citations


# --------------------------------------------------------------------------- AC2


def test_unverified_sentence_dropped(monkeypatch: pytest.MonkeyPatch) -> None:
    """AC2: the sentence whose quote is not found is removed, the rest is kept."""
    chunks = _install_retrieval(monkeypatch)
    recorder = Recorder()
    monkeypatch.setattr(qa, "save_turn", lambda *args, **kwargs: recorder.saved.append((args[2], args[3])))

    with FakeLLM.installed() as fake:
        fake.add(
            "qa",
            {
                "sentences": [
                    {
                        "text": "华光新材是发行人的主要客户。",
                        "evidence_id": "E1",
                        "quote": "发行人主要客户为华光新材",
                    },
                    {
                        "text": "华光新材与发行人存在关联关系。",
                        "evidence_id": "E2",
                        "quote": "华光新材与发行人存在关联关系",  # not in the page text
                    },
                ]
            },
        )
        result = qa.answer(FakeProject(), FakeSession(), "第一大客户和发行人有关联吗")

    assert result.dropped_sentences == 1
    assert result.answer == "华光新材是发行人的主要客户。"
    assert "存在关联关系" not in result.answer
    assert len(result.citations) == 1
    assert result.citations[0].quote in chunks[0].text + chunks[1].text + chunks[2].text


# --------------------------------------------------------------------------- AC3


def test_no_evidence_message(monkeypatch: pytest.MonkeyPatch) -> None:
    """AC3: outside the project's material -> fixed answer, no citations, no LLM call."""
    recorder = Recorder()
    monkeypatch.setattr(qa, "save_turn", lambda *args, **kwargs: recorder.saved.append((args[2], args[3])))

    with FakeLLM.installed() as fake:
        result = qa.answer(FakeProject(), FakeSession(), "另一家公司的主要股东是谁")

    assert result.answer == qa.NOT_FOUND_ANSWER == "在本项目资料中未找到依据"
    assert result.citations == []
    assert result.dropped_sentences == 0
    assert fake.calls == []  # nothing to ground on -> the model is never asked
    assert recorder.saved  # the "not found" turn is still persisted


# --------------------------------------------------------------------------- AC4


def test_reranker_down_l1(monkeypatch: pytest.MonkeyPatch) -> None:
    """AC4: reranker circuit open -> pure RRF order, degraded_level 1, citations still present."""
    _install_retrieval(monkeypatch)

    def circuit_open(_query: str, _passages: Sequence[str]) -> list[float]:
        raise NexusError("UPSTREAM_UNAVAILABLE", "circuit 'model_server' is open")

    monkeypatch.setattr(qa, "_rerank_scores", circuit_open)

    with FakeLLM.installed() as fake:
        fake.add(
            "qa",
            {
                "sentences": [
                    {
                        "text": "华光新材是发行人的主要客户。",
                        "evidence_id": "E1",
                        "quote": "发行人主要客户为华光新材",
                    }
                ]
            },
        )
        result = qa.answer(FakeProject(), FakeSession(), "第一大客户和发行人有关联吗")

    assert result.degraded_level == 1
    assert result.citations
    assert any(note.level == 1 for note in degrade.notes())
    # The RRF order is kept: E1 is still the BM25 first hit.
    assert result.citations[0].page_start == 12


# --------------------------------------------------------------------------- AC5


def test_coreference_rewrite(monkeypatch: pytest.MonkeyPatch) -> None:
    """AC5: round two's "它" is replaced by round one's subject in rewritten_query."""
    _install_retrieval(monkeypatch)
    recorder = Recorder()
    monkeypatch.setattr(
        qa,
        "load_history",
        lambda _session_id, limit=6: recorder.turns[-limit:] if limit else [],
    )
    monkeypatch.setattr(qa, "append_history", lambda _session_id, turn: recorder.turns.append(turn))

    with FakeLLM.installed() as fake:
        fake.add(
            "qa",
            {
                "sentences": [
                    {
                        "text": "华光新材是发行人的主要客户。",
                        "evidence_id": "E1",
                        "quote": "发行人主要客户为华光新材",
                    }
                ]
            },
        )
        qa.answer(FakeProject(), FakeSession(), "华光新材的第一大客户是谁")
        second = qa.answer(FakeProject(), FakeSession(), "它的持股比例是多少")

    assert recorder.turns[0].subject == "华光新材"
    assert second.rewritten_query == "华光新材的持股比例是多少"
    assert "它" not in second.rewritten_query


# --------------------------------------------------------------------------- edge cases


def test_empty_or_overlong_question_is_422() -> None:
    """Edge: empty or > 2000 chars -> 422 (contract QaRequest minLength/maxLength)."""
    app = create_service_app("agent", routers=[(qa_router.router, "")])
    app.dependency_overrides[internal_principal] = lambda: Principal(
        user_id=USER, org_id=ORG, org_code="broker-a", actor="user:test"
    )
    client = TestClient(app)
    path = f"/internal/agent/projects/{PROJECT}/qa"

    empty = client.post(path, json={"session_id": str(SESSION), "question": ""})
    too_long = client.post(path, json={"session_id": str(SESSION), "question": "问" * 2001})
    assert empty.status_code == 422
    assert too_long.status_code == 422
    assert empty.json()["code"] == "VALIDATION_ERROR"


def test_whitespace_only_question_is_422() -> None:
    """Edge: a question that is blank after normalisation is rejected by the service too."""
    with pytest.raises(NexusError) as info:
        qa.answer(FakeProject(), FakeSession(), "   ")
    assert info.value.code == "VALIDATION_ERROR"
    assert info.value.status == 422


def test_project_not_parsed_yet_is_409() -> None:
    """Edge: the project has not finished parsing -> 409 INVALID_PROJECT_STATE."""
    with pytest.raises(NexusError) as info:
        qa.answer(FakeProject(status="parsing"), FakeSession(), "第一大客户是谁")
    assert info.value.code == "INVALID_PROJECT_STATE"
    assert info.value.status == 409


def test_private_requires_local_model(monkeypatch: pytest.MonkeyPatch) -> None:
    """Edge: private evidence + local model unavailable -> 503, one attempt, never cloud."""
    document = uuid.uuid4()
    page_text = "发行人主要客户为华光新材，双方不存在关联关系。"
    hit = qa.ChunkHit(
        chunk_id=uuid.uuid4(),
        document_id=document,
        page_start=7,
        page_end=7,
        text=page_text,
    )
    monkeypatch.setattr(qa, "bm25_search", lambda *_args, **_kwargs: [hit])
    monkeypatch.setattr(qa, "load_page_text", lambda *_args, **_kwargs: page_text)
    set_document_org_lookup(lambda document_id: ORG if document_id == document else None)
    recorder = Recorder()
    monkeypatch.setattr(qa, "save_turn", lambda *args, **kwargs: recorder.saved.append((args[2], args[3])))

    attempts: list[dict[str, Any]] = []

    def local_model_down(purpose: str, messages: list[dict[str, str]], schema: dict, **kwargs: Any) -> dict:
        attempts.append({"purpose": purpose, "messages": messages, "schema": schema, **kwargs})
        raise NexusError("LOCAL_MODEL_UNAVAILABLE", "local vLLM is not running")

    monkeypatch.setattr(qa, "complete_json", local_model_down)

    with pytest.raises(NexusError) as info:
        qa.answer(FakeProject(), FakeSession(), "华光新材与发行人有关联吗")

    assert info.value.code == "LOCAL_MODEL_UNAVAILABLE"
    assert info.value.status == 503
    assert len(attempts) == 1  # no retry, no cloud fallback
    assert attempts[0]["source_document_ids"] == [document]
    assert recorder.saved == []  # no assistant message is fabricated


def test_graph_fact_answers_when_retrieval_empty(monkeypatch: pytest.MonkeyPatch) -> None:
    """Edge: no chunks but a structured fact -> fact-type answer, not the "not found" text."""
    entity = uuid.uuid4()
    document = uuid.uuid4()
    quote = "华光新材持有发行人 35.00% 的股权"
    alias = qa.EntityAliasRow(
        entity_id=entity, entity_name="华光新材", entity_kind="company", alias="华光新材"
    )
    fact = qa.FactEvidence(
        fact_id=uuid.uuid4(),
        document_id=document,
        page_start=8,
        page_end=8,
        quote=quote,
        kind="shareholder",
        payload={"ratio": "0.3500"},
    )
    monkeypatch.setattr(qa, "load_entity_aliases", lambda *_args, **_kwargs: [alias])
    monkeypatch.setattr(qa, "search_facts", lambda *_args, **_kwargs: [fact])
    monkeypatch.setattr(qa, "load_page_text", lambda *_args, **_kwargs: f"股东情况如下：{quote}。")

    with FakeLLM.installed() as fake:
        fake.add(
            "qa",
            {
                "sentences": [
                    {
                        "text": "华光新材持有发行人 35.00% 的股权。",
                        "evidence_id": "F1",
                        "quote": quote,
                    }
                ]
            },
        )
        result = qa.answer(FakeProject(), FakeSession(), "华光新材的持股比例是多少")

    assert result.answer != qa.NOT_FOUND_ANSWER
    assert result.citations
    assert result.citations[0].document_id == document
    assert result.linked_entity_ids == [entity]
    prompt = "\n".join(message["content"] for message in fake.calls[0]["messages"])
    assert "结构化事实" in prompt
    assert "0.3500" in prompt


# --------------------------------------------------------------------------- pure building blocks


def test_rrf_fuse_orders_by_reciprocal_rank() -> None:
    a = qa.ChunkHit(uuid.uuid4(), uuid.uuid4(), 1, 1, "A")
    b = qa.ChunkHit(uuid.uuid4(), uuid.uuid4(), 2, 2, "B")
    c = qa.ChunkHit(uuid.uuid4(), uuid.uuid4(), 3, 3, "C")
    fused = qa.rrf_fuse([a, b], [b, c], k=60)
    assert [hit.chunk_id for hit in fused] == [b.chunk_id, a.chunk_id, c.chunk_id]
    assert fused[0].score == pytest.approx(1 / 62 + 1 / 61)


def test_link_entities_matches_names_and_aliases() -> None:
    entity = uuid.uuid4()
    other = uuid.uuid4()
    aliases = [
        qa.EntityAliasRow(entity, "华光新材", "company", "华光"),
        qa.EntityAliasRow(other, "发行人", "company", "发行人"),
    ]
    assert qa.link_entities("华光新材的第一大客户是谁", aliases) == [entity]
    assert qa.link_entities("华光与发行人有关联吗", aliases) == [entity, other]


def test_bm25_rank_prefers_matching_chunk() -> None:
    matching = qa.ChunkHit(uuid.uuid4(), uuid.uuid4(), 1, 1, "主要客户")
    unrelated = qa.ChunkHit(uuid.uuid4(), uuid.uuid4(), 2, 2, "供应商")
    ranked = qa._bm25_rank(
        ["主要客户"],
        [(["主要客户"], matching), (["供应商"], unrelated)],
    )
    assert [hit.chunk_id for hit in ranked] == [matching.chunk_id]


def test_rewrite_query_resolves_pronoun_without_history() -> None:
    turn = qa.HistoryTurn(question="华光新材的客户是谁", answer="…", rewritten_query="…", subject="华光新材")
    assert qa.rewrite_query("它的持股比例是多少", [turn]) == "华光新材的持股比例是多少"
    assert qa.rewrite_query("它的持股比例是多少", []) == "它的持股比例是多少"
