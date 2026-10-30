"""LLM routing (architecture.md 4.7). Worker-owned (task common-llm)."""

from __future__ import annotations

import json
import math
import re
import uuid
from collections.abc import Callable
from functools import lru_cache, partial
from pathlib import Path
from typing import Any, Literal

import jsonschema
import litellm
import yaml
from loguru import logger

from nexus_common import degrade
from nexus_common.config import get_settings
from nexus_common.context import trace_id_var
from nexus_common.errors import NexusError, TransientError
from nexus_common.llm.testing import FakeLLM, active_fake
from nexus_common.resilience import call_with_breaker

Purpose = Literal["extract", "qa", "draft", "map_columns"]
DataClass = Literal["public", "private"]  # derived inside complete_json
DocumentOrgLookup = Callable[[uuid.UUID], uuid.UUID | None]

_ROUTES_PATH = Path(__file__).with_name("routes.yaml")
_CJK_RE = re.compile(r"[\u3040-\u30ff\u3400-\u4dbf\u4e00-\u9fff\uf900-\ufaff\uac00-\ud7af]")
#: A document that cannot be looked up is treated as private (fail closed).
_MISSING_DOCUMENT_ORG = uuid.UUID(int=0)

_document_org_lookup: DocumentOrgLookup | None = None


def set_document_org_lookup(fn: DocumentOrgLookup | None) -> None:
    """Inject the `documents.org_id` lookup used to derive data_class (tests replace it)."""
    global _document_org_lookup
    _document_org_lookup = fn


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
    data_class = _derive_data_class(source_document_ids, org_id)
    if data_class == "private":
        return _complete_private(purpose, messages, schema, org_id=org_id, prompt_version=prompt_version)
    return _complete_public(
        purpose,
        messages,
        schema,
        data_class="public",
        prompt_version=prompt_version,
        allowed_by_org=False,
    )


def _complete_private(
    purpose: Purpose,
    messages: list[dict[str, str]],
    schema: dict[str, Any],
    *,
    org_id: uuid.UUID | None,
    prompt_version: str,
) -> dict[str, Any]:
    """Private data: local vLLM first; cloud only when the org explicitly allows it."""
    local_error: BaseException | None = None
    transient_error: TransientError | None = None
    route = _optional_model_config(_route_config(purpose, "private"), "primary")

    if route is None:
        local_error = NexusError("LOCAL_MODEL_UNAVAILABLE", f"no local model configured for {purpose}")
    elif _route_provider(route) != "vllm":
        # Fail closed: a private route that points at a cloud provider is a configuration error.
        local_error = NexusError("LOCAL_MODEL_UNAVAILABLE", f"private route for {purpose} is not local")
    else:
        try:
            return _call_route(
                purpose,
                route,
                messages,
                schema,
                data_class="private",
                prompt_version=prompt_version,
                allowed_by_org=False,
            )
        except NexusError as exc:
            if exc.code == "LLM_OUTPUT_INVALID":
                # Never repair/retry an invalid local answer on the cloud model.
                raise
            if exc.code == "UPSTREAM_UNAVAILABLE":
                local_error = exc
            else:
                raise
        except Exception as exc:
            if _is_transient_error(exc):
                transient_error = exc if isinstance(exc, TransientError) else TransientError(str(exc))
            else:
                local_error = exc

    if transient_error is not None:
        # A 5xx/timeout from the local server is retried by the task runner; private content is
        # never replayed on a cloud model because of a transient local failure.
        degrade.note(4, f"llm: local model transient failure for private purpose {purpose}")
        raise transient_error

    allow_cloud = _allow_cloud_for_private(org_id) and not _local_model_required()
    if allow_cloud:
        degrade.note(3, f"llm: private {purpose} allowed on cloud by the organisation")
        return _complete_public(
            purpose,
            messages,
            schema,
            data_class="private",
            prompt_version=prompt_version,
            allowed_by_org=True,
        )
    if local_error is None:
        local_error = NexusError("LOCAL_MODEL_UNAVAILABLE", f"local model failed for {purpose}")
    degrade.note(4, f"llm: local model unavailable for private purpose {purpose}")
    raise NexusError(
        "LOCAL_MODEL_UNAVAILABLE", f"local model failed for {purpose}: {local_error}"
    ) from local_error


