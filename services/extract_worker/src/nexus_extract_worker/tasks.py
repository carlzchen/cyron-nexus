"""Celery tasks. Names, args and returns are fixed by contracts/tasks.yaml."""

from __future__ import annotations

import json
import uuid
from collections.abc import Iterator
from contextlib import contextmanager
from typing import Any

import jsonschema
from celery import Task
from loguru import logger
from sqlalchemy.orm import Session

from nexus_common import degrade
from nexus_common import tasks as common_tasks
from nexus_common.celery_app import app
from nexus_common.context import task_context
from nexus_common.db import Repository, session_scope
from nexus_common.errors import NexusError
from nexus_common.llm import complete_json
from nexus_common.models import Fact, Project
from nexus_extract_worker import tasks_private
from nexus_extract_worker.repo import contracts
from nexus_extract_worker.repo import extraction as extraction_repo
from nexus_extract_worker.repo import resolution as resolution_repo
from nexus_extract_worker.service.batching import batch_slices, slice_for_fact
from nexus_extract_worker.service.merge import FACT_KINDS, RawFact, merge_facts
from nexus_extract_worker.service.normalize import normalize_text
from nexus_extract_worker.service.planning import plan_extraction_chunks
from nexus_extract_worker.service.private_refresh import request_after_extraction
from nexus_extract_worker.service.quotes import pages_with_tables, verify_quote
from nexus_extract_worker.service.resolution import ResolutionResult, resolve_entities

TASK_VERSION = 3  # v3: re-run after section sub-headings; v2 (X17): batched calls + prompt v2
RESOLVE_TASK_VERSION = 3  # Cache key includes input content, not only fact IDs.
PROMPT_VERSION = contracts.PROMPT_VERSION


class _ProjectRepo(Repository[Project]):
    model = Project


#: section.kind → fact kinds extracted from it (spec 11.3.2).
_SECTION_KINDS: dict[str, tuple[str, ...]] = {
    "shareholder": ("shareholders",),
    "officer": ("officers",),
    "subsidiary": ("subsidiaries",),
    "disclosed_related_party": ("related_parties",),
    "top_customer": ("customers_suppliers",),
    "top_supplier": ("customers_suppliers",),
    "related_transaction": ("related_transactions",),
    "concert_party": ("shareholders", "related_parties"),
    "voting_proxy": ("shareholders",),
    "trust_or_platform": ("shareholders",),
    "cornerstone_investor": ("cornerstone",),
    "inquiry_verification": ("inquiry_question",),
    "alias": ("definitions",),
}

#: Private documents do not have a prospectus section tree; the whole document is the unit.
_PRIVATE_DOC_KINDS: dict[str, tuple[str, ...]] = {
    "contract_term": ("contract", "confirmation"),
    "visit_record": ("visit_record", "confirmation"),
}


@app.task(name="extract.extract_document", bind=True, acks_late=True)
def extract_document(
    self: Task, *, org_id: str, actor: str, project_id: str, run_no: int, trace_id: str, document_id: str
) -> dict:
    """Contract: contracts/tasks.yaml#extract.extract_document."""
    org_uuid = uuid.UUID(org_id)
    project_uuid = uuid.UUID(project_id)
    document_uuid = uuid.UUID(document_id)
    with task_context(org_uuid, actor, trace_id, project_uuid, _celery_id(self)):
        return _extract_document(
            org_id=org_uuid,
            actor=actor,
            project_id=project_uuid,
            run_no=run_no,
            document_id=document_uuid,
        )


