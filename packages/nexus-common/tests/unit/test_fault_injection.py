"""T58 unit tests for application-level fault injection (AC3, AC4, edge cases).

No Docker: ``MemoryInjectionStore`` behaves exactly like the Postgres store for the expiry/scope rules.
"""

from __future__ import annotations

import sys
import uuid
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

ROOT = Path(__file__).resolve().parents[4]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from nexus_common import degrade  # noqa: E402
from nexus_common.errors import NexusError, TransientError  # noqa: E402
from scripts import fault_injection as fi  # noqa: E402

NOW = datetime(2026, 10, 27, 12, 0, tzinfo=UTC)
ORG = uuid.UUID("11111111-1111-4111-8111-111111111111")
OTHER_ORG = uuid.UUID("22222222-2222-4222-8222-222222222222")


@pytest.fixture(autouse=True)
def _clean() -> None:
    fi.reset_cache()
    degrade.reset()
    degrade.reset_event_writer()
    yield
    fi.reset_cache()
    degrade.reset()
    degrade.reset_event_writer()


def _store() -> fi.MemoryInjectionStore:
    return fi.MemoryInjectionStore()


# --------------------------------------------------------------------------- modes


def test_off_component_transient() -> None:
    """AC3: an injected deepseek=off must raise TransientError before any request is made."""
    store = _store()
    fi.create_injection("deepseek", "off", 60, store=store, now=NOW)

    with pytest.raises(TransientError, match="deepseek is off"):
        fi.assert_component("deepseek", store=store, now=NOW)


def test_timeout_mode_raises_injected_timeout() -> None:
    store = _store()
    fi.create_injection("vllm", "timeout", 60, store=store, now=NOW)
    with pytest.raises(fi.InjectedTimeout):
        fi.assert_component("vllm", store=store, now=NOW)
    assert issubclass(fi.InjectedTimeout, TransientError)


def test_error_mode_returns_500() -> None:
    store = _store()
    fi.create_injection("model_server", "error", 60, params={"status_code": 503}, store=store, now=NOW)
    with pytest.raises(NexusError) as excinfo:
        fi.assert_component("model_server", store=store, now=NOW)
    assert excinfo.value.code == "INTERNAL_ERROR"
    assert excinfo.value.status == 503


def test_circuit_open_mode_returns_upstream_unavailable() -> None:
    store = _store()
    fi.create_injection("neo4j", "circuit_open", 60, store=store, now=NOW)
    with pytest.raises(NexusError) as excinfo:
        fi.assert_component("neo4j", store=store, now=NOW)
    assert excinfo.value.code == "UPSTREAM_UNAVAILABLE"
    assert excinfo.value.status == 502


def test_slow_mode_delays() -> None:
    """Edge case: slow mode sleeps params.slow_ms and then lets the call proceed."""
    store = _store()
    fi.create_injection("mineru", "slow", 60, params={"slow_ms": 250}, store=store, now=NOW)
    slept: list[float] = []

    fi.assert_component("mineru", store=store, now=NOW, sleeper=slept.append)

    assert slept == [0.25]


def test_no_injection_is_a_no_op() -> None:
    store = _store()
    fi.assert_component("deepseek", store=store, now=NOW, sleeper=lambda _: pytest.fail("no sleep"))
    assert fi.injection_mode("deepseek", store=store, now=NOW) is None


# --------------------------------------------------------------------------- expiry / scope


def test_expired_injection_ignored() -> None:
    """Edge case: active_until < now is ignored immediately, no cleanup task required."""
    store = _store()
    fi.create_injection("deepseek", "off", 60, store=store, now=NOW)

    later = NOW + timedelta(seconds=61)
    assert fi.injection_mode("deepseek", store=store, now=later) is None
    fi.assert_component("deepseek", store=store, now=later)
    assert fi.degradation_level("deepseek", store=store, now=later) == 0


def test_org_scoped_injection_does_not_leak_to_other_orgs() -> None:
    store = _store()
    fi.create_injection("qcc_mcp", "off", 60, org_id=ORG, store=store, now=NOW)
    fi.create_injection("deepseek", "off", 60, org_id=None, store=store, now=NOW)

    assert fi.injection_mode("qcc_mcp", org_id=ORG, store=store, now=NOW) == "off"
    assert fi.injection_mode("qcc_mcp", org_id=OTHER_ORG, store=store, now=NOW) is None
    assert fi.injection_mode("deepseek", org_id=OTHER_ORG, store=store, now=NOW) == "off"


