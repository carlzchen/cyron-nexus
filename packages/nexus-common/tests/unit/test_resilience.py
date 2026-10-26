"""Worker tests for resilience, locks, degrade and the outbound HTTP client (task common-resilience).

Redis-backed behaviour (breaker state sharing, token bucket, locks, current_level) lives in
`tests/integration/test_resilience_redis.py`; everything here runs without Docker.
"""

from __future__ import annotations

import uuid

import httpx
import pybreaker
import pytest
import respx
from pydantic import SecretStr

from nexus_common import degrade, resilience
from nexus_common.config import get_settings
from nexus_common.context import task_context, trace_id_var
from nexus_common.errors import NexusError, TransientError
from nexus_common.http import EXCHANGE_READ_TIMEOUT_S, client, outbound_principal
from nexus_common.resilience import call_with_breaker, retrying

# --------------------------------------------------------------------------- breakers


def test_unknown_breaker_name_raises_value_error() -> None:
    with pytest.raises(ValueError, match="unknown breaker name"):
        resilience.breaker("not-a-breaker")


def test_call_with_breaker_maps_open_circuit_to_upstream_unavailable(monkeypatch: pytest.MonkeyPatch) -> None:
    class _OpenBreaker:
        def call(self, fn: object, *args: object, **kwargs: object) -> object:
            raise pybreaker.CircuitBreakerError("circuit open")

    monkeypatch.setattr(resilience, "breaker", lambda name: _OpenBreaker())
    with pytest.raises(NexusError) as excinfo:
        call_with_breaker("deepseek", lambda: "unreachable")
    assert excinfo.value.code == "UPSTREAM_UNAVAILABLE"
    assert excinfo.value.status == 502


def test_call_with_breaker_returns_value(monkeypatch: pytest.MonkeyPatch) -> None:
    class _ClosedBreaker:
        def call(self, fn: object, *args: object, **kwargs: object) -> object:
            assert callable(fn)
            return fn(2, 3)  # type: ignore[operator]

    monkeypatch.setattr(resilience, "breaker", lambda name: _ClosedBreaker())
    assert call_with_breaker("deepseek", lambda a, b: a + b, 2, 3) == 5


# --------------------------------------------------------------------------- retry preset


def test_retrying_retries_transient_errors_with_exponential_backoff(monkeypatch: pytest.MonkeyPatch) -> None:
    from tenacity import wait_none

    monkeypatch.setattr(resilience, "RETRY_WAIT", wait_none())
    calls: list[int] = []

    @retrying
    def flaky() -> str:
        calls.append(len(calls))
        if len(calls) < resilience.RETRY_MAX_ATTEMPTS:
            raise TransientError("upstream hiccup")
        return "ok"

    assert flaky() == "ok"
    assert len(calls) == resilience.RETRY_MAX_ATTEMPTS


def test_retrying_reraises_transient_error_after_max_attempts(monkeypatch: pytest.MonkeyPatch) -> None:
    from tenacity import wait_none

    monkeypatch.setattr(resilience, "RETRY_WAIT", wait_none())
    calls: list[int] = []

    @retrying
    def always_down() -> None:
        calls.append(len(calls))
        raise TransientError("still down")

    with pytest.raises(TransientError):
        always_down()
    assert len(calls) == resilience.RETRY_MAX_ATTEMPTS


def test_retrying_does_not_retry_business_errors(monkeypatch: pytest.MonkeyPatch) -> None:
    from tenacity import wait_none

    monkeypatch.setattr(resilience, "RETRY_WAIT", wait_none())
    calls: list[int] = []

    @retrying
    def bad_request() -> None:
        calls.append(len(calls))
        raise NexusError("VALIDATION_ERROR", "nope")

    with pytest.raises(NexusError):
        bad_request()
    assert len(calls) == 1


def test_retrying_is_a_decorator_that_preserves_metadata() -> None:
    @retrying
    def documented(a: int) -> int:
        """docstring"""
        return a

    assert documented.__name__ == "documented"
    assert documented.__doc__ == "docstring"
    assert documented(1) == 1


# --------------------------------------------------------------------------- degrade


