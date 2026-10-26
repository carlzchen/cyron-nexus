"""In-project QA: rewrite -> entity linking -> hybrid retrieval -> RRF -> rerank -> cited answer.

Contract: ``contracts/internal.yaml#/internal/agent/projects/{project_id}/qa`` (operationId
``agentAnswerQuestion``) and ``contracts/openapi.yaml#/schemas/QaResult``.

Design notes
------------
* Retrieval is always scoped to one project (``project_documents``) and the transaction uses the
  caller's ``org_id`` so RLS applies; there is no cross-project search.
* BM25 is scored in-process (spec 16 / data-model.md#chunks): jieba tokens are stored on the chunk,
  candidates come from the project's chunks, then Reciprocal Rank Fusion (k = 60) merges BM25 and
  bge-m3 dense results.  The model_server reranker is optional: when its breaker is open the fused
  order is used and the answer is marked L1.
* The LLM only sees retrieved evidence.  Every answer sentence must carry a verbatim ``quote`` from
  one evidence passage; sentences whose quote is not found in the cited page text are dropped and
  counted in ``dropped_sentences`` (US-12 AC2).
* No evidence -> the fixed "not found" answer, no LLM call (US-12 AC3, no fabrication).
* Private documents go through ``complete_json`` like every other call, so the derived
  ``data_class`` is private and a missing local model raises ``LOCAL_MODEL_UNAVAILABLE`` (503) -
  never a cloud fallback.

The HTTP layer lives in ``nexus_agent.routers.qa``; this module owns all behaviour.
"""

from __future__ import annotations

import json
import math
import re
import unicodedata
import uuid
from collections import Counter
from collections.abc import Iterable, Sequence
from dataclasses import dataclass, replace
from functools import lru_cache
from pathlib import Path
from typing import Any

import jieba
import redis
from loguru import logger
from sqlalchemy import and_, or_, select

from nexus_common import degrade
from nexus_common.auth import Principal
from nexus_common.context import actor_var
from nexus_common.db import session_scope
from nexus_common.errors import NexusError
from nexus_common.http import client
from nexus_common.llm import complete_json
from nexus_common.models import (
    Chunk,
    Entity,
    EntityAlias,
    Fact,
    Page,
    Project,
    ProjectDocument,
    QaMessage,
    QaSession,
)
from nexus_common.resilience import call_with_breaker
from nexus_common.resilience._redis import redis_client
from nexus_contracts.generated.internal import QaCitationOut, QaRequest, QaResult

#: Fixed answer when the project has no supporting evidence (US-12 AC3, openapi.yaml#/QaResult).
NOT_FOUND_ANSWER = "在本项目资料中未找到依据"
#: RRF constant from the task/spec (spec 16).
RRF_K = 60
#: qa/routes.yaml allows 8000 input tokens; keep the evidence block well below that.
MAX_EVIDENCE = 8
#: Retrieval candidates per channel before RRF, and passages kept after rerank.
CANDIDATE_LIMIT = 20
RERANK_TOP = 6
FACT_LIMIT = 4
#: How many chunks BM25 may score for one project (a 600-page prospectus is a few thousand chunks).
BM25_CANDIDATE_LIMIT = 4000
EMBEDDING_DIM = 1024
BREAKER_NAME = "model_server"
PROMPT_VERSION = "qa/answer.v1"
HISTORY_TTL_S = 24 * 3600
HISTORY_MAX_TURNS = 20
MAX_QUESTION_CHARS = 2000
#: Statuses in which the project has not finished parsing yet -> 409 INVALID_PROJECT_STATE.
PRE_PARSE_STATUSES = frozenset({"created", "ingesting", "parsing"})
#: Fact-type questions route to structured facts first (spec 16).
FACTUAL_KEYWORDS: tuple[str, ...] = (
    "谁持股",
    "持股",
    "股东",
    "股权",
    "比例",
    "多少",
    "金额",
    "出资",
    "交易金额",
    "董事",
    "监事",
    "高管",
    "法人",
    "实际控制人",
    "受益所有人",
)
PRONOUNS: tuple[str, ...] = ("它", "他", "她", "该公司", "这家公司", "该企业")
_PROMPT_DIR = Path(__file__).resolve().parents[1] / "prompts" / "qa"
_WHITESPACE_RE = re.compile(r"\s+")


