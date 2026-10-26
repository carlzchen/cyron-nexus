"""Unit tests for nexus_common.llm (T05, architecture.md 4.7)."""

from __future__ import annotations

import json
import uuid
from typing import Any

import pybreaker
import pytest

from nexus_common import degrade
from nexus_common import llm as llm_module
from nexus_common.errors import NexusError
from nexus_common.llm import (
    FakeLLM,
    chunk_budget,
    complete_json,
    count_tokens,
    set_document_org_lookup,
)

SCHEMA: dict[str, Any] = {
    "type": "object",
    "required": ["facts"],
    "properties": {"facts": {"type": "array"}},
    "additionalProperties": False,
}
GOOD = {"facts": [{"name": "示例"}]}
BAD = {"unexpected": True}

ORG_ID = uuid.uuid4()
PUBLIC_DOC = uuid.uuid4()
PRIVATE_DOC = uuid.uuid4()
LOCAL_MODEL = "openai/nexus-qwen3-1.7b-extract"


@pytest.fixture(autouse=True)
def _isolated_llm(monkeypatch: pytest.MonkeyPatch) -> None:
    """No Redis breaker, no injected lookup, isolated degradation notes between tests.

    The real breaker/degrade implementations belong to the parallel T03 task, so the unit tests
    replace them with local recorders and assert the levels this module records.
    """
    monkeypatch.setattr("nexus_common.llm._call_through_breaker", lambda name, fn: fn())
    levels: list[int] = []

    def note(level: int, reason: str) -> None:
        levels.append(int(level))

    monkeypatch.setattr(degrade, "note", note)
    monkeypatch.setattr(degrade, "noted_level", lambda: max(levels, default=0))
    llm_module.set_document_org_lookup(None)


def _install_public_lookup() -> None:
    set_document_org_lookup(lambda document_id: None)


def _complete(**overrides: Any) -> dict[str, Any]:
    kwargs: dict[str, Any] = {
        "source_document_ids": [PUBLIC_DOC],
        "org_id": ORG_ID,
        "prompt_version": "extract.v1",
    }
    kwargs.update(overrides)
    return complete_json(
        "extract",
        [{"role": "user", "content": "抽取事实"}],
        SCHEMA,
        **kwargs,
    )


def test_ac1_fake_extract_response_is_returned_and_recorded() -> None:
    _install_public_lookup()
    with FakeLLM.installed() as fake:
        fake.add("extract", GOOD)

        result = _complete()

    assert result == GOOD
    assert len(fake.calls) == 1
    assert fake.calls[0]["purpose"] == "extract"


def test_ac2_schema_failure_is_repaired_once() -> None:
    _install_public_lookup()
    with FakeLLM.installed() as fake:
        fake.add("extract", BAD)
        fake.add("extract", GOOD)

        result = _complete()

    assert result == GOOD
    assert len(fake.calls) == 2
    # The repair retry carries the validation error back to the model.
    assert "schema" in fake.calls[1]["messages"][-1]["content"]


def test_ac3_two_schema_failures_raise_llm_output_invalid() -> None:
    _install_public_lookup()
    with FakeLLM.installed() as fake:
        fake.add("extract", BAD)
        fake.add("extract", BAD)

        with pytest.raises(NexusError) as excinfo:
            _complete()

    assert excinfo.value.code == "LLM_OUTPUT_INVALID"
    assert len(fake.calls) == 2


def test_ac4_private_document_never_calls_cloud_model(monkeypatch: pytest.MonkeyPatch) -> None:
    set_document_org_lookup(lambda document_id: ORG_ID)
    monkeypatch.setattr("nexus_common.llm._allow_cloud_for_private", lambda org_id: False)
    called_models: list[str] = []

    def failing_raw(purpose: str, model: str, messages: list[dict[str, str]], route: dict[str, Any]) -> Any:
        called_models.append(model)
        raise RuntimeError("vllm is down")

    monkeypatch.setattr("nexus_common.llm._raw_completion", failing_raw)

    with pytest.raises(NexusError) as excinfo:
        _complete(source_document_ids=[PRIVATE_DOC])

    assert excinfo.value.code == "LOCAL_MODEL_UNAVAILABLE"
    assert called_models == [LOCAL_MODEL]
    assert not any(model.startswith("deepseek/") for model in called_models)


