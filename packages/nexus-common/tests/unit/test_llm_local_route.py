"""Unit tests for the private/local vLLM route in nexus_common.llm (task T32)."""

from __future__ import annotations

import json
import uuid
from pathlib import Path
from typing import Any

import pytest
import yaml

from nexus_common import degrade
from nexus_common import llm as llm_module
from nexus_common.config import get_settings
from nexus_common.errors import NexusError, TransientError
from nexus_common.llm import FakeLLM, complete_json, set_document_org_lookup

SCHEMA: dict[str, Any] = {
    "type": "object",
    "required": ["facts"],
    "properties": {"facts": {"type": "array"}},
    "additionalProperties": False,
}
GOOD = {"facts": [{"name": "合同条款"}]}
ORG_ID = uuid.uuid4()
PRIVATE_DOC = uuid.uuid4()
PUBLIC_DOC = uuid.uuid4()
PRIVATE_MODEL = "openai/nexus-qwen3-1.7b-extract"
DEEPSEEK_MODEL = "deepseek/deepseek-chat"
PROMPT = "私有合同的付款条款是什么"


@pytest.fixture(autouse=True)
def _isolated_llm(monkeypatch: pytest.MonkeyPatch) -> Any:
    """No Redis breaker, no DB lookups, no real Langfuse; keep state isolated between tests."""
    monkeypatch.setattr("nexus_common.llm._call_through_breaker", lambda name, fn: fn())
    monkeypatch.setattr(degrade, "note", lambda level, reason: None)
    monkeypatch.setattr("nexus_common.llm._send_langfuse", lambda payload: None)
    monkeypatch.setattr("nexus_common.llm._allow_cloud_for_private", lambda org_id: False)
    monkeypatch.setattr("nexus_common.llm._local_model_required", lambda: False)
    llm_module.set_document_org_lookup(None)
    get_settings.cache_clear()
    yield
    llm_module.set_document_org_lookup(None)
    get_settings.cache_clear()


def _private(**overrides: Any) -> dict[str, Any]:
    set_document_org_lookup(lambda document_id: ORG_ID)
    kwargs: dict[str, Any] = {
        "source_document_ids": [PRIVATE_DOC],
        "org_id": ORG_ID,
        "prompt_version": "extract.v1",
    }
    kwargs.update(overrides)
    return complete_json(
        "extract",
        [{"role": "user", "content": PROMPT}],
        SCHEMA,
        **kwargs,
    )


def _public(**overrides: Any) -> dict[str, Any]:
    set_document_org_lookup(lambda document_id: None)
    kwargs: dict[str, Any] = {
        "source_document_ids": [PUBLIC_DOC],
        "org_id": ORG_ID,
        "prompt_version": "extract.v1",
    }
    kwargs.update(overrides)
    return complete_json("extract", [{"role": "user", "content": "公开招股书"}], SCHEMA, **kwargs)


# --------------------------------------------------------------------- AC2
def test_private_never_falls_back_to_deepseek(monkeypatch: pytest.MonkeyPatch) -> None:
    breaker_calls: list[str] = []
    raw_calls: list[str] = []

    def breaker(name: str, fn: Any) -> Any:
        breaker_calls.append(name)
        if name == "vllm":
            raise RuntimeError("vllm is down")
        return fn()

    def raw(purpose: str, model: str, messages: list[dict[str, str]], route: dict[str, Any]) -> Any:
        raw_calls.append(model)
        return json.dumps(GOOD)

    monkeypatch.setattr("nexus_common.llm._call_through_breaker", breaker)
    monkeypatch.setattr("nexus_common.llm._raw_completion", raw)

    with FakeLLM.installed() as fake:
        with pytest.raises(NexusError) as exc_info:
            _private()

    assert exc_info.value.code == "LOCAL_MODEL_UNAVAILABLE"
    # Neither the test fake nor a cloud model was invoked.
    assert fake.calls == []
    assert raw_calls == []
    assert "deepseek" not in breaker_calls


