"""Assemble, filter and split the distillation dataset (spec §20, M4).

The dataset is built from **verified** facts produced by DeepSeek and the slice text they were extracted
from.  A sample is one chat conversation in the shape the extraction prompts expect::

    system    prompts/extract/<kind>.v2.md
    user      {"fact_kind": "<kind>", "slices": [{"section_path", "page_start", "page_end",
                                                  "is_table", "text"}]}
    assistant {"facts": [{"kind", "payload", "quote", "page_start", "page_end"}, ...]}

Everything that does not need Postgres is a pure function:
:func:`build_samples`, :func:`split_samples` and :func:`write_jsonl`.
:func:`load_records` is the only database entry point; it reads public documents through
``session_scope(None)`` (RLS keeps organisation-private rows out) and uses the stored retrieval
``chunks`` as the slice text.  Extraction slices are not persisted (data-model.md#chunks), so chunks
are the closest stored representation of "the text around the fact".

Splitting is **by document**, never by fact: the same document can only appear in one of
train/valid/test (spec §20: 训练和评测数据严格按公司划分，不交叉).
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any

import jsonschema

from nexus_extract_worker.service.normalize import normalize_text
from nexus_finetune.schemas import (
    PROMPT_VERSION,
    extraction_schema,
    payload_schema,
)

__all__ = [
    "DatasetRecords",
    "FactRecord",
    "Sample",
    "SliceRecord",
    "SplitResult",
    "build_sample",
    "build_samples",
    "load_records",
    "read_jsonl",
    "split_samples",
    "write_jsonl",
]

#: Only facts whose quote passed verification are used as labels (spec §11.2).
VERIFY_STATUSES: frozenset[str] = frozenset({"verified", "verified_fuzzy"})


@dataclass(frozen=True, slots=True)
class FactRecord:
    """One row of ``facts`` (only the columns needed to build a label)."""

    doc_id: str
    kind: str
    payload: Mapping[str, Any]
    quote: str
    page_start: int
    page_end: int
    verify_status: str = "verified"
    merge_key: str | None = None
    fact_id: str | None = None
    slice_id: str | None = None

    def extraction_item(self) -> dict[str, Any]:
        """The item shape required by contracts/types/llm/extraction.schema.json."""
        return {
            "kind": self.kind,
            "payload": dict(self.payload),
            "quote": self.quote,
            "page_start": self.page_start,
            "page_end": self.page_end,
        }


@dataclass(frozen=True, slots=True)
class SliceRecord:
    """One input slice (text + page range + section path), mirroring the extract worker's user JSON."""

    doc_id: str
    fact_kind: str
    section_path: str
    page_start: int
    page_end: int
    is_table: bool
    text: str
    slice_id: str | None = None

    def payload(self) -> dict[str, Any]:
        return {
            "section_path": self.section_path,
            "page_start": self.page_start,
            "page_end": self.page_end,
            "is_table": self.is_table,
            "text": self.text,
        }


@dataclass(slots=True)
class Sample:
    """One chat sample plus the bookkeeping needed for leak-free splitting."""

    doc_id: str
    fact_kind: str
    is_private: bool
    messages: list[dict[str, str]]
    label: dict[str, Any]


@dataclass(slots=True)
class DatasetRecords:
    """Raw records returned by :func:`load_records` (facts already paired with a slice)."""

    facts: list[FactRecord] = field(default_factory=list)
    slices: list[SliceRecord] = field(default_factory=list)
    private_doc_ids: frozenset[str] = frozenset()
    dropped_facts: int = 0


@dataclass(slots=True)
class SplitResult:
    """Document-level split; the three lists are disjoint by construction."""

    train: list[Sample] = field(default_factory=list)
    valid: list[Sample] = field(default_factory=list)
    test: list[Sample] = field(default_factory=list)
    train_docs: list[str] = field(default_factory=list)
    valid_docs: list[str] = field(default_factory=list)
    test_docs: list[str] = field(default_factory=list)

    @property
    def all_samples(self) -> list[Sample]:
        return [*self.train, *self.valid, *self.test]


def _validate_extraction(document: Mapping[str, Any], root: Path | None = None) -> None:
    """Validate the assistant object against the contract, including each payload schema."""
    jsonschema.validate(instance=dict(document), schema=extraction_schema(root))
    for item in document["facts"]:
        kind = item["kind"]
        jsonschema.validate(instance=item["payload"], schema=payload_schema(kind, root))


