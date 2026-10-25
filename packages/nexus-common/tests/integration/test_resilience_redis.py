"""Integration tests for the Redis-backed resilience primitives (task common-resilience).

Covers breaker state sharing across processes (AC1), the token bucket (AC2), distributed locks (AC3),
`degrade.current_level`, and the lock edge cases that need real TTL semantics.
"""

from __future__ import annotations

import os
import subprocess
import sys
import time
import uuid
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta

import pybreaker
import pytest
import time_machine

from nexus_common import degrade
from nexus_common.config import get_settings
from nexus_common.errors import NexusError, TransientError
from nexus_common.locks import redis_lock
from nexus_common.observability.metrics import BREAKER_STATE
from nexus_common.resilience import (
    breaker,
    call_with_breaker,
    rate_limit,
    reset_breakers,
    retry_after_s,
)
from nexus_common.resilience._redis import redis_client, reset_clients

pytestmark = pytest.mark.integration


@pytest.fixture(autouse=True)
def _fresh_redis_clients(redis_url: str) -> Iterator[None]:
    """Pick up the random-port container URL and drop per-test in-process caches."""
    reset_clients()
    reset_breakers()
    yield
    reset_clients()
    reset_breakers()


def _clear_breaker_state(name: str) -> None:
    client = redis_client()
    keys = list(client.scan_iter(match=f"pybreaker:breaker:{name}:*"))
    if keys:
        client.delete(*keys)


# --------------------------------------------------------------------------- AC1: breakers