def test_local_model_required_blocks_cloud_route(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("nexus_common.llm._allow_cloud_for_private", lambda org_id: True)
    monkeypatch.setattr("nexus_common.llm._local_model_required", lambda: True)
    monkeypatch.setattr(
        "nexus_common.llm._route_config",
        lambda purpose, data_class: (
            {"primary": {"provider": "deepseek", "model": DEEPSEEK_MODEL}} if data_class == "private" else {}
        ),
    )

    with FakeLLM.installed() as fake:
        fake.add("extract", GOOD)
        with pytest.raises(NexusError) as exc_info:
            _private()

    assert exc_info.value.code == "LOCAL_MODEL_UNAVAILABLE"
    assert fake.calls == []


# --------------------------------------------------------------------- AC3
def test_private_allowed_by_org_reports_metadata_only(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("nexus_common.llm._allow_cloud_for_private", lambda org_id: True)
    payloads: list[dict[str, Any]] = []
    monkeypatch.setattr("nexus_common.llm._send_langfuse", payloads.append)

    def breaker(name: str, fn: Any) -> Any:
        if name == "vllm":
            raise RuntimeError("vllm is down")
        return fn()

    monkeypatch.setattr("nexus_common.llm._call_through_breaker", breaker)

    with FakeLLM.installed() as fake:
        fake.add("extract", GOOD)
        result = _private()

    assert result == GOOD
    assert fake.calls[0]["model"] == DEEPSEEK_MODEL
    payload = payloads[-1]
    assert payload["data_class"] == "private"
    assert payload["allowed_by_org"] is True
    assert "messages" not in payload
    assert "output" not in payload
    serialized = json.dumps(payload, ensure_ascii=False)
    assert PROMPT not in serialized
    assert "合同条款" not in serialized


def test_private_allowed_by_org_but_local_preferred(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("nexus_common.llm._allow_cloud_for_private", lambda org_id: True)
    payloads: list[dict[str, Any]] = []
    monkeypatch.setattr("nexus_common.llm._send_langfuse", payloads.append)

    with FakeLLM.installed() as fake:
        fake.add("extract", GOOD)
        result = _private()

    assert result == GOOD
    assert [call["model"] for call in fake.calls] == [PRIVATE_MODEL]
    assert payloads[-1]["data_class"] == "private"
    assert payloads[-1]["allowed_by_org"] is False


def test_public_calls_keep_using_deepseek() -> None:
    with FakeLLM.installed() as fake:
        fake.add("extract", GOOD)
        result = _public()

    assert result == GOOD
    assert fake.calls[0]["model"] == DEEPSEEK_MODEL


# --------------------------------------------------------------------- AC4
def test_private_route_uses_routes_yaml_model_and_vllm_url(monkeypatch: pytest.MonkeyPatch) -> None:
    vllm_url = "http://127.0.0.1:8299/v1"
    monkeypatch.setenv("NEXUS_VLLM_URL", vllm_url)
    monkeypatch.setenv("NEXUS_LLM_FAKE", "false")
    get_settings.cache_clear()
    captured: dict[str, Any] = {}

    def fake_completion(**kwargs: Any) -> dict[str, Any]:
        captured.update(kwargs)
        return {"choices": [{"message": {"content": json.dumps(GOOD)}}]}

    monkeypatch.setattr(llm_module.litellm, "completion", fake_completion)

    result = _private()

    assert result == GOOD
    routes = yaml.safe_load((Path(llm_module.__file__).with_name("routes.yaml")).read_text(encoding="utf-8"))
    private_route = routes["purposes"]["extract"]["private"]["primary"]
    assert private_route["provider"] == "vllm"
    assert private_route["data_class"] == "private"
    assert captured["model"] == private_route["model"]
    assert captured["api_base"] == vllm_url


def test_lora_adapter_served_name_stays_the_private_route_model() -> None:
    routes = yaml.safe_load((Path(llm_module.__file__).with_name("routes.yaml")).read_text(encoding="utf-8"))
    for purpose in ("extract", "qa", "draft", "map_columns"):
        for data_class in ("private",):
            primary = routes["purposes"][purpose][data_class]["primary"]
            assert primary["provider"] == "vllm"
            assert primary["data_class"] == data_class
            assert primary["model"] == PRIVATE_MODEL


# ------------------------------------------------------- vLLM failure edge cases
@pytest.mark.parametrize(
    "error",
    [TransientError("POST /v1/chat/completions returned 500"), TimeoutError("vllm timed out")],
    ids=["http-500", "timeout"],
)
def test_vllm_transient_errors_are_not_retried_on_cloud(
    monkeypatch: pytest.MonkeyPatch, error: BaseException
) -> None:
    models: list[str] = []

    def breaker(name: str, fn: Any) -> Any:
        if name == "vllm":
            raise error
        return fn()

    def raw(purpose: str, model: str, messages: list[dict[str, str]], route: dict[str, Any]) -> Any:
        models.append(model)
        return json.dumps(GOOD)

    monkeypatch.setattr("nexus_common.llm._call_through_breaker", breaker)
    monkeypatch.setattr("nexus_common.llm._raw_completion", raw)

    with FakeLLM.installed() as fake:
        with pytest.raises(TransientError):
            _private()

    assert fake.calls == []
    assert models == []


def test_transient_vllm_error_never_uses_cloud_even_when_org_allows_it(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr("nexus_common.llm._allow_cloud_for_private", lambda org_id: True)

    def breaker(name: str, fn: Any) -> Any:
        if name == "vllm":
            raise TransientError("POST /v1/chat/completions returned 500")
        return fn()

    monkeypatch.setattr("nexus_common.llm._call_through_breaker", breaker)

    with FakeLLM.installed() as fake:
        fake.add("extract", GOOD)
        with pytest.raises(TransientError):
            _private()

    assert fake.calls == []


def test_vllm_non_json_is_output_invalid_and_not_retried_on_cloud() -> None:
    with FakeLLM.installed() as fake:
        fake.add("extract", "this is not json")

        with pytest.raises(NexusError) as exc_info:
            _private()

    assert exc_info.value.code == "LLM_OUTPUT_INVALID"
    # Two local attempts (initial + one repair) and no cloud fallback.
    assert [call["model"] for call in fake.calls] == [PRIVATE_MODEL, PRIVATE_MODEL]


def test_private_unavailable_is_local_model_error_even_without_registered_fake() -> None:
    def breaker(name: str, fn: Any) -> Any:
        if name == "vllm":
            raise ConnectionError("connection refused")
        return fn()

    with FakeLLM.installed():
        with pytest.raises(NexusError) as exc_info:
            complete_json(
                "extract",
                [{"role": "user", "content": PROMPT}],
                SCHEMA,
                source_document_ids=[],
                org_id=ORG_ID,
                prompt_version="extract.v1",
            )

    assert exc_info.value.code == "LOCAL_MODEL_UNAVAILABLE"
