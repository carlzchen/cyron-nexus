"""Private-material extraction: contracts, visit records and confirmations (T54).

The task is deliberately separate from :mod:`nexus_extract_worker.tasks`: private documents are
processed in the institution scope only, always use the local model (`data_class=private`), and
only produce the three private fact kinds. Scanned/OCR pages use the fuzzy quote check and pages
below the OCR confidence threshold never participate in rules (spec 10.3, 11.2, US-23 AC3, US-26).
"""

from __future__ import annotations

import copy
import hashlib
import json
import uuid
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any

import jsonschema
import yaml
from loguru import logger

from nexus_common import degrade
from nexus_common import llm as common_llm
from nexus_common import tasks as common_tasks
from nexus_common.config import get_settings
from nexus_common.db import session_scope
from nexus_common.errors import NexusError
from nexus_common.llm import complete_json
from nexus_extract_worker.repo import contracts
from nexus_extract_worker.repo import private as private_repo
from nexus_extract_worker.service.batching import batch_slices, slice_for_fact
from nexus_extract_worker.service.merge import MergedFact, QuoteSource, VerifyStatus
from nexus_extract_worker.service.normalize import normalize_text
from nexus_extract_worker.service.planning import plan_extraction_chunks
from nexus_extract_worker.service.quotes import pages_with_tables, verify_quote

#: Celery task contract version (contracts/tasks.yaml#extract.extract_private_document).
TASK_VERSION = 1
#: Private prompts: prompts/private/<kind>.v1.md.
PROMPT_VERSION = "v1"

KIND_BY_DOC_TYPE: dict[str, str] = {
    "contract": "contract_term",
    "visit_record": "visit_record",
    "confirmation": "confirmation",
}

DEFAULT_PRIVATE_MODEL = "openai/nexus-qwen3-1.7b-extract"
DEFAULT_PRIVATE_BUDGET = 3000
#: One local-model call carries at most this many slices (the small model degrades on long batches).
_MAX_BATCH_SLICES = 4

#: Fields that identify one minimal credible unit. `contract_term` must keep three contracts on
#: one page apart even when they share a counterparty (edge case: 3 contracts on one page).
_PRIVATE_IDENTITY: dict[str, tuple[str, ...]] = {
    "contract_term": ("counterparty_name", "subject", "signed_on"),
    "visit_record": ("visited_on", "interviewee_name", "org_name"),
    "confirmation": ("confirmee_name", "confirmation_type", "as_of"),
}
_PRIVATE_SUBJECT: dict[str, str] = {
    "contract_term": "counterparty_name",
    "visit_record": "interviewee_name",
    "confirmation": "confirmee_name",
}
_PRIVATE_OBJECT: dict[str, str] = {"visit_record": "org_name"}


@dataclass(slots=True, frozen=True)
class _WholeDocumentSection:
    """Private documents have no prospectus section tree: all pages are one routing unit."""

    ordinal: int
    start_page: int
    end_page: int
    path: str = ""
    kind: str = "other"


@dataclass(slots=True, frozen=True)
class _PrivateFact:
    kind: str
    payload: dict[str, Any]
    quote: str
    page_start: int
    page_end: int
    verify_status: VerifyStatus
    similarity: float | None
    chunk_ordinal: int