@app.task(name="extract.extract_private_document", bind=True, acks_late=True)
def extract_private_document(
    self: Task,
    *,
    org_id: str,
    actor: str,
    project_id: str,
    run_no: int,
    trace_id: str,
    document_id: str,
    doc_type: str,
) -> dict:
    """Contract: contracts/tasks.yaml#extract.extract_private_document."""
    org_uuid = uuid.UUID(org_id)
    project_uuid = uuid.UUID(project_id)
    document_uuid = uuid.UUID(document_id)
    with task_context(org_uuid, actor, trace_id, project_uuid, _celery_id(self)):
        result = tasks_private.extract_private_document(
            org_id=org_uuid,
            project_id=project_uuid,
            run_no=run_no,
            document_id=document_uuid,
            doc_type=doc_type,
        )
        if doc_type in {"contract", "visit_record", "confirmation"}:
            request_after_extraction(org_uuid, project_uuid, actor)
        return result


@app.task(name="extract.resolve_project", bind=True, acks_late=True)
def resolve_project(
    self: Task, *, org_id: str, actor: str, project_id: str, run_no: int, trace_id: str
) -> dict:
    """Contract: contracts/tasks.yaml#extract.resolve_project."""
    org_uuid = uuid.UUID(org_id)
    project_uuid = uuid.UUID(project_id)
    with task_context(org_uuid, actor, trace_id, project_uuid, _celery_id(self)):
        return _resolve_project(
            org_id=org_uuid,
            actor=actor,
            project_id=project_uuid,
            run_no=run_no,
        )


def _celery_id(task: Task) -> str:
    return str(getattr(task.request, "id", None) or "")


def _extract_document(
    *, org_id: uuid.UUID, actor: str, project_id: uuid.UUID, run_no: int, document_id: uuid.UUID
) -> dict:
    with session_scope(org_id) as session:
        found = extraction_repo.get_document(session, document_id)
    # doc_type is part of the key: a reclassified document (e.g. 公开发行说明书 first stored as
    # ``other``) must be extracted again; per-kind runs that already saw chunks are still reused.
    doc_type = found.doc_type if found is not None else "unknown"
    task_key = f"{project_id}:extract:{document_id}:{doc_type}:v{TASK_VERSION}"
    cached = common_tasks.begin(
        task_key=task_key,
        step="extract",
        org_id=org_id,
        project_id=project_id,
        celery_id=_current_task_id(),
    )
    if cached is not None:
        return cached

    with session_scope(org_id) as session:
        document = extraction_repo.get_document(session, document_id)
    if document is None:
        raise NexusError("DOCUMENT_NOT_FOUND", f"document {document_id} not found")
    document_org_id = document.org_id

    with _document_session(document_org_id) as session:
        context = extraction_repo.load_context(session, document_id)
    if context is None:
        raise NexusError("DOCUMENT_NOT_FOUND", f"document {document_id} has no extraction context")

    model, budget = contracts.extract_route()
    written: list[Fact] = []
    new_runs = 0
    for kind in FACT_KINDS:
        with session_scope(org_id) as session:
            if extraction_repo.has_succeeded_run(
                session, document_id=document_id, fact_kind=kind, prompt_version=PROMPT_VERSION
            ):
                continue
            run = extraction_repo.start_run(
                session,
                org_id=org_id,
                project_id=project_id,
                document_id=document_id,
                fact_kind=kind,
                model=model,
                prompt_version=PROMPT_VERSION,
            )
            run_id = run.id
        new_runs += 1

        chunks = _chunks_for(context, kind, document.doc_type, budget)
        try:
            raw = _map_chunks(
                kind=kind,
                chunks=chunks,
                context=context,
                document_id=document_id,
                org_id=org_id,
                model=model,
            )
            merged = merge_facts(raw)
            with _document_session(document_org_id) as session:
                # A newer extraction replaces older facts of the same document and kind (X17).
                extraction_repo.retire_facts_of_other_runs(
                    session, document_id=document_id, fact_kind=kind, keep_run_id=run_id
                )
            if merged:
                with _document_session(document_org_id) as session:
                    written.extend(
                        extraction_repo.write_facts(
                            session,
                            extraction_run_id=run_id,
                            document_id=document_id,
                            document_org_id=document_org_id,
                            facts=merged,
                        )
                    )
            with session_scope(org_id) as session:
                extraction_repo.finish_run(
                    session,
                    run_id=run_id,
                    status="succeeded",
                    chunk_count=len(chunks),
                    degraded_level=degrade.noted_level(),
                )
        except BaseException:
            with session_scope(org_id) as session:
                extraction_repo.finish_run(
                    session,
                    run_id=run_id,
                    status="failed",
                    chunk_count=len(chunks),
                    degraded_level=degrade.noted_level(),
                )
            raise

    result = {
        "document_id": str(document_id),
        "facts_total": len(written),
        "facts_verified": sum(1 for fact in written if fact.verify_status == "verified"),
        "facts_fuzzy": sum(1 for fact in written if fact.verify_status == "verified_fuzzy"),
        "facts_unverified": sum(1 for fact in written if fact.verify_status == "unverified"),
        "conflicts": sum(1 for fact in written if fact.conflict),
        "runs": new_runs,
        "degraded_level": degrade.noted_level(),
    }
    return common_tasks.finish(task_key=task_key, result=result)