def test_broken_store_does_not_break_requests() -> None:
    class BrokenStore:
        def active(self, component: str, org_id: uuid.UUID | None, now: datetime) -> None:
            raise RuntimeError("db down")

        def create(self, *args: Any, **kwargs: Any) -> None:  # pragma: no cover - protocol shape
            raise NotImplementedError

    assert fi.injection_mode("deepseek", store=BrokenStore(), now=NOW) is None


# --------------------------------------------------------------------------- AC3 / AC4


def test_ac3_deepseek_off_switches_to_local_level_three_and_recovers() -> None:
    """AC3: deepseek off -> TransientError/failover, L3 (local vLLM), event, auto-recovery."""
    store = _store()
    fi.create_injection("deepseek", "off", 60, store=store, now=NOW)
    written: list[degrade.Note] = []
    degrade.set_event_writer(lambda note, org_id, project_id: written.append(note))

    with pytest.raises(TransientError):
        fi.assert_component("deepseek", store=store, now=NOW)

    assert fi.degradation_level("deepseek", store=store, now=NOW) == 3
    assert degrade.use_local_llm(3) is True

    degrade.record_event(
        3,
        "deepseek",
        "fault injection: deepseek is off -> local vLLM",
        trigger="fault_injection",
        org_id=ORG,
    )
    (event,) = written
    assert event.level == 3
    assert event.trigger == "fault_injection"

    recovered = NOW + timedelta(seconds=61)
    assert fi.injection_mode("deepseek", store=store, now=recovered) is None
    fi.assert_component("deepseek", store=store, now=recovered)
    assert fi.degradation_level("deepseek", store=store, now=recovered) == 0


def test_ac4_neo4j_circuit_open_uses_pg_snapshot_at_level_three() -> None:
    """AC4: neo4j circuit_open -> graph backend pg_snapshot, degraded_level=3."""
    store = _store()
    fi.create_injection("neo4j", "circuit_open", 60, store=store, now=NOW)

    assert fi.graph_backend(store=store, now=NOW) == "pg_snapshot"
    assert fi.degradation_level(store=store, now=NOW) == 3
    with pytest.raises(NexusError):
        fi.assert_component("neo4j", store=store, now=NOW)

    written: list[degrade.Note] = []
    degrade.set_event_writer(lambda note, org_id, project_id: written.append(note))
    degrade.record_event(3, "graph", "neo4j circuit open -> pg_snapshot", trigger="fault_injection")
    assert written[0].level == 3


def test_graph_backend_stays_neo4j_without_injection() -> None:
    store = _store()
    assert fi.graph_backend(store=store, now=NOW) == "neo4j"


# --------------------------------------------------------------------------- CLI / validation


def test_cli_creates_an_injection() -> None:
    store = _store()
    before = datetime.now(UTC)
    assert fi.main(["--component", "qcc_mcp", "--mode", "off", "--duration", "60"], store=store) == 0
    (row,) = store.rows
    assert row.component == "qcc_mcp"
    assert row.mode == "off"
    assert row.org_id is None
    assert row.active_until >= before + timedelta(seconds=59)


def test_cli_list_does_not_write() -> None:
    store = _store()
    assert fi.main(["--list"], store=store) == 0
    assert store.rows == []


def test_cli_rejects_zero_duration() -> None:
    with pytest.raises(SystemExit):
        fi.main(["--component", "deepseek", "--mode", "off", "--duration", "0"], store=_store())


def test_cli_params_for_slow_and_error() -> None:
    slow_store = _store()
    fi.main(
        ["--component", "mineru", "--mode", "slow", "--duration", "30", "--slow-ms", "75"],
        store=slow_store,
    )
    assert slow_store.rows[0].params == {"slow_ms": 75}

    error_store = _store()
    fi.main(
        ["--component", "deepseek", "--mode", "error", "--duration", "30", "--status-code", "503"],
        store=error_store,
    )
    assert error_store.rows[0].params == {"status_code": 503}


def test_unknown_component_and_mode_are_rejected() -> None:
    with pytest.raises(ValueError, match="unknown component"):
        fi.create_injection("not-a-component", "off", 60, store=_store(), now=NOW)
    with pytest.raises(ValueError, match="unknown mode"):
        fi.create_injection("deepseek", "explode", 60, store=_store(), now=NOW)
    with pytest.raises(ValueError, match="duration"):
        fi.create_injection("deepseek", "off", 0, store=_store(), now=NOW)
