"""T58 unit tests for L0-L4 degradation levels (spec 17.3, US-15 AC2, US-20 AC1)."""

from __future__ import annotations

import uuid
from typing import Any

import pytest
from prometheus_client import REGISTRY

from nexus_common import degrade, nacos
from nexus_common.observability import metrics


class Clock:
    def __init__(self) -> None:
        self.value = 0.0

    def __call__(self) -> float:
        return self.value

    def advance(self, seconds: float) -> None:
        self.value += seconds


class Response:
    def __init__(self, status_code: int, text: str = "") -> None:
        self.status_code = status_code
        self.text = text


class FakeHttp:
    def __init__(self) -> None:
        self.values: dict[str, str] = {}
        self.calls = 0

    def get(self, path: str, params: dict[str, str] | None = None) -> Response:
        assert path == nacos.CONFIG_PATH
        assert params is not None
        self.calls += 1
        key = params["dataId"]
        if key not in self.values:
            return Response(404)
        return Response(200, self.values[key])


class FakeNacos:
    def __init__(self, values: dict[str, Any] | None = None, error: Exception | None = None) -> None:
        self.values = values or {}
        self.error = error

    def get(self, key: str, default: Any = None) -> Any:
        if self.error is not None:
            raise self.error
        return self.values.get(key, default)


@pytest.fixture(autouse=True)
def _clean() -> None:
    degrade.reset()
    degrade.reset_event_writer()
    yield
    degrade.reset()
    degrade.reset_event_writer()
    nacos.reset_client()


# --------------------------------------------------------------------------- max of all sources


def test_max_of_sources(monkeypatch: pytest.MonkeyPatch) -> None:
    """AC2 / interface: max(nacos global, nacos org, redis manual, automatic breaker)."""
    org = uuid.uuid4()
    monkeypatch.setattr(
        degrade,
        "_nacos_sources",
        lambda org_id: [
            degrade.LevelSource(3, "nacos:global", "nacos degrade.level"),
            degrade.LevelSource(2, "nacos:org", "nacos degrade.level.org"),
        ],
    )
    monkeypatch.setattr(
        degrade, "_redis_sources", lambda org_id: [degrade.LevelSource(2, "redis:org", "manual")]
    )
    monkeypatch.setattr(
        degrade,
        "_breaker_sources",
        lambda: [degrade.LevelSource(1, "breaker:model_server", "breaker model_server open")],
    )

    assert degrade.current_level(org) == 3
    sources = degrade.level_sources(org)
    assert {source.source for source in sources} == {
        "nacos:global",
        "nacos:org",
        "redis:org",
        "breaker:model_server",
    }