def _fact_sort_key(fact: FactRecord) -> tuple[int, int, str, str]:
    return (fact.page_start, fact.page_end, fact.kind, fact.quote)


def _fact_in_slice(fact: FactRecord, slice_: SliceRecord, normalized_slice: str) -> bool:
    """A fact belongs to a slice when its pages are covered, or its quote is literally in the text.

    The quote fallback matters when a stored chunk starts/ends inside a fact's two-page window: the
    quote still proves the fact came from that text (and keeps the label honest).  When the loader
    recorded an explicit pairing (``slice_id``), that pairing wins and overlapping chunks cannot
    steal each other's facts.
    """
    if fact.slice_id is not None and slice_.slice_id is not None:
        return fact.slice_id == slice_.slice_id
    if slice_.page_start <= fact.page_start and fact.page_end <= slice_.page_end:
        return True
    quote = normalize_text(fact.quote)
    return bool(quote) and quote in normalized_slice


def build_sample(
    slice_: SliceRecord,
    facts: Sequence[FactRecord],
    prompt: str,
    *,
    root: Path | None = None,
) -> Sample:
    """Build one chat sample from a slice and the facts extracted from it.

    Raises:
        jsonschema.ValidationError: a label does not satisfy the extraction / payload contract.
        ValueError: no facts were supplied for this slice.
    """
    selected = sorted((fact for fact in facts if fact.kind == slice_.fact_kind), key=_fact_sort_key)
    if not selected:
        raise ValueError(f"slice for {slice_.fact_kind!r} on {slice_.doc_id} has no facts")

    label: dict[str, Any] = {"facts": [fact.extraction_item() for fact in selected]}
    _validate_extraction(label, root)

    user = json.dumps(
        {"fact_kind": slice_.fact_kind, "slices": [slice_.payload()]},
        ensure_ascii=False,
    )
    assistant = json.dumps(label, ensure_ascii=False)
    return Sample(
        doc_id=slice_.doc_id,
        fact_kind=slice_.fact_kind,
        is_private=False,
        messages=[
            {"role": "system", "content": prompt},
            {"role": "user", "content": user},
            {"role": "assistant", "content": assistant},
        ],
        label=label,
    )


def build_samples(
    facts: Iterable[FactRecord],
    slices: Iterable[SliceRecord],
    prompts: Mapping[str, str],
    *,
    private_doc_ids: Iterable[str] = (),
    root: Path | None = None,
) -> list[Sample]:
    """Assemble samples, dropping unverified facts and private documents.

    A fact is used in at most one sample.  Slices are processed in a deterministic order so the same
    input always produces the same JSONL (important for reproducible training/eval runs).
    """
    private = {str(doc_id) for doc_id in private_doc_ids}
    pools: dict[tuple[str, str], list[FactRecord]] = {}
    for fact in sorted(facts, key=lambda item: (item.doc_id, item.kind, *_fact_sort_key(item))):
        if fact.verify_status not in VERIFY_STATUSES:
            continue
        if fact.doc_id in private:
            continue
        pools.setdefault((fact.doc_id, fact.kind), []).append(fact)

    ordered_slices = sorted(
        slices,
        key=lambda item: (
            item.doc_id,
            item.fact_kind,
            item.page_start,
            item.page_end,
            item.section_path,
            item.text,
            item.slice_id or "",
        ),
    )
    samples: list[Sample] = []
    seen: set[tuple[str, str, int, int, str, str]] = set()
    for slice_ in ordered_slices:
        if slice_.doc_id in private:
            continue
        key = (
            slice_.doc_id,
            slice_.fact_kind,
            slice_.page_start,
            slice_.page_end,
            slice_.text,
            slice_.slice_id or "",
        )
        if key in seen:
            continue
        pool = pools.get((slice_.doc_id, slice_.fact_kind))
        if not pool:
            continue
        prompt = prompts.get(slice_.fact_kind)
        if prompt is None:
            raise ValueError(f"no system prompt supplied for fact kind {slice_.fact_kind!r}")

        normalized_slice = normalize_text(slice_.text)
        matched: list[FactRecord] = []
        remaining: list[FactRecord] = []
        for fact in pool:
            if _fact_in_slice(fact, slice_, normalized_slice):
                matched.append(fact)
            else:
                remaining.append(fact)
        if not matched:
            continue
        pools[(slice_.doc_id, slice_.fact_kind)] = remaining
        seen.add(key)
        samples.append(build_sample(slice_, matched, prompt, root=root))
    return samples


