"""Persistent, fail-closed per-run budget for KYB paid registry tool calls."""

from __future__ import annotations

import uuid
from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass

from sqlalchemy import text

from nexus_common.db import session_scope
from nexus_common.errors import TransientError

# A ceiling on business tool requests, not a currency estimate or MCP handshake limit.
MAX_KYB_PROVIDER_CALLS = 30


@dataclass
class Budget:
    org_id: uuid.UUID
    project_id: uuid.UUID
    run_no: int
    exhausted: bool = False


_current: ContextVar[Budget | None] = ContextVar("kyb_provider_budget", default=None)


@contextmanager
def kyb_budget(org_id: uuid.UUID, project_id: uuid.UUID, run_no: int) -> Iterator[Budget]:
    budget = Budget(org_id, project_id, run_no)
    token = _current.set(budget)
    try:
        yield budget
    finally:
        _current.reset(token)


def reserve_kyb_tool_call() -> None:
    """Reserve before sending a provider tool request; a missing/unavailable ledger fails closed."""
    budget = _current.get()
    if budget is None:
        return
    try:
        with session_scope(budget.org_id) as session:
            count = session.execute(
                text("""
                    UPDATE project_runs
                    SET kyb_provider_calls = kyb_provider_calls + 1
                    WHERE org_id = :org_id AND project_id = :project_id AND run_no = :run_no
                      AND is_deleted = 0 AND status = 'running' AND kyb_provider_calls < :limit
                    RETURNING kyb_provider_calls
                """),
                {
                    "org_id": budget.org_id,
                    "project_id": budget.project_id,
                    "run_no": budget.run_no,
                    "limit": MAX_KYB_PROVIDER_CALLS,
                },
            ).scalar_one_or_none()
    except Exception as exc:
        budget.exhausted = True
        raise TransientError("KYB provider budget unavailable") from exc
    if count is None:
        budget.exhausted = True
        raise TransientError("KYB provider budget exhausted or run no longer active")