def _current_task_id() -> str:
    from nexus_common.context import task_id_var

    return task_id_var.get()


@contextmanager
def _document_session(document_org_id: uuid.UUID | None) -> Iterator[Session]:
    """Public documents use the platform session; private documents use the institution session."""
    with session_scope(document_org_id) as session:
        yield session


def _chunks_for(context: Any, kind: str, doc_type: str, budget: int) -> list[Any]:
    allowed = _section_kinds(kind, doc_type)
    if not allowed:
        return []
    return plan_extraction_chunks(
        context.sections,
        context.pages,
        context.tables,
        ",".join(allowed),
        budget,
    )


def _section_kinds(kind: str, doc_type: str) -> tuple[str, ...]:
    private = _PRIVATE_DOC_KINDS.get(kind)
    if private is not None:
        return ("*",) if doc_type in private else ()
    return _SECTION_KINDS.get(kind, ())


def _map_chunks(
    *,
    kind: str,
    chunks: list[Any],
    context: Any,
    document_id: uuid.UUID,
    org_id: uuid.UUID,
    model: str,
) -> list[RawFact]:
    """One LLM call per batch of slices (X17); a batch whose output is unusable is split in half and retried."""
    prompt = contracts.prompt_text(kind, PROMPT_VERSION)
    max_tokens, max_slices = contracts.extract_batching()
    raw: list[RawFact] = []
    pending = batch_slices(chunks, max_tokens, max_slices)
    calls = 0
    while pending:
        batch = pending.pop(0)
        calls += 1
        try:
            response = _complete_batch(kind, prompt, batch, document_id, org_id)
        except NexusError as exc:
            if exc.code != "LLM_OUTPUT_INVALID" or len(batch) == 1:
                raise
            half = len(batch) // 2
            logger.warning(
                "extract: {kind} batch of {n} slices unusable ({detail}); splitting",
                kind=kind,
                n=len(batch),
                detail=exc.detail[:120],
            )
            pending[:0] = [batch[:half], batch[half:]]
            continue
        raw.extend(
            _facts_from_response(
                response,
                expected_kind=kind,
                context=context,
                document_id=document_id,
                model=model,
                batch=batch,
            )
        )
    if chunks:
        logger.info(
            "extract: {kind} {slices} slices in {calls} calls",
            kind=kind,
            slices=len(chunks),
            calls=calls,
        )
    return raw


def _complete_batch(
    kind: str, prompt: str, batch: list[Any], document_id: uuid.UUID, org_id: uuid.UUID
) -> dict[str, Any]:
    messages = [
        {"role": "system", "content": prompt},
        {
            "role": "user",
            "content": json.dumps(
                {
                    "fact_kind": kind,
                    "slices": [
                        {
                            "section_path": chunk.section_path,
                            "page_start": chunk.page_start,
                            "page_end": chunk.page_end,
                            "is_table": chunk.is_table,
                            "text": chunk.text,
                        }
                        for chunk in batch
                    ],
                },
                ensure_ascii=False,
            ),
        },
    ]
    return complete_json(
        purpose="extract",
        messages=messages,
        schema=contracts.extraction_schema(),
        source_document_ids=[document_id],
        org_id=org_id,
        prompt_version=PROMPT_VERSION,
    )