# --------------------------------------------------------------------------- data shapes


@dataclass(frozen=True, slots=True)
class ChunkHit:
    """One retrieval chunk. ``score`` is the channel score or the fused RRF/rerank score."""

    chunk_id: uuid.UUID
    document_id: uuid.UUID
    page_start: int
    page_end: int
    text: str
    score: float = 0.0


@dataclass(frozen=True, slots=True)
class EntityAliasRow:
    """A project entity together with one name/alias used for query matching."""

    entity_id: uuid.UUID
    entity_name: str
    entity_kind: str
    alias: str


@dataclass(frozen=True, slots=True)
class FactEvidence:
    """A verified structured fact, usable as evidence without vector retrieval."""

    fact_id: uuid.UUID
    document_id: uuid.UUID
    page_start: int
    page_end: int
    quote: str
    kind: str
    payload: dict[str, Any]


@dataclass(frozen=True, slots=True)
class HistoryTurn:
    """One completed QA round kept in Redis (TTL 24h)."""

    question: str
    answer: str
    rewritten_query: str
    subject: str | None = None
    linked_entity_ids: tuple[uuid.UUID, ...] = ()


@dataclass(frozen=True, slots=True)
class Evidence:
    """One passage handed to the LLM, addressed by ``evidence_id`` (``E1`` / ``F1``)."""

    evidence_id: str
    document_id: uuid.UUID
    page_start: int
    page_end: int
    text: str
    chunk_id: uuid.UUID | None = None
    kind: str = "chunk"
    payload: dict[str, Any] | None = None


# --------------------------------------------------------------------------- pure helpers


def rewrite_query(question: str, history: Sequence[HistoryTurn]) -> str:
    """Resolve pronouns against the previous round's subject (spec 16: coreference rewriting).

    Deterministic on purpose: the subject is the entity captured from the previous turn, so the
    rewrite is testable and cannot invent a new entity.  With no usable history the question is
    returned unchanged.
    """
    rewritten = question.strip()
    if not history:
        return rewritten
    subject = next((turn.subject for turn in reversed(history) if turn.subject), None)
    if not subject:
        return rewritten
    for pronoun in PRONOUNS:
        rewritten = rewritten.replace(pronoun, subject)
    return rewritten


def link_entities(query: str, aliases: Iterable[EntityAliasRow]) -> list[uuid.UUID]:
    """Match project entity names/aliases against ``query`` (earliest, then longest match wins)."""
    matches: list[tuple[int, int, uuid.UUID]] = []
    for row in aliases:
        for term in {row.alias, row.entity_name}:
            if not term:
                continue
            position = query.find(term)
            if position >= 0:
                matches.append((position, -len(term), row.entity_id))
    matches.sort()
    seen: set[uuid.UUID] = set()
    linked: list[uuid.UUID] = []
    for _, _, entity_id in matches:
        if entity_id not in seen:
            seen.add(entity_id)
            linked.append(entity_id)
    return linked


def rrf_fuse(bm25: Sequence[ChunkHit], dense: Sequence[ChunkHit], k: int = RRF_K) -> list[ChunkHit]:
    """Reciprocal Rank Fusion: ``score(d) = sum 1 / (k + rank)`` over both rankings."""
    fused: dict[uuid.UUID, float] = {}
    by_id: dict[uuid.UUID, ChunkHit] = {}
    for ranking in (bm25, dense):
        for rank, hit in enumerate(ranking, start=1):
            fused[hit.chunk_id] = fused.get(hit.chunk_id, 0.0) + 1.0 / (k + rank)
            by_id.setdefault(hit.chunk_id, hit)
    ordered = sorted(by_id.values(), key=lambda hit: fused[hit.chunk_id], reverse=True)
    return [replace(hit, score=fused[hit.chunk_id]) for hit in ordered]


def is_factual_question(question: str) -> bool:
    """Fact-type routing: "谁持股" / "金额多少" go to structured facts first."""
    return any(keyword in question for keyword in FACTUAL_KEYWORDS)


def quote_is_verbatim(quote: str, page_text: str) -> bool:
    """Verbatim check after whitespace/full-width normalisation (spec 11.2)."""
    needle = _normalize(quote)
    return bool(needle) and needle in _normalize(page_text)