def test_breaker_opens_after_fail_max_and_other_process_sees_it(redis_url: str) -> None:
    name = "deepseek"
    _clear_breaker_state(name)

    cb = breaker(name)
    fail_max = get_settings().breaker_fail_max

    def boom() -> None:
        raise TransientError("deepseek 503")

    # Every failure below the threshold propagates; the trip itself surfaces as UPSTREAM_UNAVAILABLE.
    for _ in range(fail_max - 1):
        with pytest.raises(TransientError):
            call_with_breaker(name, boom)
    with pytest.raises(NexusError) as tripped:
        call_with_breaker(name, boom)
    assert tripped.value.code == "UPSTREAM_UNAVAILABLE"
    assert cb.current_state == pybreaker.STATE_OPEN
    assert BREAKER_STATE.labels(name=name)._value.get() == 2

    # Any further call is rejected without invoking the function.
    called: list[int] = []

    def should_not_run() -> None:
        called.append(1)

    with pytest.raises(NexusError) as open_error:
        call_with_breaker(name, should_not_run)
    assert open_error.value.code == "UPSTREAM_UNAVAILABLE"
    assert open_error.value.status == 502
    assert called == []

    # A fresh breaker object in this process reads the shared Redis state.
    reset_breakers()
    assert breaker(name).current_state == pybreaker.STATE_OPEN

    # ... and so does a brand new process.
    script = f"from nexus_common.resilience import breaker\nprint(breaker({name!r}).current_state)\n"
    proc = subprocess.run(
        [sys.executable, "-c", script],
        capture_output=True,
        text=True,
        env=dict(os.environ),
        timeout=120,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr
    assert proc.stdout.strip() == pybreaker.STATE_OPEN


def test_breaker_ignores_business_errors(redis_url: str) -> None:
    name = "model_server"
    _clear_breaker_state(name)
    cb = breaker(name)

    def bad_input() -> None:
        raise NexusError("VALIDATION_ERROR", "bad payload")

    for _ in range(get_settings().breaker_fail_max + 1):
        with pytest.raises(NexusError):
            call_with_breaker(name, bad_input)
    assert cb.current_state == pybreaker.STATE_CLOSED


# --------------------------------------------------------------------------- AC2: rate limit


def test_rate_limit_allows_burst_then_rejects_with_retry_after(redis_url: str) -> None:
    key = f"ac2-{uuid.uuid4()}"
    with time_machine.travel(datetime(2026, 1, 1, tzinfo=UTC)) as traveller:
        assert rate_limit(key, 1.0, 2) is True
        assert rate_limit(key, 1.0, 2) is True
        assert rate_limit(key, 1.0, 2) is False
        assert retry_after_s(key, 1.0, 2) >= 1

        traveller.shift(timedelta(seconds=1.1))
        assert rate_limit(key, 1.0, 2) is True


def test_rate_limit_rejects_immediately_with_single_token_bucket(redis_url: str) -> None:
    key = f"ac2b-{uuid.uuid4()}"
    with time_machine.travel(datetime(2026, 1, 1, tzinfo=UTC)):
        assert rate_limit(key, 5.0, 1) is True
        assert rate_limit(key, 5.0, 1) is False
        assert retry_after_s(key, 5.0, 1) >= 1


def test_rate_limit_keys_are_independent(redis_url: str) -> None:
    first = f"ac2c-{uuid.uuid4()}"
    second = f"ac2d-{uuid.uuid4()}"
    with time_machine.travel(datetime(2026, 1, 1, tzinfo=UTC)):
        assert rate_limit(first, 1.0, 1) is True
        assert rate_limit(first, 1.0, 1) is False
        assert rate_limit(second, 1.0, 1) is True


# --------------------------------------------------------------------------- AC3: locks


def test_lock_is_not_acquired_when_already_held(redis_url: str) -> None:
    name = f"ac3-{uuid.uuid4()}"
    with redis_lock(name, ttl_s=30) as first:
        assert first is True
        with redis_lock(name, ttl_s=30) as second:
            assert second is False
        # The failed acquisition must not delete the holder's lock on exit.
        assert redis_client().get(f"lock:{name}") is not None


def test_lock_release_only_works_for_the_owner(redis_url: str) -> None:
    name = f"owner-{uuid.uuid4()}"
    client = redis_client()
    client.set(f"lock:{name}", "someone-else", nx=True, px=30_000)
    try:
        with redis_lock(name, ttl_s=30) as acquired:
            assert acquired is False
        assert client.get(f"lock:{name}") == b"someone-else"
    finally:
        client.delete(f"lock:{name}")


def test_lock_expires_after_holder_process_dies(redis_url: str) -> None:
    name = f"crash-{uuid.uuid4()}"
    script = (
        "import os\n"
        "from nexus_common.locks import redis_lock\n"
        f"with redis_lock({name!r}, ttl_s=2, extend=False) as ok:\n"
        "    assert ok\n"
        "    os._exit(1)\n"
    )
    proc = subprocess.run(
        [sys.executable, "-c", script],
        capture_output=True,
        text=True,
        env=dict(os.environ),
        timeout=120,
        check=False,
    )
    assert proc.returncode == 1, proc.stderr

    # The process died without releasing: the lock is still held until the TTL elapses.
    with redis_lock(name, ttl_s=30, extend=False) as busy:
        assert busy is False
    time.sleep(2.2)
    with redis_lock(name, ttl_s=30, extend=False) as acquired:
        assert acquired is True


def test_lock_ttl_is_extended_while_held(redis_url: str) -> None:
    name = f"extend-{uuid.uuid4()}"
    with redis_lock(name, ttl_s=1) as held:
        assert held is True
        time.sleep(1.3)
        ttl_ms = redis_client().pttl(f"lock:{name}")
        assert ttl_ms > 0
        with redis_lock(name, ttl_s=1, extend=False) as other:
            assert other is False


def test_blocking_lock_waits_for_the_holder(redis_url: str) -> None:
    import threading

    name = f"blocking-{uuid.uuid4()}"
    acquired: dict[str, object] = {}

    def waiter() -> None:
        with redis_lock(name, ttl_s=30, blocking=True, extend=False) as ok:
            acquired["ok"] = ok

    with redis_lock(name, ttl_s=30, extend=False) as holder:
        assert holder is True
        thread = threading.Thread(target=waiter, daemon=True)
        thread.start()
        time.sleep(0.2)
        assert acquired == {}  # still blocked behind the holder
    thread.join(timeout=10)
    assert acquired["ok"] is True


def test_lock_can_be_reacquired_after_release(redis_url: str) -> None:
    name = f"release-{uuid.uuid4()}"
    with redis_lock(name, ttl_s=30, extend=False) as holder:
        assert holder is True
    with redis_lock(name, ttl_s=30, extend=False) as acquired:
        assert acquired is True


# --------------------------------------------------------------------------- degrade.current_level


def test_current_level_takes_max_of_global_and_org_keys(redis_url: str) -> None:
    client = redis_client()
    org = uuid.uuid4()
    other_org = uuid.uuid4()
    try:
        client.set(degrade.GLOBAL_LEVEL_KEY, 1)
        client.set(degrade.ORG_LEVEL_KEY.format(org_id=org), 3)
        assert degrade.current_level(org) == 3
        assert degrade.current_level(None) == 1
        assert degrade.current_level(other_org) == 1
    finally:
        client.delete(
            degrade.GLOBAL_LEVEL_KEY,
            degrade.ORG_LEVEL_KEY.format(org_id=org),
        )


def test_current_level_defaults_to_zero(redis_url: str) -> None:
    client = redis_client()
    client.delete(degrade.GLOBAL_LEVEL_KEY)
    assert degrade.current_level(uuid.uuid4()) == 0
    assert degrade.current_level(None) == 0