def extract_private_document(
    *,
    org_id: uuid.UUID,
    project_id: uuid.UUID,
    run_no: int,
    document_id: uuid.UUID,
    doc_type: str,
) -> dict[str, Any]:
    """Contract: contracts/tasks.yaml#extract.extract_private_document.

    The caller (the Celery task) runs inside `task_context(org_id, actor, ...)`. Every read and write
    below uses the institution session; a public/platform document is rejected instead of falling
    back to `session_scope(None)`.
    """
    task_key = f"{project_id}:extract_private:{document_id}:v{TASK_VERSION}"
    cached = common_tasks.begin(
        task_key=task_key,
        step="extract",
        org_id=org_id,
        project_id=project_id,
        run_no=run_no,
        celery_id=_current_task_id(),
        document_id=document_id,
    )
    if cached is not None:
        return cached

    with session_scope(org_id) as session:
        document = private_repo.get_document(session, document_id)
    if document is None or document.org_id is None or document.org_id != org_id:
        raise NexusError(
            "DOCUMENT_NOT_FOUND", f"private document {document_id} not found in this organisation"
        )
    document_org_id = document.org_id
    if getattr(document, "parse_status", None) == "failed":
        raise NexusError("VALIDATION_ERROR", f"private document {document_id} failed to parse")

    kind = KIND_BY_DOC_TYPE.get(doc_type)
    if kind is None:
        # `other` is a valid vault doc_type but has no private fact kind: succeed with zero facts.
        return common_tasks.finish(
            task_key=task_key,
            result=_result(document_id, [], runs=0),
        )

    with session_scope(org_id) as session:
        context = private_repo.load_context(session, document_id)
    if context is None or not context.pages:
        raise NexusError("DOCUMENT_NOT_FOUND", f"document {document_id} has no parsed pages")

    model, budget = private_extract_route()
    with session_scope(org_id) as session:
        model_version_id = private_repo.local_model_version_id(session, model)
    with session_scope(org_id) as session:
        run = private_repo.start_run(
            session,
            org_id=org_id,
            project_id=project_id,
            document_id=document_id,
            fact_kind=kind,
            model=model,
            model_version_id=model_version_id,
            prompt_version=PROMPT_VERSION,
        )
        run_id = run.id

    chunks = _plan_chunks(context, budget)
    try:
        raw = _map_chunks(
            kind=kind,
            chunks=chunks,
            context=context,
            document_id=document_id,
            org_id=org_id,
            model=model,
            budget=budget,
        )
        merged = _merge_private_facts(raw, document_id=document_id, model=model)
        with session_scope(org_id) as session:
            private_repo.retire_other_facts(
                session, document_id=document_id, fact_kind=kind, keep_run_id=run_id
            )
        written = []
        if merged:
            with session_scope(org_id) as session:
                written = private_repo.write_facts(
                    session,
                    extraction_run_id=run_id,
                    document_id=document_id,
                    document_org_id=document_org_id,
                    facts=merged,
                )
        with session_scope(org_id) as session:
            private_repo.finish_run(
                session,
                run_id=run_id,
                status="succeeded",
                chunk_count=len(chunks),
                degraded_level=degrade.noted_level(),
            )
    except BaseException:
        with session_scope(org_id) as session:
            private_repo.finish_run(
                session,
                run_id=run_id,
                status="failed",
                chunk_count=len(chunks),
                degraded_level=degrade.noted_level(),
            )
        raise

    return common_tasks.finish(
        task_key=task_key,
        result=_result(document_id, written, runs=1),
    )


def _current_task_id() -> str:
    from nexus_common.context import task_id_var

    return task_id_var.get()


def private_extract_route() -> tuple[str, int]:
    """Primary model and input budget of routes.yaml#purposes.extract.private."""
    routes_path = Path(common_llm.__file__).with_name("routes.yaml")
    try:
        with routes_path.open(encoding="utf-8") as handle:
            primary = yaml.safe_load(handle)["purposes"]["extract"]["private"]["primary"]
        return str(primary["model"]), int(primary["chunk_budget_tokens"])
    except (OSError, KeyError, TypeError, ValueError):
        return DEFAULT_PRIVATE_MODEL, DEFAULT_PRIVATE_BUDGET


def prompt_text(kind: str) -> str:
    path = Path(__file__).resolve().parent / "prompts" / "private" / f"{kind}.{PROMPT_VERSION}.md"
    return path.read_text(encoding="utf-8")


def _result(document_id: uuid.UUID, written: Sequence[Any], *, runs: int) -> dict[str, Any]:
    return {
        "document_id": str(document_id),
        "facts_total": len(written),
        "facts_verified": sum(1 for fact in written if fact.verify_status == "verified"),
        "facts_fuzzy": sum(1 for fact in written if fact.verify_status == "verified_fuzzy"),
        "facts_unverified": sum(1 for fact in written if fact.verify_status == "unverified"),
        "runs": runs,
        "degraded_level": degrade.noted_level(),
    }


def _plan_chunks(context: private_repo.PrivateContext, budget: int) -> list[Any]:
    pages = context.pages
    if not pages:
        return []
    section = _WholeDocumentSection(ordinal=0, start_page=min(pages), end_page=max(pages))
    return plan_extraction_chunks([section], pages, context.tables, "*", budget)