def _normalize(text: str) -> str:
    normalized = unicodedata.normalize("NFKC", text)
    return _WHITESPACE_RE.sub("", normalized)


# --------------------------------------------------------------------------- Redis history


def _history_key(session_id: uuid.UUID) -> str:
    return f"qa:history:{session_id}"


def load_history(session_id: uuid.UUID, limit: int = 6) -> list[HistoryTurn]:
    """Last ``limit`` rounds of this session; Redis is disposable so failures mean "no history"."""
    if limit <= 0:
        return []
    try:
        raw_turns = redis_client().lrange(_history_key(session_id), -int(limit), -1)
    except redis.RedisError as exc:
        logger.warning("qa: redis unavailable while reading history: {}", type(exc).__name__)
        return []
    turns: list[HistoryTurn] = []
    for raw in raw_turns:
        try:
            data = json.loads(raw)
        except (TypeError, ValueError):
            continue
        if not isinstance(data, dict):
            continue
        try:
            entity_ids = tuple(uuid.UUID(str(value)) for value in data.get("linked_entity_ids", []))
        except (TypeError, ValueError):
            entity_ids = ()
        subject = data.get("subject")
        turns.append(
            HistoryTurn(
                question=str(data.get("question", "")),
                answer=str(data.get("answer", "")),
                rewritten_query=str(data.get("rewritten_query", "")),
                subject=subject if isinstance(subject, str) and subject else None,
                linked_entity_ids=entity_ids,
            )
        )
    return turns


def append_history(session_id: uuid.UUID, turn: HistoryTurn) -> None:
    """Append one round and refresh the 24h TTL. Redis failures never fail the answer."""
    payload = {
        "question": turn.question,
        "answer": turn.answer,
        "rewritten_query": turn.rewritten_query,
        "subject": turn.subject,
        "linked_entity_ids": [str(entity_id) for entity_id in turn.linked_entity_ids],
    }
    try:
        pipe = redis_client().pipeline()
        pipe.rpush(_history_key(session_id), json.dumps(payload, ensure_ascii=False))
        pipe.ltrim(_history_key(session_id), -HISTORY_MAX_TURNS, -1)
        pipe.expire(_history_key(session_id), HISTORY_TTL_S)
        pipe.execute()
    except redis.RedisError as exc:
        logger.warning("qa: redis unavailable while writing history: {}", type(exc).__name__)


# --------------------------------------------------------------------------- model_server


def _embed_query(text: str) -> list[float]:
    """One bge-m3 vector from model_server (contracts/internal.yaml#/embed)."""

    def call() -> list[float]:
        with client(BREAKER_NAME) as http:
            response = http.post("/embed", json={"texts": [text[:20000]]})
            response.raise_for_status()
            payload: Any = response.json()
        vectors = payload.get("vectors") if isinstance(payload, dict) else None
        if not isinstance(vectors, list) or not vectors or not isinstance(vectors[0], list):
            raise ValueError("model_server /embed returned no usable vector")
        vector = [float(value) for value in vectors[0]]
        if len(vector) != EMBEDDING_DIM:
            raise ValueError(f"model_server /embed returned a {len(vector)}-dimensional vector")
        return vector

    return call_with_breaker(BREAKER_NAME, call)


def _rerank_scores(query: str, passages: Sequence[str]) -> list[float]:
    """bge-reranker-v2-m3 scores from model_server (contracts/internal.yaml#/rerank)."""

    def call() -> list[float]:
        with client(BREAKER_NAME) as http:
            response = http.post(
                "/rerank",
                json={
                    "query": query[:2000],
                    "passages": [passage[:8000] for passage in passages],
                },
            )
            response.raise_for_status()
            payload: Any = response.json()
        scores = payload.get("scores") if isinstance(payload, dict) else None
        if not isinstance(scores, list) or len(scores) != len(passages):
            raise ValueError("model_server /rerank returned an unusable score list")
        return [float(score) for score in scores]

    return call_with_breaker(BREAKER_NAME, call)


# --------------------------------------------------------------------------- repository