def test_noted_level_returns_highest_level() -> None:
    degrade.reset()
    degrade.note(1, "reranker off")
    degrade.note(3, "local llm")
    assert degrade.noted_level() == 3


def test_noted_level_is_zero_without_notes() -> None:
    degrade.reset()
    assert degrade.noted_level() == 0


def test_degrade_notes_are_isolated_between_task_contexts() -> None:
    org = uuid.uuid4()
    with task_context(org, "svc:parse", trace_id="t1"):
        degrade.note(3, "mineru down")
        assert degrade.noted_level() == 3
        assert [n.reason for n in degrade.notes()] == ["mineru down"]
    with task_context(org, "svc:parse", trace_id="t2"):
        assert degrade.noted_level() == 0
        assert degrade.notes() == ()
        degrade.note(1, "embedding skipped")
        assert [n.reason for n in degrade.notes()] == ["embedding skipped"]


def test_degrade_notes_are_isolated_between_threads() -> None:
    import threading

    degrade.reset()
    seen: dict[str, int] = {}

    def worker() -> None:
        with task_context(uuid.uuid4(), "svc:graph", trace_id="thread-task"):
            degrade.note(3, "neo4j open")
            seen["level"] = degrade.noted_level()

    thread = threading.Thread(target=worker)
    thread.start()
    thread.join()
    assert seen["level"] == 3
    assert degrade.noted_level() == 0


def test_degrade_reset_clears_notes() -> None:
    degrade.note(4, "generation paused")
    assert degrade.noted_level() == 4
    degrade.reset()
    assert degrade.noted_level() == 0


def test_degrade_note_records_component_and_level() -> None:
    degrade.reset()
    degrade.note(2, "qcc quota exhausted")
    (entry,) = degrade.notes()
    assert entry.level == 2
    assert entry.reason == "qcc quota exhausted"
    assert entry.component


# --------------------------------------------------------------------------- http client


@respx.mock
def test_client_maps_503_to_transient_error() -> None:
    respx.get("https://sse.test/api/list").mock(return_value=httpx.Response(503))
    http = client("sse", base_url="https://sse.test")
    with pytest.raises(TransientError, match="503"):
        http.get("/api/list")


@respx.mock
def test_client_maps_429_to_transient_error() -> None:
    respx.get("https://sse.test/api/list").mock(return_value=httpx.Response(429))
    http = client("sse", base_url="https://sse.test")
    with pytest.raises(TransientError, match="429"):
        http.get("/api/list")


@respx.mock
def test_client_does_not_raise_on_client_errors() -> None:
    respx.get("https://sse.test/api/list").mock(
        return_value=httpx.Response(404, json={"code": "ISSUER_NOT_FOUND"})
    )
    http = client("sse", base_url="https://sse.test")
    response = http.get("/api/list")
    assert response.status_code == 404


@respx.mock
def test_client_maps_transport_errors_to_transient_error() -> None:
    respx.get("https://sse.test/api/list").mock(side_effect=httpx.ConnectError("connection refused"))
    http = client("sse", base_url="https://sse.test")
    with pytest.raises(TransientError):
        http.get("/api/list")


@respx.mock
def test_client_propagates_current_request_id() -> None:
    route = respx.get("https://sse.test/api/list").mock(return_value=httpx.Response(200, json=[]))
    http = client("sse", base_url="https://sse.test")
    token = trace_id_var.set("0123456789abcdef0123456789abcdef")
    try:
        http.get("/api/list")
    finally:
        trace_id_var.reset(token)
    assert route.calls[0].request.headers["X-Request-ID"] == "0123456789abcdef0123456789abcdef"


@respx.mock
def test_client_keeps_caller_supplied_request_id() -> None:
    route = respx.get("https://sse.test/api/list").mock(return_value=httpx.Response(200, json=[]))
    http = client("sse", base_url="https://sse.test")
    token = trace_id_var.set("aaaaaaaabbbbbbbbccccccccdddddddd")
    try:
        http.get("/api/list", headers={"X-Request-ID": "caller-supplied"})
    finally:
        trace_id_var.reset(token)
    assert route.calls[0].request.headers["X-Request-ID"] == "caller-supplied"