def _document_order(documents: Sequence[str], seed: int) -> list[str]:
    """Deterministic shuffle: order documents by sha256(seed:doc_id).

    Using a hash instead of ``random`` keeps the split reproducible across Python versions and avoids
    pulling non-cryptographic randomness into a data pipeline (bandit S311).
    """
    return sorted(
        documents,
        key=lambda doc_id: hashlib.sha256(f"{seed}:{doc_id}".encode()).hexdigest(),
    )


def _split_sizes(count: int, valid_ratio: float, test_ratio: float) -> tuple[int, int]:
    """(valid docs, test docs), guaranteeing at least one doc per set when there are enough docs."""
    if count <= 1:
        return 0, 0
    if count == 2:
        return 0, 1
    test = max(1, min(count - 2, round(count * test_ratio)))
    valid = max(1, min(count - test - 1, round(count * valid_ratio)))
    return valid, test


def split_samples(
    samples: Sequence[Sample],
    *,
    seed: int = 42,
    train_ratio: float = 0.8,
    valid_ratio: float = 0.1,
    test_ratio: float = 0.1,
) -> SplitResult:
    """Split samples by document; private documents are removed.

    Raises:
        ValueError: ratios are negative / do not sum to 1.
    """
    for name, value in (
        ("train_ratio", train_ratio),
        ("valid_ratio", valid_ratio),
        ("test_ratio", test_ratio),
    ):
        if value < 0:
            raise ValueError(f"{name} must be >= 0, got {value}")
    if abs(train_ratio + valid_ratio + test_ratio - 1.0) > 1e-6:
        raise ValueError("train_ratio + valid_ratio + test_ratio must equal 1")

    public = [sample for sample in samples if not sample.is_private]
    documents = sorted({sample.doc_id for sample in public})
    ordered = _document_order(documents, seed)
    valid_count, test_count = _split_sizes(len(ordered), valid_ratio, test_ratio)

    valid_docs = set(ordered[:valid_count])
    test_docs = set(ordered[valid_count : valid_count + test_count])
    train_docs = set(ordered[valid_count + test_count :])

    result = SplitResult()
    for sample in public:
        if sample.doc_id in test_docs:
            result.test.append(sample)
        elif sample.doc_id in valid_docs:
            result.valid.append(sample)
        elif sample.doc_id in train_docs:
            result.train.append(sample)
        else:  # pragma: no cover - every public document is assigned above
            raise AssertionError(f"document {sample.doc_id!r} was not assigned to a split")

    # The assignment above is by document; assert the invariant the gate cares about.
    assigned = {
        doc_id
        for doc_ids in (
            {sample.doc_id for sample in result.train},
            {sample.doc_id for sample in result.valid},
            {sample.doc_id for sample in result.test},
        )
        for doc_id in doc_ids
    }
    if (train_docs | valid_docs | test_docs) != assigned:
        raise AssertionError("document-level split invariant violated")

    result.train_docs = sorted(train_docs)
    result.valid_docs = sorted(valid_docs)
    result.test_docs = sorted(test_docs)
    return result


def write_jsonl(samples: Sequence[Sample], path: Path) -> int:
    """Write chat JSONL understood by ``mlx_lm.lora``; returns the number of lines written."""
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8") as handle:
        for sample in samples:
            record = {
                "messages": sample.messages,
                "meta": {"doc_id": sample.doc_id, "fact_kind": sample.fact_kind},
            }
            handle.write(json.dumps(record, ensure_ascii=False))
            handle.write("\n")
    return len(samples)


def read_jsonl(path: Path) -> list[dict[str, Any]]:
    """Read chat JSONL; each line must contain a non-empty ``messages`` array."""
    records: list[dict[str, Any]] = []
    with path.open(encoding="utf-8") as handle:
        for line_no, line in enumerate(handle, start=1):
            if not line.strip():
                continue
            try:
                record = json.loads(line)
            except json.JSONDecodeError as exc:
                raise ValueError(f"{path}:{line_no}: invalid JSON: {exc}") from exc
            if not isinstance(record, dict) or not isinstance(record.get("messages"), list):
                raise ValueError(f"{path}:{line_no}: missing messages array")
            records.append(record)
    return records


# --------------------------------------------------------------------------- Postgres loader


