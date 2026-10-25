"""LLM routing (architecture.md 4.7). Worker-owned (task common-llm)."""

from __future__ import annotations

import uuid
from typing import Any, Literal

Purpose = Literal["extract", "qa", "draft", "map_columns"]
DataClass = Literal["public", "private"]  # derived inside complete_json


def complete_json(
    purpose: Purpose,
    messages: list[dict[str, str]],
    schema: dict[str, Any],
    *,
    source_document_ids: list[uuid.UUID],
    org_id: uuid.UUID | None,
    prompt_version: str,
) -> dict[str, Any]:
    """Route by llm/routes.yaml, call via LiteLLM through the breaker, validate against `schema`
    (one repair retry), report to Langfuse, note degradation when the fallback model is used.

    data_class is DERIVED, never passed by callers (review S8): if any of source_document_ids has
    documents.org_id IS NOT NULL (private material) - or the list is empty - the call is "private".
    private + org_settings.allow_cloud_llm_for_private = false -> local route only; local unavailable ->
    NexusError('LOCAL_MODEL_UNAVAILABLE'), never fall back to cloud.
    Langfuse: private calls send metadata only (purpose, model, prompt_version, token counts) - no message text.
    settings.llm_fake -> use nexus_common.llm.testing.FakeLLM."""
    raise NotImplementedError("task common-llm")


def count_tokens(text: str, model: str) -> int:
    """Conservative estimate in M1: CJK chars count 1 each, other chars 1 per 4 (ceil)."""
    raise NotImplementedError("task common-llm")


def chunk_budget(purpose: Purpose, model: str) -> int:
    """Input-token budget per chunk from routes.yaml."""
    raise NotImplementedError("task common-llm")
