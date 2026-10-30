"""Watchdog for exports stuck in ``building`` after a build task dies (final-review-m2m4 M1)."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

from nexus_gateway.routers import exports as export_router


class _FakeScalars:
    def __init__(self, rows: list[SimpleNamespace]) -> None:
        self._rows = rows

    def all(self) -> list[SimpleNamespace]:
        return self._rows


class _FakeResult:
    def __init__(self, rows: list[SimpleNamespace]) -> None:
        self._rows = rows

    def scalars(self) -> _FakeScalars:
        return _FakeScalars(self._rows)


class _FakeSession:
    def __init__(self, rows: list[SimpleNamespace]) -> None:
        self._rows = rows
        self.flushed = False

    def execute(self, *_args: object, **_kwargs: object) -> _FakeResult:
        return _FakeResult(self._rows)

    def flush(self) -> None:
        self.flushed = True


def test_is_stale_build_only_matches_old_building_rows() -> None:
    now = datetime(2026, 10, 30, 12, 0, tzinfo=UTC)

    assert export_router._is_stale_build("building", now - timedelta(minutes=70), now=now)
    assert not export_router._is_stale_build("building", now - timedelta(minutes=5), now=now)
    assert not export_router._is_stale_build("awaiting_approval", now - timedelta(hours=5), now=now)


def test_expire_stale_builds_fails_the_row_so_the_ui_stops_polling() -> None:
    row = SimpleNamespace(status="building", error=None, updated_by="user:analyst")
    session = _FakeSession([row])

    expired = export_router._expire_stale_builds(session, uuid.uuid4())

    assert expired == 1
    assert row.status == "failed"
    assert row.error == "BUILD_TIMEOUT"
    assert row.updated_by == "svc:watchdog"
    assert session.flushed


def test_expire_stale_builds_is_a_noop_when_nothing_is_stale() -> None:
    session = _FakeSession([])

    assert export_router._expire_stale_builds(session, uuid.uuid4()) == 0
    assert not session.flushed