def test_ac5_open_primary_breaker_uses_fallback_and_notes_level_3(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _install_public_lookup()

    def breaker(name: str, fn: Any) -> Any:
        if name == "deepseek":
            raise pybreaker.CircuitBreakerError("deepseek breaker is open")
        return fn()

    monkeypatch.setattr("nexus_common.llm._call_through_breaker", breaker)

    with FakeLLM.installed() as fake:
        fake.add("extract", GOOD)

        result = _complete()

    assert result == GOOD
    assert degrade.noted_level() == 3
    assert fake.calls[0]["model"] == LOCAL_MODEL


def test_ac6_count_tokens_cjk_plus_four_ascii() -> None:
    assert count_tokens("发行人ABCD", "deepseek/deepseek-chat") == 4


def test_count_tokens_rounds_non_cjk_up_and_handles_empty_text() -> None:
    assert count_tokens("", "deepseek/deepseek-chat") == 0
    assert count_tokens("ABCD", "deepseek/deepseek-chat") == 1
    assert count_tokens("ABCDE", "deepseek/deepseek-chat") == 2
    assert count_tokens("发行人", "deepseek/deepseek-chat") == 3


def test_chunk_budget_comes_from_the_matching_route() -> None:
    assert chunk_budget("extract", "deepseek/deepseek-chat") == 12000
    assert chunk_budget("extract", LOCAL_MODEL) == 3000
    assert chunk_budget("map_columns", LOCAL_MODEL) == 2000


def test_empty_source_documents_are_treated_as_private(monkeypatch: pytest.MonkeyPatch) -> None:
    # Empty source list -> private; the lookup must not even be consulted.
    def unexpected_lookup(document_id: uuid.UUID) -> uuid.UUID | None:
        raise AssertionError("document lookup must not run for an empty source list")

    set_document_org_lookup(unexpected_lookup)
    monkeypatch.setattr("nexus_common.llm._allow_cloud_for_private", lambda org_id: False)
    called_models: list[str] = []

    def raw(purpose: str, model: str, messages: list[dict[str, str]], route: dict[str, Any]) -> Any:
        called_models.append(model)
        return json.dumps(GOOD)

    monkeypatch.setattr("nexus_common.llm._raw_completion", raw)

    result = _complete(source_document_ids=[])

    assert result == GOOD
    assert called_models == [LOCAL_MODEL]


def test_any_private_source_document_makes_the_call_private() -> None:
    set_document_org_lookup(lambda document_id: ORG_ID if document_id == PRIVATE_DOC else None)

    from nexus_common.llm import _derive_data_class

    assert _derive_data_class([PUBLIC_DOC, PRIVATE_DOC], ORG_ID) == "private"
    assert _derive_data_class([PUBLIC_DOC], ORG_ID) == "public"


def test_draft_without_fallback_raises_upstream_unavailable_and_notes_level_4(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _install_public_lookup()

    def breaker(name: str, fn: Any) -> Any:
        raise RuntimeError(f"{name} is unavailable")

    monkeypatch.setattr("nexus_common.llm._call_through_breaker", breaker)

    with pytest.raises(NexusError) as excinfo:
        complete_json(
            "draft",
            [{"role": "user", "content": "起草"}],
            SCHEMA,
            source_document_ids=[PUBLIC_DOC],
            org_id=ORG_ID,
            prompt_version="draft.v1",
        )

    assert excinfo.value.code == "UPSTREAM_UNAVAILABLE"
    assert degrade.noted_level() == 4


def test_private_langfuse_payload_has_no_message_body(monkeypatch: pytest.MonkeyPatch) -> None:
    set_document_org_lookup(lambda document_id: ORG_ID)
    monkeypatch.setattr("nexus_common.llm._allow_cloud_for_private", lambda org_id: False)
    payloads: list[dict[str, Any]] = []
    monkeypatch.setattr("nexus_common.llm._send_langfuse", payloads.append)

    with FakeLLM.installed() as fake:
        fake.add("extract", GOOD)

        result = _complete(
            source_document_ids=[PRIVATE_DOC],
        )

    assert result == GOOD
    assert len(payloads) == 1
    payload = payloads[0]
    assert payload["data_class"] == "private"
    assert "messages" not in payload
    assert "output" not in payload
    serialized = json.dumps(payload, ensure_ascii=False)
    assert "抽取事实" not in serialized
    assert "示例" not in serialized


def test_public_langfuse_payload_keeps_prompt_metadata_and_body(monkeypatch: pytest.MonkeyPatch) -> None:
    _install_public_lookup()
    payloads: list[dict[str, Any]] = []
    monkeypatch.setattr("nexus_common.llm._send_langfuse", payloads.append)

    with FakeLLM.installed() as fake:
        fake.add("extract", GOOD)

        _complete()

    assert payloads[0]["data_class"] == "public"
    assert payloads[0]["messages"][0]["content"] == "抽取事实"


def test_usage_of_reads_deepseek_cache_fields() -> None:
    from nexus_common.llm import usage_of

    raw = {
        "usage": {
            "prompt_tokens": 1000,
            "prompt_cache_hit_tokens": 384,
            "prompt_cache_miss_tokens": 616,
            "completion_tokens": 50,
        }
    }
    assert usage_of(raw) == {"prompt": 1000, "cache_hit": 384, "cache_miss": 616, "completion": 50}


def test_usage_of_falls_back_to_openai_cached_tokens_and_handles_missing_usage() -> None:
    from types import SimpleNamespace

    from nexus_common.llm import usage_of

    raw = SimpleNamespace(
        usage=SimpleNamespace(
            prompt_tokens=700, prompt_tokens_details=SimpleNamespace(cached_tokens=200), completion_tokens=9
        )
    )
    assert usage_of(raw) == {"prompt": 700, "cache_hit": 200, "cache_miss": 500, "completion": 9}
    assert usage_of("{}") is None
