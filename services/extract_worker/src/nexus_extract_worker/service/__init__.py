"""Pure extraction core: chunk planning, map-reduce merge, quote verification, entity resolution.

Contracts: `contracts/types/facts.schema.json`, `contracts/types/llm/extraction.schema.json`;
decisions: `planning/plan.md`#t11-extract-core, `planning/spec.md` 11–12.
"""

from __future__ import annotations

from nexus_extract_worker.service.merge import (
    MergedFact,
    QuoteSource,
    RawFact,
    merge_facts,
    merge_key_for,
)
from nexus_extract_worker.service.normalize import (
    decimal_str,
    normalize_amount,
    normalize_ratio,
    normalize_text,
    ratio_payload,
)
from nexus_extract_worker.service.planning import ExtractChunk, plan_extraction_chunks
from nexus_extract_worker.service.quotes import QuoteCheck, VerifyStatus, verify_quote
from nexus_extract_worker.service.resolution import (
    AliasRef,
    CandidateEvidence,
    EntityCandidate,
    EntityRef,
    ExistingEntity,
    FactEntityLink,
    ResolutionResult,
    resolve_entities,
)

__all__ = [
    "AliasRef",
    "CandidateEvidence",
    "EntityCandidate",
    "EntityRef",
    "ExistingEntity",
    "ExtractChunk",
    "FactEntityLink",
    "MergedFact",
    "QuoteCheck",
    "QuoteSource",
    "RawFact",
    "ResolutionResult",
    "VerifyStatus",
    "decimal_str",
    "merge_facts",
    "merge_key_for",
    "normalize_amount",
    "normalize_ratio",
    "normalize_text",
    "plan_extraction_chunks",
    "ratio_payload",
    "resolve_entities",
    "verify_quote",
]