def _section_path(sections: Sequence[Any], page_no: int) -> str:
    candidates = [
        section for section in sections if int(section.start_page) <= page_no <= int(section.end_page)
    ]
    if not candidates:
        return ""
    section = min(
        candidates,
        key=lambda item: (int(item.end_page) - int(item.start_page), int(item.ordinal)),
    )
    return str(section.path)


def _choose_chunk(fact: FactRecord, chunks: Sequence[Any], normalized: Mapping[Any, str]) -> Any | None:
    """Pick the chunk that best contains a fact: quote match first, then full page coverage."""
    quote = normalize_text(fact.quote)
    best: Any | None = None
    best_key: tuple[int, int, int, int, int] | None = None
    for chunk in chunks:
        overlap = min(int(chunk.page_end), fact.page_end) - max(int(chunk.page_start), fact.page_start) + 1
        if overlap <= 0:
            continue
        contains_quote = bool(quote) and quote in normalized.get(chunk.id, "")
        contains_pages = int(chunk.page_start) <= fact.page_start and fact.page_end <= int(chunk.page_end)
        if not contains_quote and not contains_pages:
            # The chunk only overlaps by part of a two-page quote; the page fallback keeps the
            # fact's full evidence instead of training on a truncated slice.
            continue
        key = (
            1 if contains_quote else 0,
            1 if contains_pages else 0,
            -(int(chunk.page_end) - int(chunk.page_start)),
            overlap,
            -int(chunk.ordinal),
        )
        if best_key is None or key > best_key:
            best, best_key = chunk, key
    return best


def _fallback_slice(
    fact: FactRecord,
    pages: Mapping[int, str],
    tables: Sequence[Any],
    sections: Sequence[Any],
) -> SliceRecord:
    """Build a slice from page/table text when a document has no retrieval chunks."""
    parts: list[str] = []
    for page_no in range(fact.page_start, fact.page_end + 1):
        text = pages.get(page_no, "")
        if text:
            parts.append(text)
        for table in tables:
            if int(table.page_start) <= page_no <= int(table.page_end) and table.markdown:
                parts.append(str(table.markdown))
    text = "\n\n".join(parts) or fact.quote
    return SliceRecord(
        doc_id=fact.doc_id,
        fact_kind=fact.kind,
        section_path=_section_path(sections, fact.page_start),
        page_start=fact.page_start,
        page_end=fact.page_end,
        is_table=False,
        text=text,
    )