def load_entity_aliases(project_id: uuid.UUID, org_id: uuid.UUID) -> list[EntityAliasRow]:
    """Entities/aliases reachable from this project's facts, plus the issuer entity."""
    with session_scope(org_id) as db:
        subject_ids = (
            select(Fact.subject_entity_id)
            .join(ProjectDocument, ProjectDocument.document_id == Fact.document_id)
            .where(
                ProjectDocument.project_id == project_id,
                ProjectDocument.is_deleted == 0,
                Fact.is_deleted == 0,
                Fact.subject_entity_id.is_not(None),
            )
        )
        object_ids = (
            select(Fact.object_entity_id)
            .join(ProjectDocument, ProjectDocument.document_id == Fact.document_id)
            .where(
                ProjectDocument.project_id == project_id,
                ProjectDocument.is_deleted == 0,
                Fact.is_deleted == 0,
                Fact.object_entity_id.is_not(None),
            )
        )
        entity_ids = set(db.scalars(subject_ids.union(object_ids)).all())
        issuer_id = db.execute(
            select(Project.issuer_entity_id).where(Project.id == project_id)
        ).scalar_one_or_none()
        if issuer_id is not None:
            entity_ids.add(issuer_id)
        if not entity_ids:
            return []
        rows = db.execute(
            select(Entity.id, Entity.name, Entity.kind, EntityAlias.alias)
            .outerjoin(
                EntityAlias,
                and_(EntityAlias.entity_id == Entity.id, EntityAlias.is_deleted == 0),
            )
            .where(Entity.id.in_(list(entity_ids)), Entity.is_deleted == 0)
        ).all()
    return [
        EntityAliasRow(
            entity_id=row[0],
            entity_name=row[1],
            entity_kind=row[2],
            alias=row[3] or row[1],
        )
        for row in rows
    ]


def search_facts(
    project_id: uuid.UUID,
    org_id: uuid.UUID,
    entity_ids: Sequence[uuid.UUID],
    question: str,
    limit: int = FACT_LIMIT,
) -> list[FactEvidence]:
    """Verified facts for the linked entities (fact-type routing / graph fallback)."""
    del question  # reserved for future keyword/kind routing; linked entities decide today
    if not entity_ids:
        return []
    with session_scope(org_id) as db:
        rows = db.execute(
            select(
                Fact.id,
                Fact.document_id,
                Fact.page_start,
                Fact.page_end,
                Fact.quote,
                Fact.kind,
                Fact.payload,
            )
            .join(ProjectDocument, ProjectDocument.document_id == Fact.document_id)
            .where(
                ProjectDocument.project_id == project_id,
                ProjectDocument.is_deleted == 0,
                Fact.is_deleted == 0,
                Fact.verify_status.in_(("verified", "verified_fuzzy")),
                or_(
                    Fact.subject_entity_id.in_(list(entity_ids)),
                    Fact.object_entity_id.in_(list(entity_ids)),
                ),
            )
            .order_by(Fact.created_at.desc())
            .limit(limit)
        ).all()
    return [
        FactEvidence(
            fact_id=row[0],
            document_id=row[1],
            page_start=int(row[2]),
            page_end=int(row[3]),
            quote=row[4],
            kind=row[5],
            payload=row[6] if isinstance(row[6], dict) else {},
        )
        for row in rows
    ]


def bm25_search(
    project_id: uuid.UUID,
    org_id: uuid.UUID,
    query: str,
    limit: int = CANDIDATE_LIMIT,
) -> list[ChunkHit]:
    """BM25 over this project's chunks (jieba tokens stored in ``chunks.bm25_tokens``)."""
    query_tokens = _tokenize(query)
    if not query_tokens:
        return []
    with session_scope(org_id) as db:
        rows = db.execute(
            select(
                Chunk.id,
                Chunk.document_id,
                Chunk.page_start,
                Chunk.page_end,
                Chunk.text_,
                Chunk.bm25_tokens,
            )
            .join(ProjectDocument, ProjectDocument.document_id == Chunk.document_id)
            .where(
                ProjectDocument.project_id == project_id,
                ProjectDocument.is_deleted == 0,
                Chunk.is_deleted == 0,
            )
            .order_by(Chunk.document_id, Chunk.ordinal)
            .limit(BM25_CANDIDATE_LIMIT)
        ).all()
    documents = [
        (
            (row[5] or "").split(),
            ChunkHit(
                chunk_id=row[0],
                document_id=row[1],
                page_start=int(row[2]),
                page_end=int(row[3]),
                text=row[4],
            ),
        )
        for row in rows
    ]
    return _bm25_rank(query_tokens, documents)[:limit]