def _verify_pages(context: Any) -> dict[int, str]:
    if not context.verify_pages:
        context.verify_pages = pages_with_tables(context.pages, context.tables)
    return context.verify_pages


def _facts_from_response(
    response: dict[str, Any],
    *,
    expected_kind: str,
    context: Any,
    document_id: uuid.UUID,
    model: str,
    batch: list[Any],
) -> list[RawFact]:
    items = response.get("facts")
    if not isinstance(items, list):
        logger.warning("extract: ignoring response without a facts array for {kind}", kind=expected_kind)
        return []

    facts: list[RawFact] = []
    for item in items:
        if not isinstance(item, dict):
            logger.warning("extract: dropping non-object {kind} fact", kind=expected_kind)
            continue
        kind = item.get("kind")
        if kind != expected_kind:
            logger.warning(
                "extract: dropping fact of unexpected kind {actual} while extracting {expected}",
                actual=kind,
                expected=expected_kind,
            )
            continue
        payload = item.get("payload")
        if not isinstance(payload, dict):
            logger.warning("extract: dropping {kind} fact without an object payload", kind=expected_kind)
            continue
        try:
            jsonschema.validate(instance=payload, schema=contracts.payload_schema(expected_kind))
        except jsonschema.ValidationError as exc:
            logger.warning(
                "extract: dropping {kind} fact with invalid payload: {error}",
                kind=expected_kind,
                error=exc.message,
            )
            continue

        quote = item.get("quote")
        page_start = item.get("page_start")
        page_end = item.get("page_end")
        if not isinstance(quote, str) or not quote:
            logger.warning("extract: dropping {kind} fact without a quote", kind=expected_kind)
            continue
        if not isinstance(page_start, int) or not isinstance(page_end, int):
            logger.warning("extract: dropping {kind} fact with invalid page numbers", kind=expected_kind)
            continue
        if page_start < 1 or page_end < page_start or page_end - page_start > 1:
            logger.warning(
                "extract: dropping {kind} fact with page range {start}-{end}",
                kind=expected_kind,
                start=page_start,
                end=page_end,
            )
            continue

        ocr = any(page in context.ocr_pages for page in range(page_start, page_end + 1))
        check = verify_quote(quote, _verify_pages(context), page_start, page_end, ocr=ocr)
        facts.append(
            RawFact(
                kind=expected_kind,
                payload=payload,
                quote=quote,
                page_start=page_start,
                page_end=page_end,
                document_id=str(document_id),
                verify_status=check.status,
                similarity=check.similarity,
                model=model,
                prompt_version=PROMPT_VERSION,
                chunk_ordinal=slice_for_fact(batch, page_start, quote).ordinal,
            )
        )
    return facts


def _resolve_project(*, org_id: uuid.UUID, actor: str, project_id: uuid.UUID, run_no: int) -> dict:
    del actor, run_no
    with session_scope(org_id) as session:
        project = _ProjectRepo(session).get(project_id)
        if project is None:
            raise NexusError("PROJECT_NOT_FOUND", f"project {project_id} not found")
        facts = resolution_repo.load_project_facts(session, project_id)
        existing = resolution_repo.load_existing_entities(session)
        alias_map = resolution_repo.load_alias_map(session)
        project_title = project.title
        issuer_key = project.issuer_key
        previous_issuer = project.issuer_entity_id
        preserve_issuer = project.scenario == "kyb"
        if preserve_issuer and previous_issuer is None:
            raise NexusError("VALIDATION_ERROR", "KYB project has no verified subject")

    digest = resolution_repo.facts_digest(facts)
    task_key = f"{project_id}:resolve:{digest}:v{RESOLVE_TASK_VERSION}"
    cached = common_tasks.begin(
        task_key=task_key,
        step="resolve",
        org_id=org_id,
        project_id=project_id,
        celery_id=_current_task_id(),
    )
    if cached is not None:
        return cached

    result = _persist_resolution(
        org_id=org_id,
        project_id=project_id,
        project_title=project_title,
        issuer_key=issuer_key,
        previous_issuer=previous_issuer,
        preserve_issuer=preserve_issuer,
        facts=facts,
        existing=existing,
        alias_map=alias_map,
    )
    result["degraded_level"] = degrade.noted_level()
    return common_tasks.finish(task_key=task_key, result=result)