def _complete_public(
    purpose: Purpose,
    messages: list[dict[str, str]],
    schema: dict[str, Any],
    *,
    data_class: DataClass,
    prompt_version: str,
    allowed_by_org: bool,
) -> dict[str, Any]:
    """Public route (also used for private data when the org allows cloud LLMs)."""
    config = _route_config(purpose, "public")
    primary = _optional_model_config(config, "primary")
    if primary is None:
        raise NexusError("UPSTREAM_UNAVAILABLE", f"no primary model configured for {purpose}")
    try:
        return _call_route(
            purpose,
            primary,
            messages,
            schema,
            data_class=data_class,
            prompt_version=prompt_version,
            allowed_by_org=allowed_by_org,
        )
    except NexusError as exc:
        if exc.code == "LLM_OUTPUT_INVALID":
            raise
        primary_error: BaseException = exc
    except Exception as exc:
        primary_error = exc

    fallback = _optional_model_config(config, "fallback")
    if fallback is None:
        degrade.note(4, f"llm: primary unavailable for {purpose} and no fallback")
        raise NexusError("UPSTREAM_UNAVAILABLE", f"model unavailable for {purpose}") from primary_error

    degrade.note(int(fallback.get("degrade_level", 3)), f"llm: fallback to {fallback['model']} for {purpose}")
    try:
        return _call_route(
            purpose,
            fallback,
            messages,
            schema,
            data_class=data_class,
            prompt_version=prompt_version,
            allowed_by_org=allowed_by_org,
        )
    except NexusError as exc:
        if exc.code == "LLM_OUTPUT_INVALID":
            raise
        fallback_error: BaseException = exc
    except Exception as exc:
        fallback_error = exc
    degrade.note(4, f"llm: fallback unavailable for {purpose}")
    raise NexusError("UPSTREAM_UNAVAILABLE", f"all models unavailable for {purpose}") from fallback_error


def count_tokens(text: str, model: str) -> int:
    """Conservative estimate in M1: CJK chars count 1 each, other chars 1 per 4 (ceil)."""
    del model  # M1 has no real tokenizer; the signature is fixed for M4.
    cjk = len(_CJK_RE.findall(text))
    return cjk + math.ceil((len(text) - cjk) / 4)


def chunk_budget(purpose: Purpose, model: str) -> int:
    """Input-token budget per chunk from routes.yaml (public and private routes)."""
    config = _purpose_config(purpose)
    for data_class in ("public", "private"):
        section = config.get(data_class)
        if not isinstance(section, dict):
            continue
        for key in ("primary", "fallback"):
            route = _optional_model_config(section, key)
            if route is not None and route["model"] == model:
                return int(route["chunk_budget_tokens"])
    raise ValueError(f"model {model!r} is not configured for purpose {purpose!r}")


# --- routing table -------------------------------------------------------------------------------


@lru_cache(maxsize=1)
def _routes() -> dict[str, Any]:
    with _ROUTES_PATH.open(encoding="utf-8") as handle:
        document = yaml.safe_load(handle)
    if not isinstance(document, dict) or not isinstance(document.get("purposes"), dict):
        raise ValueError(f"invalid LLM routing table: {_ROUTES_PATH}")
    return document["purposes"]


def _purpose_config(purpose: Purpose) -> dict[str, Any]:
    try:
        config = _routes()[purpose]
    except KeyError as exc:
        raise ValueError(f"unknown LLM purpose: {purpose!r}") from exc
    if not isinstance(config, dict):
        raise ValueError(f"invalid LLM route for purpose {purpose!r}")
    return config


def _optional_model_config(config: dict[str, Any], key: str) -> dict[str, Any] | None:
    route = config.get(key)
    if route is None:
        return None
    if not isinstance(route, dict) or not route.get("model"):
        raise ValueError(f"invalid {key} LLM route: {route!r}")
    return route


def _model_config(config: dict[str, Any], key: str) -> dict[str, Any]:
    route = _optional_model_config(config, key)
    if route is None:
        raise NexusError("UPSTREAM_UNAVAILABLE", f"no {key} model configured")
    return route


def _route_config(purpose: Purpose, data_class: DataClass) -> dict[str, Any]:
    """The primary/fallback block for one (purpose, data_class) pair; empty when not configured."""
    section = _purpose_config(purpose).get(data_class)
    return section if isinstance(section, dict) else {}