def _tokenize(text: str) -> list[str]:
    return [token for token in jieba.lcut(text) if token.strip()]


def _bm25_rank(
    query_tokens: Sequence[str],
    documents: Sequence[tuple[list[str], ChunkHit]],
    *,
    k1: float = 1.5,
    b: float = 0.75,
) -> list[ChunkHit]:
    """Okapi BM25 (idf, term frequency, length normalisation); zero-score chunks are dropped."""
    if not documents:
        return []
    total = len(documents)
    average_length = sum(len(tokens) for tokens, _ in documents) / total or 1.0
    document_frequency: Counter[str] = Counter()
    for tokens, _ in documents:
        document_frequency.update(set(tokens))
    idf = {
        token: math.log(1 + (total - document_frequency[token] + 0.5) / (document_frequency[token] + 0.5))
        for token in set(query_tokens)
    }
    ranked: list[ChunkHit] = []
    for tokens, hit in documents:
        frequencies = Counter(tokens)
        length = len(tokens)
        score = 0.0
        for token in query_tokens:
            frequency = frequencies.get(token, 0)
            if not frequency:
                continue
            denominator = frequency + k1 * (1 - b + b * length / average_length)
            score += idf[token] * frequency * (k1 + 1) / denominator
        if score > 0:
            ranked.append(replace(hit, score=score))
    ranked.sort(key=lambda item: item.score, reverse=True)
    return ranked


def dense_search(
    project_id: uuid.UUID,
    org_id: uuid.UUID,
    query: str,
    limit: int = CANDIDATE_LIMIT,
) -> list[ChunkHit]:
    """pgvector cosine search over this project's embedded chunks; failure degrades to BM25 only."""
    try:
        vector = _embed_query(query)
    except Exception as exc:  # model_server/breaker/Redis failure -> BM25-only retrieval (L1)
        degrade.note(1, "qa: embedding unavailable; using BM25 only")
        logger.warning("qa: embedding unavailable ({}), BM25 only", type(exc).__name__)
        return []
    distance = Chunk.embedding.cosine_distance(vector)  # type: ignore[attr-defined]
    with session_scope(org_id) as db:
        rows = db.execute(
            select(
                Chunk.id,
                Chunk.document_id,
                Chunk.page_start,
                Chunk.page_end,
                Chunk.text_,
                distance.label("distance"),
            )
            .join(ProjectDocument, ProjectDocument.document_id == Chunk.document_id)
            .where(
                ProjectDocument.project_id == project_id,
                ProjectDocument.is_deleted == 0,
                Chunk.is_deleted == 0,
                Chunk.embedding.is_not(None),
            )
            .order_by(distance)
            .limit(limit)
        ).all()
    return [
        ChunkHit(
            chunk_id=row[0],
            document_id=row[1],
            page_start=int(row[2]),
            page_end=int(row[3]),
            text=row[4],
            score=1.0 - float(row[5]),
        )
        for row in rows
    ]


def hybrid_search(
    project_id: uuid.UUID,
    org_id: uuid.UUID,
    query: str,
    limit: int = CANDIDATE_LIMIT,
) -> list[ChunkHit]:
    """BM25 + dense retrieval fused with RRF (k=60)."""
    bm25 = bm25_search(project_id, org_id, query, limit)
    dense = dense_search(project_id, org_id, query, limit)
    return rrf_fuse(bm25, dense, k=RRF_K)[:limit]


def rerank_hits(query: str, hits: Sequence[ChunkHit], limit: int = RERANK_TOP) -> list[ChunkHit]:
    """bge-reranker-v2-m3 precision ranking; on breaker failure keep the RRF order and note L1."""
    if not hits:
        return []
    if len(hits) == 1:
        return list(hits[:limit])
    try:
        scores = _rerank_scores(query, [hit.text for hit in hits])
    except Exception as exc:  # reranker down -> pure RRF (spec 17.3 L1)
        degrade.note(1, "qa: reranker unavailable; RRF order only")
        logger.warning("qa: reranker unavailable ({}), using RRF order", type(exc).__name__)
        return list(hits[:limit])
    ranked = [replace(hit, score=score) for hit, score in zip(hits, scores, strict=True)]
    ranked.sort(key=lambda item: item.score, reverse=True)
    return ranked[:limit]