def _persist_resolution(
    *,
    org_id: uuid.UUID,
    project_id: uuid.UUID,
    project_title: str,
    issuer_key: str,
    previous_issuer: uuid.UUID | None,
    preserve_issuer: bool,
    facts: list[Fact],
    existing: list[Any],
    alias_map: dict[str, str],
) -> dict:
    inputs = [
        RawFact(
            kind=fact.kind,
            payload=fact.payload,
            quote=fact.quote,
            page_start=fact.page_start,
            page_end=fact.page_end,
            document_id=str(fact.document_id),
            person_scope_key=issuer_key,
            merge_key=fact.merge_key,
            fact_id=str(fact.id),
        )
        for fact in facts
    ]
    resolution = resolve_entities(inputs, aliases=alias_map, existing=existing)
    fact_ids = {index: fact.id for index, fact in enumerate(facts)}
    private_keys = {
        link.entity_key
        for link in resolution.links
        if 0 <= link.fact_index < len(facts) and facts[link.fact_index].org_id is not None
    }

    entity_ids: dict[str, uuid.UUID] = {}
    entities_matched = 0
    for ref in resolution.entities:
        if ref.entity_id is not None:
            entity_ids[ref.key] = uuid.UUID(str(ref.entity_id))
            entities_matched += 1

    entities_created = _persist_entities(
        resolution,
        entity_ids=entity_ids,
        private_keys=private_keys,
        org_id=org_id,
    )
    aliases_created = _persist_aliases(
        resolution,
        entity_ids=entity_ids,
        private_keys=private_keys,
        fact_ids=fact_ids,
        org_id=org_id,
    )
    candidates_created = _persist_candidates(
        resolution,
        entity_ids=entity_ids,
        private_keys=private_keys,
        fact_ids=fact_ids,
        org_id=org_id,
    )
    facts_linked = _backfill_facts(
        resolution,
        facts=facts,
        entity_ids=entity_ids,
        org_id=org_id,
    )
    if not preserve_issuer:
        issuer_id, issuer_created = _ensure_issuer(
            resolution,
            entity_ids=entity_ids,
            project_title=project_title,
            previous_issuer=previous_issuer,
            org_id=org_id,
        )
        if issuer_created:
            entities_created += 1
        if issuer_id is not None:
            with session_scope(org_id) as session:
                resolution_repo.set_project_issuer(session, project_id=project_id, entity_id=issuer_id)

    return {
        "entities_created": entities_created,
        "entities_matched": entities_matched,
        "aliases_created": aliases_created,
        "candidates_created": candidates_created,
        "facts_linked": facts_linked,
    }


def _persist_entities(
    resolution: ResolutionResult,
    *,
    entity_ids: dict[str, uuid.UUID],
    private_keys: set[str],
    org_id: uuid.UUID,
) -> int:
    groups: dict[uuid.UUID | None, list[Any]] = {None: [], org_id: []}
    for ref in resolution.entities:
        if ref.entity_id is not None:
            continue
        groups[org_id if ref.key in private_keys else None].append(ref)

    created = 0
    for scope, refs in groups.items():
        if not refs:
            continue
        with session_scope(scope) as session:
            for ref in refs:
                entity_id, was_created = resolution_repo.ensure_entity(session, ref, org_id=scope)
                entity_ids[ref.key] = entity_id
                created += int(was_created)
    return created