def _map_chunks(
    *,
    kind: str,
    chunks: list[Any],
    context: private_repo.PrivateContext,
    document_id: uuid.UUID,
    org_id: uuid.UUID,
    model: str,
    budget: int,
) -> list[_PrivateFact]:
    """One local-model call per batch; an unusable batch is split unless it is already one slice."""
    prompt = prompt_text(kind)
    verify_pages = pages_with_tables(context.pages, context.tables)
    raw: list[_PrivateFact] = []
    pending = batch_slices(chunks, budget, _MAX_BATCH_SLICES)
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
                "private extract: {kind} batch of {n} slices unusable; splitting",
                kind=kind,
                n=len(batch),
            )
            pending[:0] = [batch[:half], batch[half:]]
            continue
        raw.extend(
            _facts_from_response(
                response,
                expected_kind=kind,
                context=context,
                verify_pages=verify_pages,
                document_id=document_id,
                model=model,
                batch=batch,
            )
        )
    if chunks:
        logger.info(
            "private extract: {kind} {slices} slices in {calls} calls",
            kind=kind,
            slices=len(chunks),
            calls=calls,
        )
    return raw


def _complete_batch(
    kind: str,
    prompt: str,
    batch: Sequence[Any],
    document_id: uuid.UUID,
    org_id: uuid.UUID,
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


def _facts_from_response(
    response: dict[str, Any],
    *,
    expected_kind: str,
    context: private_repo.PrivateContext,
    verify_pages: Mapping[int, str],
    document_id: uuid.UUID,
    model: str,
    batch: Sequence[Any],
) -> list[_PrivateFact]:
    items = response.get("facts")
    if not isinstance(items, list):
        logger.warning(
            "private extract: ignoring response without a facts array for {kind}", kind=expected_kind
        )
        return []

    facts: list[_PrivateFact] = []
    for item in items:
        if not isinstance(item, dict):
            logger.warning("private extract: dropping non-object {kind} fact", kind=expected_kind)
            continue
        if item.get("kind") != expected_kind:
            logger.warning(
                "private extract: dropping fact of unexpected kind while extracting {kind}",
                kind=expected_kind,
            )
            continue
        payload = item.get("payload")
        if not isinstance(payload, dict):
            logger.warning(
                "private extract: dropping {kind} fact without an object payload", kind=expected_kind
            )
            continue
        try:
            jsonschema.validate(instance=payload, schema=contracts.payload_schema(expected_kind))
        except jsonschema.ValidationError as exc:
            logger.warning(
                "private extract: dropping {kind} fact with invalid payload at {path}",
                kind=expected_kind,
                path="/".join(str(part) for part in exc.absolute_path) or "<root>",
            )
            continue

        quote = item.get("quote")
        page_start = item.get("page_start")
        page_end = item.get("page_end")
        if not isinstance(quote, str) or not quote:
            logger.warning("private extract: dropping {kind} fact without a quote", kind=expected_kind)
            continue
        if not isinstance(page_start, int) or not isinstance(page_end, int):
            logger.warning(
                "private extract: dropping {kind} fact with invalid page numbers", kind=expected_kind
            )
            continue
        if page_start < 1 or page_end < page_start or page_end - page_start > 1:
            logger.warning(
                "private extract: dropping {kind} fact with page range {start}-{end}",
                kind=expected_kind,
                start=page_start,
                end=page_end,
            )
            continue

        pages = range(page_start, page_end + 1)
        ocr = any(_page_is_ocr(context, page_no) for page_no in pages)
        if _low_confidence_pages(context, pages):
            # US-03 AC3 / T54 edge case: low-confidence OCR facts are stored but never used by rules.
            status: VerifyStatus = "unverified"
            similarity: float | None = None
        else:
            check = verify_quote(quote, verify_pages, page_start, page_end, ocr=ocr)
            status = check.status
            similarity = check.similarity

        facts.append(
            _PrivateFact(
                kind=expected_kind,
                payload=payload,
                quote=quote,
                page_start=page_start,
                page_end=page_end,
                verify_status=status,
                similarity=similarity,
                chunk_ordinal=slice_for_fact(batch, page_start, quote).ordinal,
            )
        )
    return facts


def _page_is_ocr(context: private_repo.PrivateContext, page_no: int) -> bool:
    info = context.page_info.get(page_no)
    return bool(info and info.ocr)


def _low_confidence_pages(context: private_repo.PrivateContext, pages: range) -> bool:
    threshold = float(get_settings().ocr_confidence_threshold)
    for page_no in pages:
        info = context.page_info.get(page_no)
        if info is None:
            continue
        if info.low_confidence:
            return True
        if info.ocr and info.ocr_confidence is not None and float(info.ocr_confidence) < threshold:
            return True
    return False


def _merge_private_facts(
    facts: Sequence[_PrivateFact], *, document_id: uuid.UUID, model: str
) -> list[MergedFact]:
    """Merge overlapping slices into minimal credible units (one fact per contract/visit/reply)."""
    groups: dict[str, list[_PrivateFact]] = {}
    for fact in facts:
        groups.setdefault(_merge_key(fact.kind, fact.payload), []).append(fact)

    merged: list[MergedFact] = []
    for key, group in groups.items():
        clusters: list[dict[str, Any]] = []
        members: list[list[_PrivateFact]] = []
        for fact in group:
            for index, payload in enumerate(clusters):
                if _compatible(payload, fact.payload):
                    clusters[index] = _fill_missing(payload, fact.payload)
                    members[index].append(fact)
                    break
            else:
                clusters.append(copy.deepcopy(fact.payload))
                members.append([fact])
        conflict = len(clusters) > 1
        for payload, cluster in zip(clusters, members, strict=True):
            merged.append(
                MergedFact(
                    kind=cluster[0].kind,
                    merge_key=key,
                    payload=payload,
                    quotes=[
                        QuoteSource(
                            quote=item.quote,
                            page_start=item.page_start,
                            page_end=item.page_end,
                            verify_status=item.verify_status,
                            similarity=item.similarity,
                            document_id=str(document_id),
                            chunk_ordinal=item.chunk_ordinal,
                        )
                        for item in cluster
                    ],
                    conflict=conflict,
                    document_id=str(document_id),
                    model=model,
                    prompt_version=PROMPT_VERSION,
                )
            )
    return merged


def _merge_key(kind: str, payload: Mapping[str, Any]) -> str:
    identity = _PRIVATE_IDENTITY.get(kind, ())
    raw = "\x1f".join(f"{name}={_canonical(payload.get(name))}" for name in identity)
    digest = hashlib.sha256(raw.encode("utf-8")).hexdigest()[:16]
    subject = _canonical(payload.get(_PRIVATE_SUBJECT.get(kind, "")))
    obj = _canonical(payload.get(_PRIVATE_OBJECT.get(kind, "")))
    return f"{kind}:{subject}:{obj}:{digest}"


def _compatible(left: Mapping[str, Any], right: Mapping[str, Any]) -> bool:
    """Two payloads agree on every field they both disclose; a missing field is not a conflict."""
    for name in set(left) & set(right):
        left_value = left[name]
        right_value = right[name]
        if left_value is None or right_value is None:
            continue
        if _canonical(left_value) != _canonical(right_value):
            return False
    return True


def _fill_missing(base: dict[str, Any], extra: Mapping[str, Any]) -> dict[str, Any]:
    result = copy.deepcopy(base)
    for name, value in extra.items():
        if value is None:
            continue
        if result.get(name) is None:
            result[name] = copy.deepcopy(value)
    return result


def _canonical(value: Any) -> str:
    """Comparison form: decimals by value, text with whitespace/full-width normalisation."""
    if isinstance(value, Mapping):
        return json.dumps(
            {name: _canonical(item) for name, item in value.items() if name != "raw_text"},
            sort_keys=True,
            ensure_ascii=False,
        )
    if isinstance(value, list | tuple):
        return json.dumps([_canonical(item) for item in value], ensure_ascii=False)
    if value is None:
        return ""
    if isinstance(value, str):
        try:
            number = Decimal(value.strip())
        except (InvalidOperation, ValueError):
            return normalize_text(value)
        return format(number.normalize(), "f")
    if isinstance(value, bool | int):
        return str(value)
    if isinstance(value, float):  # pragma: no cover - contracts forbid float, defensive only
        return format(Decimal(str(value)).normalize(), "f")
    return str(value)