def load_records() -> DatasetRecords:
    """Read verified public facts plus their slice text from Postgres.

    Public documents only: ``session_scope(None)`` is the platform session, and the query additionally
    filters ``documents.org_id IS NULL``.  Private documents (``org_id`` non-null) are returned in
    ``private_doc_ids`` when visible, so the pure splitter can exclude them as well.
    """
    from sqlalchemy import select

    from nexus_common.db import session_scope
    from nexus_common.models import Chunk, DocTable, Document, Fact, Page, Section

    with session_scope(None) as session:
        fact_rows = list(
            session.execute(
                select(Fact)
                .join(Document, Document.id == Fact.document_id)
                .where(
                    Fact.is_deleted == 0,
                    Document.is_deleted == 0,
                    Document.org_id.is_(None),
                    Fact.verify_status.in_(sorted(VERIFY_STATUSES)),
                )
                .order_by(Fact.document_id, Fact.page_start, Fact.page_end, Fact.kind, Fact.id)
            )
            .scalars()
            .all()
        )
        if not fact_rows:
            return DatasetRecords()

        doc_ids = {row.document_id for row in fact_rows}
        doc_rows = session.execute(
            select(Document.id, Document.org_id).where(
                Document.id.in_(doc_ids),
                Document.is_deleted == 0,
            )
        ).all()
        public_docs = {doc_id for doc_id, org_id in doc_rows if org_id is None}
        private_docs = frozenset(str(doc_id) for doc_id, org_id in doc_rows if org_id is not None)
        fact_rows = [row for row in fact_rows if row.document_id in public_docs]
        if not fact_rows:
            return DatasetRecords(private_doc_ids=private_docs)

        chunks = list(
            session.execute(
                select(Chunk)
                .where(Chunk.document_id.in_(public_docs), Chunk.is_deleted == 0)
                .order_by(Chunk.document_id, Chunk.ordinal)
            )
            .scalars()
            .all()
        )
        sections = list(
            session.execute(
                select(Section)
                .where(Section.document_id.in_(public_docs), Section.is_deleted == 0)
                .order_by(Section.document_id, Section.ordinal)
            )
            .scalars()
            .all()
        )
        pages = list(
            session.execute(
                select(Page)
                .where(Page.document_id.in_(public_docs), Page.is_deleted == 0)
                .order_by(Page.document_id, Page.page_no)
            )
            .scalars()
            .all()
        )
        tables = list(
            session.execute(
                select(DocTable)
                .where(DocTable.document_id.in_(public_docs), DocTable.is_deleted == 0)
                .order_by(DocTable.document_id, DocTable.ordinal)
            )
            .scalars()
            .all()
        )

    chunks_by_doc: dict[Any, list[Any]] = {}
    for chunk in chunks:
        chunks_by_doc.setdefault(chunk.document_id, []).append(chunk)
    normalized_chunks = {chunk.id: normalize_text(chunk.text_) for chunk in chunks}
    sections_by_doc: dict[Any, list[Any]] = {}
    section_paths = {section.id: str(section.path) for section in sections}
    for section in sections:
        sections_by_doc.setdefault(section.document_id, []).append(section)
    pages_by_doc: dict[Any, dict[int, str]] = {}
    for page in pages:
        pages_by_doc.setdefault(page.document_id, {})[int(page.page_no)] = page.text_
    tables_by_doc: dict[Any, list[Any]] = {}
    for table in tables:
        tables_by_doc.setdefault(table.document_id, []).append(table)

    facts: list[FactRecord] = []
    slices_by_key: dict[tuple[Any, ...], SliceRecord] = {}
    for row in fact_rows:
        fact = FactRecord(
            doc_id=str(row.document_id),
            kind=str(row.kind),
            payload=dict(row.payload or {}),
            quote=str(row.quote),
            page_start=int(row.page_start),
            page_end=int(row.page_end),
            verify_status=str(row.verify_status),
            merge_key=str(row.merge_key) if row.merge_key else None,
            fact_id=str(row.id),
        )
        chunk = _choose_chunk(fact, chunks_by_doc.get(row.document_id, []), normalized_chunks)
        if chunk is not None:
            key = ("chunk", chunk.id, fact.kind)
            slice_id = f"chunk:{chunk.id}"
            if key not in slices_by_key:
                slices_by_key[key] = SliceRecord(
                    doc_id=fact.doc_id,
                    fact_kind=fact.kind,
                    section_path=section_paths.get(chunk.section_id, "")
                    or _section_path(sections_by_doc.get(row.document_id, []), fact.page_start),
                    page_start=int(chunk.page_start),
                    page_end=int(chunk.page_end),
                    is_table=bool(chunk.is_table),
                    text=str(chunk.text_),
                    slice_id=slice_id,
                )
        else:
            key = ("pages", fact.doc_id, fact.kind, fact.page_start, fact.page_end)
            slice_id = f"pages:{fact.doc_id}:{fact.kind}:{fact.page_start}:{fact.page_end}"
            if key not in slices_by_key:
                slices_by_key[key] = replace(
                    _fallback_slice(
                        fact,
                        pages_by_doc.get(row.document_id, {}),
                        tables_by_doc.get(row.document_id, []),
                        sections_by_doc.get(row.document_id, []),
                    ),
                    slice_id=slice_id,
                )
        facts.append(replace(fact, slice_id=slice_id))

    return DatasetRecords(
        facts=facts,
        slices=list(slices_by_key.values()),
        private_doc_ids=private_docs,
    )


def build_dataset(
    records: DatasetRecords,
    *,
    prompts: Mapping[str, str] | None = None,
    prompt_version: str = PROMPT_VERSION,
    seed: int = 42,
    train_ratio: float = 0.8,
    valid_ratio: float = 0.1,
    test_ratio: float = 0.1,
    root: Path | None = None,
) -> SplitResult:
    """Build and split samples from loaded records (prompts are loaded from the repo when omitted)."""
    if prompts is None:
        from nexus_finetune.schemas import load_prompts

        prompts = load_prompts(
            {fact.kind for fact in records.facts if fact.verify_status in VERIFY_STATUSES},
            prompt_version,
            root,
        )
    samples = build_samples(
        records.facts,
        records.slices,
        prompts,
        private_doc_ids=records.private_doc_ids,
        root=root,
    )
    return split_samples(
        samples,
        seed=seed,
        train_ratio=train_ratio,
        valid_ratio=valid_ratio,
        test_ratio=test_ratio,
    )