def _persist_aliases(
    resolution: ResolutionResult,
    *,
    entity_ids: dict[str, uuid.UUID],
    private_keys: set[str],
    fact_ids: dict[int, uuid.UUID],
    org_id: uuid.UUID,
) -> int:
    groups: dict[uuid.UUID | None, list[Any]] = {None: [], org_id: []}
    for alias in resolution.aliases:
        if alias.entity_key not in entity_ids:
            continue
        groups[org_id if alias.entity_key in private_keys else None].append(alias)

    created = 0
    for scope, aliases in groups.items():
        if not aliases:
            continue
        with session_scope(scope) as session:
            for alias in aliases:
                source_fact_id = (
                    fact_ids.get(alias.source_fact_index) if alias.source_fact_index is not None else None
                )
                created += int(
                    resolution_repo.ensure_alias(
                        session,
                        entity_id=entity_ids[alias.entity_key],
                        alias=alias,
                        org_id=scope,
                        source_fact_id=source_fact_id,
                    )
                )
    return created


def _persist_candidates(
    resolution: ResolutionResult,
    *,
    entity_ids: dict[str, uuid.UUID],
    private_keys: set[str],
    fact_ids: dict[int, uuid.UUID],
    org_id: uuid.UUID,
) -> int:
    created = 0
    for candidate in resolution.candidates:
        a_id = entity_ids.get(candidate.entity_a_key)
        b_id = entity_ids.get(candidate.entity_b_key)
        if a_id is None or b_id is None or a_id == b_id:
            # Both keys resolved onto one existing entity: nothing left to review (entity_a_id < entity_b_id).
            continue
        private = candidate.entity_a_key in private_keys or candidate.entity_b_key in private_keys
        scope = org_id if private else None
        with session_scope(scope) as session:
            created += int(
                resolution_repo.ensure_candidate(
                    session,
                    candidate=candidate,
                    entity_a_id=a_id,
                    entity_b_id=b_id,
                    org_id=scope,
                    fact_ids=fact_ids,
                )
            )
    return created


def _backfill_facts(
    resolution: ResolutionResult,
    *,
    facts: list[Fact],
    entity_ids: dict[str, uuid.UUID],
    org_id: uuid.UUID,
) -> int:
    links: dict[int, dict[str, uuid.UUID]] = {}
    for link in resolution.links:
        entity_id = entity_ids.get(link.entity_key)
        if entity_id is None or not (0 <= link.fact_index < len(facts)):
            continue
        links.setdefault(link.fact_index, {})[link.role] = entity_id

    groups: dict[uuid.UUID | None, list[tuple[uuid.UUID, dict[str, uuid.UUID]]]] = {
        None: [],
        org_id: [],
    }
    for index, roles in links.items():
        fact = facts[index]
        scope = None if fact.org_id is None else org_id
        groups[scope].append((fact.id, roles))

    for scope, rows in groups.items():
        if not rows:
            continue
        with session_scope(scope) as session:
            for fact_id, roles in rows:
                resolution_repo.backfill_fact_entities(
                    session,
                    fact_id=fact_id,
                    subject_entity_id=roles.get("subject"),
                    object_entity_id=roles.get("object"),
                )
    return len(links)


def _ensure_issuer(
    resolution: ResolutionResult,
    *,
    entity_ids: dict[str, uuid.UUID],
    project_title: str,
    previous_issuer: uuid.UUID | None,
    org_id: uuid.UUID,
) -> tuple[uuid.UUID | None, bool]:
    wanted = normalize_text(project_title)
    for ref in resolution.entities:
        if ref.kind == "company" and normalize_text(ref.name) == wanted:
            return entity_ids.get(ref.key), False
    if previous_issuer is not None:
        return previous_issuer, False

    with session_scope(None) as session:
        row = resolution_repo.find_company_by_name(session, project_title)
        if row is None:
            row = resolution_repo.create_public_company(session, project_title)
            return row.id, True
        return row.id, False
