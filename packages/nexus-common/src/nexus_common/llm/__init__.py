"""LLM routing (architecture.md 4.7). Worker-owned (task common-llm)."""

from __future__ import annotations

import uuid
from typing import Any, Literal

Purpose = Literal["extract", "qa", "draft", "map_columns"]
DataClass = Literal["public", "private"]


def complete_json(
    purpose: Purpose,
    messages: list[dict[str, str]],
    schema: dict[str, Any],
    *,
    data_class: DataClass,
    org_id: uuid.UUID | None,
    prompt_version: str,
) -> dict[str, Any]:
    """Route by llm/routes.yaml, call via LiteLLM through the breaker, validate against `schema`
    (one repair retry), report to Langfuse, note degradation when the fallback model is used.
    private data + org not allowing cloud -> local only; local unavailable -> NexusError('LOCAL_MODEL_UNAVAILABLE').
    settings.llm_fake -> use nexus_common.llm.testing.FakeLLM."""
    raise NotImplementedError("task common-llm")


def count_tokens(text: str, model: str) -> int:
    """Conservative estimate in M1: CJK chars count 1 each, other chars 1 per 4 (ceil)."""
    raise NotImplementedError("task common-llm")


def chunk_budget(purpose: Purpose, model: str) -> int:
    """Input-token budget per chunk from routes.yaml."""
    raise NotImplementedError("task common-llm")
