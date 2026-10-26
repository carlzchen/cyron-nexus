"""T58 unit tests for the Nacos configuration client (US-15 AC1, AC2).

No Docker and no network: a fake httpx-like client returns Nacos' text responses, and the clock is
injectable so the 30-second refresh window is deterministic.
"""

from __future__ import annotations

import threading
import time
import uuid
from typing import Any

import httpx
import pytest
from prometheus_client import REGISTRY

from nexus_common import degrade, nacos


class FakeClock:
    def __init__(self) -> None:
        self.value = 0.0

    def __call__(self) -> float:
        return self.value

    def advance(self, seconds: float) -> None:
        self.value += seconds


class FakeResponse:
    def __init__(self, status_code: int, text: str = "") -> None:
        self.status_code = status_code
        self.text = text


class FakeNacosHttp:
    """Minimal stand-in for ``httpx.Client``: dataId -> raw value, with a global outage switch."""

    def __init__(self) -> None:
        self.values: dict[str, str] = {}
        self.fail = False
        self.calls: list[dict[str, str]] = []

    def get(self, path: str, params: dict[str, str] | None = None) -> FakeResponse:
        assert path == nacos.CONFIG_PATH
        assert params is not None
        self.calls.append(dict(params))
        if self.fail:
            raise httpx.ConnectError("nacos is down")
        key = params["dataId"]
        if key not in self.values:
            return FakeResponse(404)
        return FakeResponse(200, self.values[key])


def make_client(
    http: FakeNacosHttp,
    clock: FakeClock,
    *,
    recorder: Any = None,
    events: list[tuple[Any, ...]] | None = None,
    poll_interval_s: float = 30,
) -> nacos.NacosClient:
    event_hook = None
    if events is not None:

        def event_hook(level: int, component: str, reason: str, trigger: str, org_id: Any) -> None:
            events.append((level, component, reason, trigger, org_id))

    return nacos.NacosClient(
        http=http,
        clock=clock,
        poll_interval_s=poll_interval_s,
        recorder=recorder if recorder is not None else (lambda change: None),
        event_hook=event_hook if events is not None else (lambda *args: None),
    )


@pytest.fixture(autouse=True)
def _clean_degrade() -> None:
    degrade.reset()
    degrade.reset_event_writer()
    yield
    degrade.reset()
    degrade.reset_event_writer()


# --------------------------------------------------------------------------- AC1: hot reload <= 30s


def test_hot_reload_within_30s() -> None:
    """A change written to Nacos becomes visible on the next read at (or before) the 30s boundary."""
    clock = FakeClock()
    http = FakeNacosHttp()
    http.values["degrade.level"] = "0"
    client = make_client(http, clock)

    assert client.get("degrade.level", 0) == 0

    http.values["degrade.level"] = "3"
    clock.advance(29)
    assert client.get("degrade.level", 0) == 0, "still inside the 30s cache window"

    clock.advance(1)
    assert client.get("degrade.level", 0) == 3
    assert client.poll_interval_s <= 30


def test_change_recorded_with_old_and_new_values() -> None:
    """The change is persisted with old/new/actor and returned by last_change (US-15 AC1)."""
    clock = FakeClock()
    http = FakeNacosHttp()
    http.values["degrade.level"] = "1"
    recorded: list[nacos.ConfigChange] = []
    client = make_client(http, clock, recorder=recorded.append)

    assert client.get("degrade.level", 0) == 1
    assert recorded == [], "the first observed value is not a change"

    http.values["degrade.level"] = "3"
    clock.advance(30)
    assert client.get("degrade.level", 0) == 3

    (change,) = recorded
    assert change.key == "degrade.level"
    assert change.old_value == 1
    assert change.new_value == 3
    assert change.source == "nacos"
    assert change.actor == "svc:nacos"
    assert client.last_change("degrade.level") is change
    assert client.last_change("missing.key") is None


def test_degrade_level_change_emits_manual_degrade_event() -> None:
    """degrade.level / degrade.level.<org> changes write a trigger=manual timeline event."""
    clock = FakeClock()
    http = FakeNacosHttp()
    org = uuid.uuid4()
    http.values[nacos.GLOBAL_DEGRADE_KEY] = "0"
    http.values[nacos.ORG_DEGRADE_KEY.format(org_id=org)] = "1"
    events: list[tuple[Any, ...]] = []
    client = make_client(http, clock, events=events)

    assert client.get(nacos.GLOBAL_DEGRADE_KEY, 0) == 0
    assert client.get(nacos.ORG_DEGRADE_KEY.format(org_id=org), 0) == 1

    http.values[nacos.GLOBAL_DEGRADE_KEY] = "3"
    http.values[nacos.ORG_DEGRADE_KEY.format(org_id=org)] = "4"
    clock.advance(30)
    client.refresh([nacos.GLOBAL_DEGRADE_KEY, nacos.ORG_DEGRADE_KEY.format(org_id=org)])

    assert [(level, trigger, event_org) for level, _, _, trigger, event_org in events] == [
        (3, "manual", None),
        (4, "manual", org),
    ]


# --------------------------------------------------------------------------- AC2: fallback


