"""Keep saved KYB results from an earlier project run out of current views and exports."""

from __future__ import annotations

import uuid
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from nexus_common.models import ProjectRun


def latest_project_run(session: Session, project_id: uuid.UUID) -> ProjectRun | None:
    return session.execute(
        select(ProjectRun)
        .where(ProjectRun.project_id == project_id, ProjectRun.is_deleted == 0)
        .order_by(ProjectRun.run_no.desc())
        .limit(1)
    ).scalar_one_or_none()


def ubo_result_is_current(project_run: Any, ubo_run: Any) -> bool:
    """A new, failed or unfinished pipeline cannot make an old result current."""
    if ubo_run is None or ubo_run.status != "succeeded" or ubo_run.ubo_incomplete is None:
        return False
    if project_run is None:
        return True  # a standalone historical/manual UBO calculation
    if project_run.status == "running":
        return False
    started = project_run.started_at
    if ubo_run.created_at is None or started is None or ubo_run.created_at < started:
        return False
    if project_run.status in {"failed", "cancelled"}:
        # An independently re-run calculation after the pipeline stopped is acceptable.
        return project_run.finished_at is not None and ubo_run.created_at > project_run.finished_at
    return project_run.status in {"interrupted", "succeeded"}