def test_current_level_defaults_to_zero(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(degrade, "_nacos_sources", lambda org_id: [])
    monkeypatch.setattr(degrade, "_redis_sources", lambda org_id: [])
    monkeypatch.setattr(degrade, "_breaker_sources", lambda: [])
    assert degrade.current_level(None) == 0
    assert degrade.current_level(uuid.uuid4()) == 0


def test_nacos_unavailable_falls_back_to_redis(monkeypatch: pytest.MonkeyPatch) -> None:
    """AC2: Nacos down -> Redis manual level still applies and nothing raises."""
    org = uuid.uuid4()
    monkeypatch.setattr(nacos, "client", lambda: FakeNacos(error=RuntimeError("connection refused")))
    monkeypatch.setattr(
        degrade, "_redis_sources", lambda org_id: [degrade.LevelSource(2, "redis:org", "manual")]
    )
    monkeypatch.setattr(degrade, "_breaker_sources", lambda: [])

    assert degrade.current_level(org) == 2


def test_nacos_global_and_org_levels_are_read(monkeypatch: pytest.MonkeyPatch) -> None:
    org = uuid.uuid4()
    fake = FakeNacos(
        {
            nacos.GLOBAL_DEGRADE_KEY: 1,
            nacos.ORG_DEGRADE_KEY.format(org_id=org): 3,
        }
    )
    monkeypatch.setattr(nacos, "client", lambda: fake)
    monkeypatch.setattr(degrade, "_redis_sources", lambda org_id: [])
    monkeypatch.setattr(degrade, "_breaker_sources", lambda: [])

    assert degrade.current_level(org) == 3
    assert [source.source for source in degrade.level_sources(org)] == ["nacos:global", "nacos:org"]


def test_automatic_sources_map_to_spec_levels(monkeypatch: pytest.MonkeyPatch) -> None:
    class FakeRedis:
        def __init__(self) -> None:
            self.hashes: dict[str, dict[str, str]] = {}

        def hset(self, key: str, field: str, value: str) -> int:
            self.hashes.setdefault(key, {})[field] = value
            return 1

        def expire(self, key: str, seconds: int) -> bool:
            return True

        def hgetall(self, key: str) -> dict[str, str]:
            return dict(self.hashes.get(key, {}))

        def hdel(self, key: str, *fields: str) -> int:
            for field in fields:
                self.hashes.get(key, {}).pop(field, None)
            return len(fields)

    fake = FakeRedis()
    monkeypatch.setattr(degrade, "redis_client", lambda: fake)

    degrade.mark_auto_degrade("deepseek", 3)
    degrade.mark_auto_degrade("neo4j", 3)
    sources = degrade._breaker_sources()
    assert {(s.source, s.level) for s in sources} == {
        ("auto:neo4j", 3),
        ("auto:deepseek", 3),
    }

    degrade.mark_auto_degrade("vllm", 3)
    degrade.mark_auto_degrade("qcc_mcp", 2)
    sources = degrade._breaker_sources()
    assert {(s.source, s.level) for s in sources} == {
        ("auto:deepseek", 3),
        ("auto:vllm", 3),
        ("auto:models", 4),
        ("auto:qcc_mcp", 2),
        ("auto:neo4j", 3),
    }

    # Expired automatic observations disappear immediately.
    fake.hashes[degrade.AUTO_LEVEL_KEY]["deepseek"] = "3:0"
    sources = degrade._breaker_sources()
    assert ("auto:deepseek", 3) not in {(s.source, s.level) for s in sources}


def test_note_records_an_automatic_observation(monkeypatch: pytest.MonkeyPatch) -> None:
    class FakeRedis:
        def __init__(self) -> None:
            self.values: dict[str, str] = {}

        def hset(self, key: str, field: str, value: str) -> int:
            self.values[field] = value
            return 1

        def expire(self, key: str, seconds: int) -> bool:
            return True

        def hgetall(self, key: str) -> dict[str, str]:
            return dict(self.values)

        def hdel(self, key: str, *fields: str) -> int:
            for field in fields:
                self.values.pop(field, None)
            return len(fields)

    fake = FakeRedis()
    monkeypatch.setattr(degrade, "redis_client", lambda: fake)

    degrade.note(3, "deepseek breaker open", component="deepseek")
    sources = degrade._breaker_sources()
    assert ("auto:deepseek", 3) in {(s.source, s.level) for s in sources}


def test_same_component_manual_and_auto_takes_higher_and_records_both(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Edge case: manual L2 + automatic breaker for the same component -> L2, both reasons kept."""
    org = uuid.uuid4()
    monkeypatch.setattr(degrade, "_nacos_sources", lambda org_id: [])
    monkeypatch.setattr(
        degrade,
        "_redis_sources",
        lambda org_id: [degrade.LevelSource(2, "redis:org", "manual qcc_mcp off")],
    )
    monkeypatch.setattr(
        degrade,
        "_breaker_sources",
        lambda: [degrade.LevelSource(2, "breaker:qcc_mcp", "breaker qcc_mcp open")],
    )
    written: list[degrade.Note] = []
    degrade.set_event_writer(lambda note, org_id, project_id: written.append(note))

    assert degrade.current_level(org) == 2
    for source in degrade.level_sources(org):
        degrade.record_event(
            source.level,
            source.source,
            source.reason,
            trigger="manual" if source.source.startswith("redis") else "auto",
            org_id=org,
        )

    assert [note.reason for note in written] == ["manual qcc_mcp off", "breaker qcc_mcp open"]
    assert [note.trigger for note in written] == ["manual", "auto"]
    assert max(note.level for note in written) == 2


# --------------------------------------------------------------------------- L4 semantics


def test_l4_does_not_block_reads() -> None:
    """Edge case: L4 pauses generation only; existing results and rule verdicts stay readable."""
    assert degrade.reads_allowed(4) is True
    assert degrade.reads_allowed(0) is True
    assert degrade.generation_paused(4) is True
    assert degrade.generation_paused(3) is False


def test_level_semantics_match_spec_17_3() -> None:
    assert degrade.reranker_enabled(0) is True
    assert degrade.reranker_enabled(1) is False
    assert degrade.qcc_enabled(1) is True
    assert degrade.qcc_enabled(2) is False
    assert degrade.use_local_llm(2) is False
    assert degrade.use_local_llm(3) is True
    assert degrade.use_pg_graph(2) is False
    assert degrade.use_pg_graph(3) is True
    assert degrade.describe_level(3) == "local llm for extraction / pg graph snapshot"
    assert degrade.clamp_level(9) == 4
    assert degrade.clamp_level("nonsense") == 0


# --------------------------------------------------------------------------- notes / events


def test_notes_accumulate_and_flush_writes_each_row() -> None:
    written: list[tuple[degrade.Note, uuid.UUID | None, uuid.UUID | None]] = []
    degrade.set_event_writer(lambda note, org_id, project_id: written.append((note, org_id, project_id)))

    degrade.note(2, "qcc quota exhausted")
    degrade.note(3, "deepseek circuit open")
    assert degrade.noted_level() == 3

    assert degrade.flush() == 2
    assert [note.level for note, _, _ in written] == [2, 3]
    assert [note.trigger for note, _, _ in written] == ["auto", "auto"]
    assert degrade.notes() == ()
    assert degrade.flush() == 0


def test_flush_keeps_notes_when_persistence_fails() -> None:
    def broken(note: degrade.Note, org_id: uuid.UUID | None, project_id: uuid.UUID | None) -> None:
        raise RuntimeError("db down")

    degrade.note(3, "neo4j down")
    assert degrade.flush(writer=broken) == 0
    assert degrade.noted_level() == 3, "a failed flush must not lose the degradation"

    degrade.set_event_writer(lambda note, org_id, project_id: None)
    assert degrade.flush() == 1
    assert degrade.notes() == ()


def test_level_zero_note_is_metric_only() -> None:
    written: list[degrade.Note] = []
    degrade.set_event_writer(lambda note, org_id, project_id: written.append(note))
    degrade.note(0, "nacos unavailable")
    assert degrade.noted_level() == 0
    assert degrade.flush() == 0
    assert written == []


def test_record_event_marks_manual_trigger() -> None:
    written: list[degrade.Note] = []
    degrade.set_event_writer(lambda note, org_id, project_id: written.append(note))
    org = uuid.uuid4()

    degrade.record_event(3, "nacos", "nacos degrade.level changed to 3", trigger="manual", org_id=org)
    (entry,) = written
    assert entry.level == 3
    assert entry.component == "nacos"
    assert entry.trigger == "manual"


def test_invalid_trigger_is_rejected() -> None:
    with pytest.raises(ValueError, match="unknown degrade trigger"):
        degrade.Note(3, "deepseek", "boom", trigger="operator")


def test_ac1_nacos_level_three_is_visible_and_written_as_manual(monkeypatch: pytest.MonkeyPatch) -> None:
    """AC1: change degrade.level to 3 in Nacos -> current_level returns 3 + one trigger=manual event."""
    org = uuid.uuid4()
    clock = Clock()
    http = FakeHttp()
    http.values[nacos.GLOBAL_DEGRADE_KEY] = "0"
    client = nacos.NacosClient(
        http=http,
        clock=clock,
        poll_interval_s=30,
        recorder=lambda change: None,
    )
    monkeypatch.setattr(nacos, "client", lambda: client)
    monkeypatch.setattr(degrade, "_redis_sources", lambda org_id: [])
    monkeypatch.setattr(degrade, "_breaker_sources", lambda: [])

    written: list[tuple[degrade.Note, uuid.UUID | None]] = []
    degrade.set_event_writer(lambda note, org_id, project_id: written.append((note, org_id)))

    assert degrade.current_level(org) == 0
    assert written == []

    http.values[nacos.GLOBAL_DEGRADE_KEY] = "3"
    clock.advance(30)
    assert degrade.current_level(org) == 3
    assert [(note.level, note.trigger) for note, _ in written] == [(3, "manual")]


# --------------------------------------------------------------------------- breaker config / metrics


def test_breaker_thresholds_from_config(monkeypatch: pytest.MonkeyPatch) -> None:
    """The breaker thresholds come from Nacos (cached) with settings as the fallback."""
    clock = Clock()
    http = FakeHttp()
    http.values["breaker.neo4j"] = '{"fail_max": 9, "reset_timeout_s": 45}'
    client = nacos.NacosClient(http=http, clock=clock, poll_interval_s=30, recorder=lambda change: None)

    assert client.breaker_config("neo4j") == nacos.BreakerConfig(9, 45)
    calls = http.calls
    assert client.breaker_config("neo4j").fail_max == 9
    assert http.calls == calls, "second read is served from the cache"
    # Missing key -> settings defaults (test env: 5 / 30).
    fallback = client.breaker_config("unknown-breaker")
    assert fallback.fail_max >= 1
    assert fallback.reset_timeout_s >= 1


def test_metrics_are_not_duplicated_and_new_gauges_work() -> None:
    """AC5: the Prometheus exposition has every required metric exactly once."""
    from prometheus_client import generate_latest

    exposition = generate_latest().decode()
    for name in (
        "nexus_degrade_events_total",
        "nexus_breaker_state",
        "nexus_provider_quota_remaining",
        "nexus_celery_queue_depth",
        "nexus_celery_task_seconds",
        "nexus_http_requests_total",
        "nexus_http_request_seconds",
    ):
        assert exposition.count(f"# TYPE {name} ") == 1, f"{name} is missing or registered twice"

    metrics.set_provider_quota("qcc_mcp", 12)
    metrics.set_queue_depth("parse", 7)
    assert REGISTRY.get_sample_value("nexus_provider_quota_remaining", {"provider": "qcc_mcp"}) == 12
    assert REGISTRY.get_sample_value("nexus_celery_queue_depth", {"queue": "parse"}) == 7