def load_page_text(
    document_id: uuid.UUID,
    page_start: int,
    page_end: int,
    org_id: uuid.UUID,
) -> str:
    """Page text used for verbatim quote verification (adjacent pages are allowed)."""
    with session_scope(org_id) as db:
        rows = db.execute(
            select(Page.page_no, Page.text_)
            .where(
                Page.document_id == document_id,
                Page.page_no >= page_start,
                Page.page_no <= page_end,
                Page.is_deleted == 0,
            )
            .order_by(Page.page_no)
        ).all()
    return "\n".join(row[1] or "" for row in rows)


def save_turn(
    project: Project,
    session: QaSession,
    question: str,
    result: QaResult,
    linked_entities: Sequence[dict[str, Any]],
) -> None:
    """Persist the user and assistant rows of this round (qa_messages is append-only)."""
    actor = actor_var.get()
    citations = [citation.model_dump(mode="json") for citation in result.citations]
    refs = [dict(entity) for entity in linked_entities]
    with session_scope(project.org_id) as db:
        db.add(
            QaMessage(
                org_id=project.org_id,
                session_id=session.id,
                role="user",
                content=question,
                linked_entities=refs,
                citations=[],
                dropped_sentences=0,
                degraded_level=result.degraded_level,
                created_by=actor,
                rewritten_query=None,
            )
        )
        db.add(
            QaMessage(
                org_id=project.org_id,
                session_id=session.id,
                role="assistant",
                content=result.answer,
                linked_entities=refs,
                citations=citations,
                dropped_sentences=result.dropped_sentences,
                degraded_level=result.degraded_level,
                created_by=actor,
                rewritten_query=result.rewritten_query,
            )
        )


# --------------------------------------------------------------------------- answer pipeline


def answer(
    project: Project,
    session: QaSession,
    question: str,
    history_limit: int = 6,
) -> QaResult:
    """Answer one question inside ``project`` and persist both ``qa_messages`` rows."""
    normalized_question = question.strip()
    if not normalized_question or len(normalized_question) > MAX_QUESTION_CHARS:
        raise NexusError("VALIDATION_ERROR", "question must be 1..2000 characters")
    if project.status in PRE_PARSE_STATUSES:
        raise NexusError(
            "INVALID_PROJECT_STATE",
            f"project {project.id} is still {project.status}; parsing is not finished",
        )

    history = load_history(session.id, history_limit)
    aliases = load_entity_aliases(project.id, project.org_id)
    rewritten_query = rewrite_query(normalized_question, history)
    linked_entity_ids = link_entities(rewritten_query, aliases)

    facts = search_facts(project.id, project.org_id, linked_entity_ids, rewritten_query, FACT_LIMIT)
    hits = hybrid_search(project.id, project.org_id, rewritten_query, CANDIDATE_LIMIT)
    hits = rerank_hits(rewritten_query, hits, RERANK_TOP)
    evidence = _build_evidence(rewritten_query, facts, hits)
    linked_refs = _entity_refs(linked_entity_ids, aliases)
    subject = _subject_name(rewritten_query, linked_entity_ids, aliases)

    if not evidence:
        result = QaResult(
            answer=NOT_FOUND_ANSWER,
            citations=[],
            rewritten_query=rewritten_query,
            linked_entity_ids=linked_entity_ids,
            dropped_sentences=0,
            degraded_level=_degraded_level(project.org_id),
        )
        _persist(project, session, normalized_question, result, linked_refs, subject)
        return result

    messages = _build_messages(rewritten_query, evidence)
    document_ids = list(dict.fromkeys(item.document_id for item in evidence))
    payload = complete_json(
        "qa",
        messages,
        _answer_schema(),
        source_document_ids=document_ids,
        org_id=project.org_id,
        prompt_version=PROMPT_VERSION,
    )

    result = _verified_result(project, rewritten_query, linked_entity_ids, evidence, payload)
    _persist(project, session, normalized_question, result, linked_refs, subject)
    return result