def _local_route(config: dict[str, Any]) -> dict[str, Any] | None:
    for key in ("primary", "fallback"):
        route = _optional_model_config(config, key)
        if route is not None and _is_local(route):
            return route
    return None


def _is_local(route: dict[str, Any]) -> bool:
    return _route_provider(route) == "vllm" or bool(route.get("api_base_setting"))


def _route_provider(route: dict[str, Any]) -> str:
    provider = route.get("provider")
    if isinstance(provider, str) and provider:
        return provider
    model = str(route.get("model", ""))
    return "deepseek" if model.startswith("deepseek/") else "vllm"


def _breaker_name(route: dict[str, Any]) -> str:
    return "deepseek" if _route_provider(route) == "deepseek" else "vllm"


def _local_model_required() -> bool:
    """T31 setting; absent on older checkouts -> False (routing table already forces vllm)."""
    return bool(getattr(get_settings(), "local_model_required", False))


def _is_transient_error(exc: BaseException) -> bool:
    """5xx/429/timeouts from the local server are transient; connection failures are unavailability."""
    if isinstance(exc, TransientError):
        return True
    if isinstance(exc, TimeoutError):
        return True
    transient_names = {
        "Timeout",
        "APITimeoutError",
        "ConnectTimeout",
        "ReadTimeout",
        "WriteTimeout",
        "PoolTimeout",
        "InternalServerError",
        "ServiceUnavailableError",
        "RateLimitError",
    }
    return any(cls.__name__ in transient_names for cls in type(exc).__mro__)


# --- data classification -------------------------------------------------------------------------


def _derive_data_class(source_document_ids: list[uuid.UUID], org_id: uuid.UUID | None) -> DataClass:
    if not source_document_ids:
        return "private"
    for document_id in source_document_ids:
        if _document_org(document_id, org_id) is not None:
            return "private"
    return "public"


def _document_org(document_id: uuid.UUID, org_id: uuid.UUID | None) -> uuid.UUID | None:
    if _document_org_lookup is not None:
        return _document_org_lookup(document_id)
    try:
        return _default_document_org_lookup(document_id, org_id)
    except Exception:
        logger.warning(
            "llm: document org lookup failed for {document_id}; treating it as private",
            document_id=document_id,
        )
        return _MISSING_DOCUMENT_ORG


def _default_document_org_lookup(document_id: uuid.UUID, org_id: uuid.UUID | None) -> uuid.UUID | None:
    from sqlalchemy import select

    from nexus_common.db import session_scope
    from nexus_common.models import Document

    with session_scope(org_id) as session:
        row = session.execute(select(Document.org_id).where(Document.id == document_id)).first()
    if row is None:
        # Unknown/deleted document: conservative private classification.
        return _MISSING_DOCUMENT_ORG
    return row[0]


def _allow_cloud_for_private(org_id: uuid.UUID | None) -> bool:
    if org_id is None:
        return False
    try:
        from sqlalchemy import select

        from nexus_common.db import session_scope
        from nexus_common.models import OrgSetting

        with session_scope(org_id) as session:
            value = session.execute(
                select(OrgSetting.allow_cloud_llm_for_private).where(OrgSetting.org_id == org_id)
            ).scalar_one_or_none()
        return bool(value)
    except Exception:
        logger.warning("llm: org_settings lookup failed; cloud LLM stays disabled for private data")
        return False


# --- model invocation ----------------------------------------------------------------------------


def _call_through_breaker(name: str, fn: Callable[[], Any]) -> Any:
    """Indirection so tests can fake a breaker without Redis."""
    return call_with_breaker(name, fn)


def _raw_completion(
    purpose: str,
    model: str,
    messages: list[dict[str, str]],
    route: dict[str, Any],
) -> Any:
    settings = get_settings()
    fake = active_fake()
    if fake is not None:
        return fake.respond(purpose, messages, model)
    if settings.llm_fake:
        raise RuntimeError("NEXUS_LLM_FAKE is enabled but no FakeLLM is installed")

    kwargs: dict[str, Any] = {
        "model": model,
        "messages": messages,
        "response_format": {"type": "json_object"},
        "max_tokens": int(route.get("max_output_tokens", 1000)),
    }
    api_base_setting = route.get("api_base_setting")
    if api_base_setting:
        kwargs["api_base"] = getattr(settings, str(api_base_setting))
        kwargs["api_key"] = settings.service_token.get_secret_value() or "not-needed"
    else:
        kwargs["api_base"] = settings.deepseek_base_url
        kwargs["api_key"] = settings.deepseek_api_key.get_secret_value()
    return litellm.completion(**kwargs)