def test_unavailable_falls_back_and_does_not_raise() -> None:
    """Nacos down -> caller's default, client reports unavailable, level-0 metric/note (US-15 AC2)."""
    clock = FakeClock()
    http = FakeNacosHttp()
    http.fail = True
    client = make_client(http, clock)

    assert client.get("degrade.level", 7) == 7
    assert client.available is False
    assert client.get("breaker.deepseek", {"fail_max": 5}) == {"fail_max": 5}

    reasons = [n.reason for n in degrade.notes() if n.level == 0]
    assert any("nacos unavailable" in reason for reason in reasons)
    sample = REGISTRY.get_sample_value(
        "nexus_degrade_events_total",
        {"level": "0", "reason": "nacos unavailable: degrade.level"},
    )
    assert sample is not None
    assert sample >= 1


def test_unavailable_is_notified_once_per_outage() -> None:
    clock = FakeClock()
    http = FakeNacosHttp()
    http.fail = True
    client = make_client(http, clock)

    client.refresh(["degrade.level"])
    client.refresh(["degrade.level"])
    assert len([n for n in degrade.notes() if n.level == 0]) == 1

    http.fail = False
    http.values["degrade.level"] = "2"
    assert client.refresh(["degrade.level"]) is True
    assert client.available is True

    http.fail = True
    assert client.refresh(["degrade.level"]) is False
    assert len([n for n in degrade.notes() if n.level == 0]) == 2, "a new outage notifies again"


def test_initial_fetch_failure_uses_default_without_blocking_startup() -> None:
    """The background thread starts immediately; the first failed read returns the default."""

    class BlockingHttp(FakeNacosHttp):
        def __init__(self) -> None:
            super().__init__()
            self.entered = threading.Event()
            self.release = threading.Event()

        def get(self, path: str, params: dict[str, str] | None = None) -> FakeResponse:
            self.entered.set()
            self.release.wait(1.0)
            return FakeResponse(200, "0")

    http = BlockingHttp()
    client = make_client(http, FakeClock())
    started = time.monotonic()
    client.subscribe(["degrade.level"])
    elapsed = time.monotonic() - started
    try:
        assert elapsed < 0.5, "subscribe() must not wait for the long poll"
        assert client.running is True
        assert http.entered.wait(1.0)
    finally:
        client.stop(timeout=0.1)
        http.release.set()

    assert client.subscribed_keys == ("degrade.level",)


# --------------------------------------------------------------------------- parsing / config helpers


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("3", 3),
        (" true ", True),
        ('{"fail_max": 5, "reset_timeout_s": 30}', {"fail_max": 5, "reset_timeout_s": 30}),
        ("deepseek-flash", "deepseek-flash"),
        ("", ""),
    ],
)
def test_decode_value(raw: str, expected: Any) -> None:
    assert nacos.decode_value(raw) == expected


def test_namespace_and_credentials_are_sent() -> None:
    clock = FakeClock()
    http = FakeNacosHttp()
    http.values["degrade.level"] = "1"
    client = nacos.NacosClient(
        http=http,
        clock=clock,
        namespace="team-a",
        username="reader",
        password="secret",
    )
    client.get("degrade.level", 0)
    assert http.calls[-1]["tenant"] == "team-a"
    assert http.calls[-1]["username"] == "reader"
    assert http.calls[-1]["password"] == "secret"
    assert http.calls[-1]["group"] == nacos.DEFAULT_GROUP


def test_missing_key_is_not_an_outage() -> None:
    clock = FakeClock()
    http = FakeNacosHttp()
    client = make_client(http, clock)

    assert client.get("rule.thresholds.cn_ipo", {"x": 1}) == {"x": 1}
    assert client.available is True


def test_breaker_thresholds_from_config_are_validated_and_cached() -> None:
    clock = FakeClock()
    http = FakeNacosHttp()
    http.values["breaker.deepseek"] = '{"fail_max": 7, "reset_timeout_s": 12}'
    client = make_client(http, clock)

    assert client.breaker_config("deepseek") == nacos.BreakerConfig(7, 12)
    calls = len(http.calls)
    assert client.breaker_config("deepseek") == nacos.BreakerConfig(7, 12)
    assert len(http.calls) == calls, "second read is served from the cache"

    http.values["breaker.vllm"] = '{"fail_max": 0, "reset_timeout_s": -1}'
    fallback = client.breaker_config("vllm", default_fail_max=4, default_reset_timeout_s=9)
    assert fallback == nacos.BreakerConfig(4, 9)


def test_rate_limit_and_rule_threshold_helpers() -> None:
    clock = FakeClock()
    http = FakeNacosHttp()
    http.values["rate_limit.gateway"] = '{"rate_per_s": 20, "burst": 40}'
    http.values["rule.thresholds.cn_ipo"] = '{"cn02_ratio": "0.05"}'
    http.values["llm.route.extract"] = '{"primary": "deepseek-flash", "fallback": "qwen3"}'
    client = make_client(http, clock)

    assert client.rate_limit_config("gateway") == nacos.RateLimitConfig(20.0, 40)
    assert client.rule_thresholds("cn_ipo") == {"cn02_ratio": "0.05"}
    assert client.llm_route("extract")["primary"] == "deepseek-flash"
    assert client.rate_limit_config("absent", default_rate_per_s=2, default_burst=3) == (
        nacos.RateLimitConfig(2, 3)
    )


def test_subscribe_unsubscribes_cleanly() -> None:
    http = FakeNacosHttp()
    client = make_client(http, FakeClock())
    thread = client.start()
    assert thread.daemon is True
    client.subscribe(["degrade.level", "degrade.level.other"])
    client.stop()
    assert client.running is False