def answer_question(principal: Principal, project_id: uuid.UUID, request: QaRequest) -> QaResult:
    """HTTP entry point: load the project/session under RLS, then run :func:`answer`."""
    with session_scope(principal.org_id) as db:
        project = db.execute(
            select(Project).where(
                Project.id == project_id,
                Project.org_id == principal.org_id,
                Project.is_deleted == 0,
            )
        ).scalar_one_or_none()
        if project is None:
            raise NexusError("PROJECT_NOT_FOUND", f"project {project_id} not found")
        qa_session = db.execute(
            select(QaSession).where(
                QaSession.id == request.session_id,
                QaSession.project_id == project_id,
                QaSession.is_deleted == 0,
            )
        ).scalar_one_or_none()
        if qa_session is None:
            raise NexusError("QA_SESSION_NOT_FOUND", f"session {request.session_id} not found")
        if principal.user_id is not None and qa_session.user_id != principal.user_id:
            # Do not leak the existence of another user's session.
            raise NexusError("QA_SESSION_NOT_FOUND", f"session {request.session_id} not found")
    history_limit = 6 if request.history_limit is None else request.history_limit
    return answer(project, qa_session, request.question, history_limit)


def _build_evidence(
    question: str,
    facts: Sequence[FactEvidence],
    hits: Sequence[ChunkHit],
) -> list[Evidence]:
    fact_evidence = [
        Evidence(
            evidence_id=f"F{index}",
            document_id=fact.document_id,
            page_start=fact.page_start,
            page_end=fact.page_end,
            text=fact.quote,
            kind="fact",
            payload=fact.payload,
        )
        for index, fact in enumerate(facts, start=1)
    ]
    chunk_evidence = [
        Evidence(
            evidence_id=f"E{index}",
            document_id=hit.document_id,
            page_start=hit.page_start,
            page_end=hit.page_end,
            text=hit.text,
            chunk_id=hit.chunk_id,
        )
        for index, hit in enumerate(hits, start=1)
    ]
    ordered = (
        fact_evidence + chunk_evidence if is_factual_question(question) else chunk_evidence + fact_evidence
    )
    return ordered[:MAX_EVIDENCE]


def _verified_result(
    project: Project,
    rewritten_query: str,
    linked_entity_ids: Sequence[uuid.UUID],
    evidence: Sequence[Evidence],
    payload: dict[str, Any],
) -> QaResult:
    """Split the model output per sentence and drop every sentence whose quote is not verbatim."""
    by_id = {item.evidence_id: item for item in evidence}
    page_cache: dict[tuple[uuid.UUID, int, int], str] = {}
    kept: list[str] = []
    citations: list[QaCitationOut] = []
    dropped = 0
    raw_sentences = payload.get("sentences")
    sentences = raw_sentences if isinstance(raw_sentences, list) else []
    for item in sentences:
        if not isinstance(item, dict):
            dropped += 1
            continue
        text = str(item.get("text", "")).strip()
        quote = str(item.get("quote", "")).strip()
        cited = by_id.get(str(item.get("evidence_id", "")))
        if not text or not quote or cited is None:
            dropped += 1
            continue
        key = (cited.document_id, cited.page_start, cited.page_end)
        if key not in page_cache:
            page_cache[key] = load_page_text(*key, project.org_id)
        if not quote_is_verbatim(quote, page_cache[key]):
            dropped += 1
            continue
        kept.append(text)
        citations.append(
            QaCitationOut(
                document_id=cited.document_id,
                page_start=cited.page_start,
                page_end=cited.page_end,
                quote=quote,
                chunk_id=cited.chunk_id,
            )
        )

    unique_citations = _dedupe_citations(citations)
    answer_text = "".join(kept)
    if not answer_text or not unique_citations:
        answer_text = NOT_FOUND_ANSWER
        unique_citations = []
    return QaResult(
        answer=answer_text,
        citations=unique_citations,
        rewritten_query=rewritten_query,
        linked_entity_ids=list(linked_entity_ids),
        dropped_sentences=dropped,
        degraded_level=_degraded_level(project.org_id),
    )


def _dedupe_citations(citations: Sequence[QaCitationOut]) -> list[QaCitationOut]:
    seen: set[tuple[uuid.UUID, int, str]] = set()
    unique: list[QaCitationOut] = []
    for citation in citations:
        key = (citation.document_id, citation.page_start, citation.quote)
        if key in seen:
            continue
        seen.add(key)
        unique.append(citation)
    return unique