def usage_of(raw: Any) -> dict[str, int] | None:
    """Token usage of one completion: prompt, cache hit/miss, completion (DeepSeek fields; OpenAI as fallback)."""
    usage = raw.get("usage") if isinstance(raw, dict) else getattr(raw, "usage", None)
    if usage is None:
        return None

    def _get(obj: Any, name: str) -> int | None:
        value = obj.get(name) if isinstance(obj, dict) else getattr(obj, name, None)
        return int(value) if isinstance(value, int | float) else None

    prompt = _get(usage, "prompt_tokens") or 0
    details = (
        usage.get("prompt_tokens_details")
        if isinstance(usage, dict)
        else getattr(usage, "prompt_tokens_details", None)
    )
    hit = _get(usage, "prompt_cache_hit_tokens")
    if hit is None and details is not None:
        hit = _get(details, "cached_tokens")
    hit = hit or 0
    miss = _get(usage, "prompt_cache_miss_tokens")
    return {
        "prompt": prompt,
        "cache_hit": hit,
        "cache_miss": miss if miss is not None else max(0, prompt - hit),
        "completion": _get(usage, "completion_tokens") or 0,
    }


def _log_usage(purpose: str, model: str, raw: Any, attempt: int) -> None:
    """One structured line per LLM call so runtime cost can be reconciled per project (budget.md section 6)."""
    usage = usage_of(raw)
    if usage is None:
        return
    logger.bind(llm_usage={"purpose": purpose, "model": model, "attempt": attempt, **usage}).info(
        "llm usage {purpose} {model} hit={cache_hit} miss={cache_miss} out={completion}",
        purpose=purpose,
        model=model,
        **{k: usage[k] for k in ("cache_hit", "cache_miss", "completion")},
    )


def _call_route(
    purpose: Purpose,
    route: dict[str, Any],
    messages: list[dict[str, str]],
    schema: dict[str, Any],
    *,
    data_class: DataClass,
    prompt_version: str,
    allowed_by_org: bool,
) -> dict[str, Any]:
    model = _route_model(route)
    breaker_name = _breaker_name(route)
    attempt_messages = messages
    for attempt in range(2):
        # Transport/breaker failures are availability problems: let complete_json fall back.
        raw = _call_through_breaker(
            breaker_name,
            partial(_raw_completion, purpose, model, attempt_messages, route),
        )
        _log_usage(purpose, model, raw, attempt)
        try:
            parsed = _parse_response(raw)
        except Exception as exc:
            _report(
                purpose,
                model,
                prompt_version,
                data_class,
                attempt_messages,
                None,
                allowed_by_org=allowed_by_org,
            )
            if attempt == 0:
                attempt_messages = [
                    *attempt_messages,
                    {"role": "user", "content": _repair_prompt(exc)},
                ]
                continue
            logger.warning(
                "llm: {} output is not usable JSON after repair: {}; raw={!r}",
                purpose,
                exc,
                str(raw)[:400],
            )
            raise NexusError(
                "LLM_OUTPUT_INVALID", f"{purpose}: model output is not usable JSON: {exc}"
            ) from exc

        try:
            jsonschema.validate(instance=parsed, schema=schema)
        except jsonschema.ValidationError as exc:
            _report(
                purpose,
                model,
                prompt_version,
                data_class,
                attempt_messages,
                parsed,
                allowed_by_org=allowed_by_org,
            )
            if attempt == 0:
                attempt_messages = [
                    *attempt_messages,
                    {"role": "user", "content": _repair_prompt(exc)},
                ]
                continue
            logger.warning(
                "llm: {} output failed schema validation after repair: {}; raw={!r}",
                purpose,
                exc.message,
                str(raw)[:400],
            )
            raise NexusError(
                "LLM_OUTPUT_INVALID",
                f"{purpose}: model output failed schema validation: {exc.message}",
            ) from exc

        _report(
            purpose,
            model,
            prompt_version,
            data_class,
            attempt_messages,
            parsed,
            allowed_by_org=allowed_by_org,
        )
        return parsed

    raise AssertionError("unreachable: schema repair loop always returns or raises")


