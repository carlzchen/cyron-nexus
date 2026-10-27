"""A newer project run invalidates earlier UBO projections."""

from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest

from nexus_common.ubo_status import ubo_result_is_current

NOW = datetime.now(UTC)


def ubo(at: datetime = NOW) -> SimpleNamespace:
    return SimpleNamespace(status="succeeded", ubo_incomplete=False, created_at=at)


def pipeline(status: str, started: datetime = NOW, finished: datetime | None = None) -> SimpleNamespace:
    return SimpleNamespace(status=status, started_at=started, finished_at=finished)


@pytest.mark.parametrize("status", ["running", "failed", "cancelled", "interrupted", "succeeded"])
def test_old_ubo_never_survives_a_newer_pipeline(status: str) -> None:
    assert not ubo_result_is_current(pipeline(status), ubo(NOW - timedelta(seconds=1)))


def test_running_pipeline_hides_even_a_new_computation() -> None:
    assert not ubo_result_is_current(pipeline("running"), ubo(NOW + timedelta(seconds=1)))


def test_completed_pipeline_allows_only_its_new_computation() -> None:
    assert ubo_result_is_current(pipeline("interrupted"), ubo(NOW + timedelta(seconds=1)))
    assert ubo_result_is_current(pipeline("succeeded"), ubo(NOW + timedelta(seconds=1)))


def test_failed_pipeline_requires_later_manual_recomputation() -> None:
    stopped = NOW + timedelta(seconds=2)
    run = pipeline("failed", finished=stopped)
    assert not ubo_result_is_current(run, ubo(NOW + timedelta(seconds=1)))
    assert ubo_result_is_current(run, ubo(stopped + timedelta(seconds=1)))


def test_old_standalone_calculations_can_be_read_without_a_pipeline() -> None:
    assert ubo_result_is_current(None, ubo())