@respx.mock
def test_internal_service_client_sends_service_token(monkeypatch: pytest.MonkeyPatch) -> None:
    settings = get_settings().model_copy(
        update={"service_token": SecretStr("s" * 32), "graph_url": "http://graph.test"}
    )
    monkeypatch.setattr("nexus_common.http.get_settings", lambda: settings)
    route = respx.get("http://graph.test/internal/projects").mock(return_value=httpx.Response(200, json={}))
    http = client("graph")
    http.get("/internal/projects")
    assert route.calls[0].request.headers["X-Nexus-Service-Token"] == "s" * 32


@respx.mock
def test_external_client_does_not_send_service_token(monkeypatch: pytest.MonkeyPatch) -> None:
    settings = get_settings().model_copy(update={"service_token": SecretStr("")})
    monkeypatch.setattr("nexus_common.http.get_settings", lambda: settings)
    route = respx.get("https://sse.test/api/list").mock(return_value=httpx.Response(200, json=[]))
    http = client("sse", base_url="https://sse.test")
    http.get("/api/list")
    assert "X-Nexus-Service-Token" not in route.calls[0].request.headers


@respx.mock
def test_internal_client_sends_bound_principal_header(monkeypatch: pytest.MonkeyPatch) -> None:
    settings = get_settings().model_copy(
        update={"service_token": SecretStr("s" * 32), "graph_url": "http://graph.test"}
    )
    monkeypatch.setattr("nexus_common.http.get_settings", lambda: settings)
    route = respx.get("http://graph.test/internal/projects").mock(return_value=httpx.Response(200, json={}))
    http = client("graph")
    with outbound_principal("eyJvcmciOiJhIn0"):
        http.get("/internal/projects")
    assert route.calls[0].request.headers["X-Nexus-Principal"] == "eyJvcmciOiJhIn0"


@respx.mock
def test_external_client_never_sends_principal_header(monkeypatch: pytest.MonkeyPatch) -> None:
    settings = get_settings().model_copy(update={"service_token": SecretStr("")})
    monkeypatch.setattr("nexus_common.http.get_settings", lambda: settings)
    route = respx.get("https://sse.test/api/list").mock(return_value=httpx.Response(200, json=[]))
    http = client("sse", base_url="https://sse.test")
    with outbound_principal("eyJvcmciOiJhIn0"):
        http.get("/api/list")
    assert "X-Nexus-Principal" not in route.calls[0].request.headers


def test_internal_client_uses_settings_base_urls(monkeypatch: pytest.MonkeyPatch) -> None:
    settings = get_settings()
    monkeypatch.setattr("nexus_common.http.get_settings", lambda: settings)
    assert str(client("graph").base_url).rstrip("/") == settings.graph_url.rstrip("/")
    assert str(client("model_server").base_url).rstrip("/") == settings.model_server_url.rstrip("/")
    assert str(client("ingest").base_url).rstrip("/") == settings.ingest_url.rstrip("/")


def test_client_timeouts_come_from_settings(monkeypatch: pytest.MonkeyPatch) -> None:
    settings = get_settings().model_copy(update={"http_connect_timeout_s": 4.0, "http_read_timeout_s": 42.0})
    monkeypatch.setattr("nexus_common.http.get_settings", lambda: settings)
    default = client("graph")
    assert default.timeout.connect == 4.0
    assert default.timeout.read == 42.0
    exchange = client("sse")
    assert exchange.timeout.read == EXCHANGE_READ_TIMEOUT_S
    override = client("sse", read_timeout_s=7.0)
    assert override.timeout.read == 7.0


def test_breaker_falls_back_to_process_state_when_redis_is_down(monkeypatch: pytest.MonkeyPatch) -> None:
    """Final review: an unreachable Redis made breaker() raise, so MinerU was never called."""
    import pybreaker
    import redis

    from nexus_common import resilience

    def _down() -> redis.Redis:
        raise redis.ConnectionError("connection refused")

    monkeypatch.setattr(resilience, "redis_client", _down)
    resilience.reset_breakers()
    try:
        cb = resilience.breaker("mineru")
        assert isinstance(cb._state_storage, pybreaker.CircuitMemoryStorage)
        assert resilience.call_with_breaker("mineru", lambda: "called") == "called"
    finally:
        resilience.reset_breakers()