def _route_model(route: dict[str, Any]) -> str:
    """Model name for LiteLLM: the routes.yaml entry wins; vllm_model is only a defensive fallback."""
    model = route.get("model")
    if isinstance(model, str) and model:
        return model
    if _route_provider(route) == "vllm":
        fallback = getattr(get_settings(), "vllm_model", "")
        if isinstance(fallback, str) and fallback:
            return fallback
    raise ValueError(f"LLM route has no model: {route!r}")


def _parse_response(raw: Any) -> dict[str, Any]:
    if isinstance(raw, dict) and "choices" not in raw:
        return raw
    if isinstance(raw, str):
        parsed = json.loads(raw)
        if isinstance(parsed, dict):
            return parsed
        raise ValueError("model returned JSON that is not an object")
    choices = raw["choices"] if isinstance(raw, dict) else getattr(raw, "choices", None)
    if not choices:
        raise ValueError("model response has no choices")
    choice = choices[0]
    message = choice["message"] if isinstance(choice, dict) else getattr(choice, "message", None)
    if message is None:
        raise ValueError("model response has no message")
    content = message["content"] if isinstance(message, dict) else getattr(message, "content", None)
    if isinstance(content, dict):
        return content
    if not isinstance(content, str):
        raise ValueError("model response content is not text")
    parsed = json.loads(content)
    if not isinstance(parsed, dict):
        raise ValueError("model returned JSON that is not an object")
    return parsed


def _repair_prompt(error: BaseException) -> str:
    detail = str(error).replace("\n", " ")[:1000]
    return (
        "Your previous answer did not satisfy the required JSON schema. "
        f"Validation error: {detail}. Return only a corrected JSON object."
    )


# --- Langfuse ------------------------------------------------------------------------------------


def _report(
    purpose: Purpose,
    model: str,
    prompt_version: str,
    data_class: DataClass,
    messages: list[dict[str, str]],
    output: dict[str, Any] | None,
    *,
    allowed_by_org: bool = False,
) -> None:
    prompt_text = "\n".join(str(message.get("content", "")) for message in messages)
    payload: dict[str, Any] = {
        "trace_id": trace_id_var.get(),
        "purpose": purpose,
        "model": model,
        "prompt_version": prompt_version,
        "data_class": data_class,
        "allowed_by_org": allowed_by_org,
        "input_tokens": count_tokens(prompt_text, model),
        "output_tokens": count_tokens(json.dumps(output, ensure_ascii=False), model)
        if output is not None
        else 0,
    }
    if data_class == "public":
        payload["messages"] = messages
        payload["output"] = output
    _send_langfuse(payload)


def _send_langfuse(payload: dict[str, Any]) -> None:
    """Best-effort Langfuse upload; private payloads never include message bodies."""
    settings = get_settings()
    if not settings.langfuse_host or not settings.langfuse_public_key:
        return
    try:
        from langfuse import Langfuse

        client = Langfuse(
            host=settings.langfuse_host,
            public_key=settings.langfuse_public_key,
            secret_key=settings.langfuse_secret_key.get_secret_value(),
        )
        trace_api: Any = client
        trace = trace_api.trace(
            id=payload.get("trace_id") or None,
            name=payload["purpose"],
            metadata={
                "purpose": payload["purpose"],
                "model": payload["model"],
                "prompt_version": payload["prompt_version"],
                "data_class": payload["data_class"],
                "allowed_by_org": payload["allowed_by_org"],
            },
        )
        trace.generation(
            name=f"{payload['purpose']}:{payload['model']}",
            model=payload["model"],
            input=payload.get("messages"),
            output=payload.get("output"),
            usage={
                "input": payload["input_tokens"],
                "output": payload["output_tokens"],
                "unit": "TOKENS",
            },
        )
        client.flush()
    except Exception:
        logger.warning("llm: langfuse reporting failed; continuing")


__all__ = [
    "DataClass",
    "DocumentOrgLookup",
    "FakeLLM",
    "Purpose",
    "chunk_budget",
    "complete_json",
    "count_tokens",
    "set_document_org_lookup",
]