def _persist(
    project: Project,
    session: QaSession,
    question: str,
    result: QaResult,
    linked_entities: Sequence[dict[str, Any]],
    subject: str | None,
) -> None:
    save_turn(project, session, question, result, linked_entities)
    append_history(
        session.id,
        HistoryTurn(
            question=question,
            answer=result.answer,
            rewritten_query=result.rewritten_query,
            subject=subject,
            linked_entity_ids=tuple(result.linked_entity_ids),
        ),
    )


def _entity_refs(
    linked_entity_ids: Sequence[uuid.UUID],
    aliases: Sequence[EntityAliasRow],
) -> list[dict[str, Any]]:
    by_id: dict[uuid.UUID, EntityAliasRow] = {}
    for row in aliases:
        by_id.setdefault(row.entity_id, row)
    refs: list[dict[str, Any]] = []
    for entity_id in linked_entity_ids:
        found = by_id.get(entity_id)
        if found is None:
            continue
        refs.append({"id": str(entity_id), "kind": found.entity_kind, "name": found.entity_name})
    return refs


def _subject_name(
    query: str,
    linked_entity_ids: Sequence[uuid.UUID],
    aliases: Sequence[EntityAliasRow],
) -> str | None:
    """The turn's subject: earliest linked entity in the query, else a simple ``X的Y`` prefix."""
    best: tuple[int, int, str] | None = None
    linked = set(linked_entity_ids)
    for row in aliases:
        if row.entity_id not in linked:
            continue
        for term in {row.alias, row.entity_name}:
            position = query.find(term)
            if position < 0:
                continue
            candidate = (position, -len(term), row.entity_name)
            if best is None or candidate < best:
                best = candidate
    if best is not None:
        return best[2]
    cleaned = query.strip().rstrip("？?。.!！；;，, ")
    if "的" in cleaned:
        prefix = cleaned.split("的", 1)[0]
        if 2 <= len(prefix) <= 40:
            return prefix
    return None


def _degraded_level(org_id: uuid.UUID) -> int:
    try:
        current = int(degrade.current_level(org_id))
    except Exception:  # Redis problems must not fail QA; treat as normal.
        current = 0
    return max(current, degrade.noted_level())


# --------------------------------------------------------------------------- prompt


@lru_cache(maxsize=1)
def _answer_prompt() -> str:
    return (_PROMPT_DIR / "answer.v1.md").read_text(encoding="utf-8")


def _build_messages(query: str, evidence: Sequence[Evidence]) -> list[dict[str, str]]:
    blocks: list[str] = []
    for item in evidence:
        block = (
            f"[{item.evidence_id}] 文档 {item.document_id} 第 {item.page_start}-{item.page_end} 页\n"
            f"{item.text[:2000]}"
        )
        if item.payload:
            block += "\n结构化事实：" + json.dumps(item.payload, ensure_ascii=False, default=str)
        blocks.append(block)
    user = (
        "证据：\n"
        + "\n\n".join(blocks)
        + f"\n\n问题：{query}\n\n"
        + '只输出 JSON：{"sentences":[{"text","evidence_id","quote"}]}。'
    )
    return [
        {"role": "system", "content": _answer_prompt()},
        {"role": "user", "content": user},
    ]


def _answer_schema() -> dict[str, Any]:
    return {
        "type": "object",
        "additionalProperties": False,
        "required": ["sentences"],
        "properties": {
            "sentences": {
                "type": "array",
                "items": {
                    "type": "object",
                    "additionalProperties": False,
                    "required": ["text", "evidence_id", "quote"],
                    "properties": {
                        "text": {"type": "string", "minLength": 1},
                        "evidence_id": {"type": "string", "minLength": 1},
                        "quote": {"type": "string", "minLength": 1},
                    },
                },
            }
        },
    }


__all__ = [
    "NOT_FOUND_ANSWER",
    "ChunkHit",
    "EntityAliasRow",
    "FactEvidence",
    "HistoryTurn",
    "answer",
    "answer_question",
    "append_history",
    "bm25_search",
    "dense_search",
    "hybrid_search",
    "is_factual_question",
    "link_entities",
    "load_entity_aliases",
    "load_history",
    "load_page_text",
    "quote_is_verbatim",
    "rerank_hits",
    "rewrite_query",
    "rrf_fuse",
    "save_turn",
    "search_facts",
]
