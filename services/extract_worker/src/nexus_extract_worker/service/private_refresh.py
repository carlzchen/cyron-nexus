"""Request rule re-evaluation after private extraction has committed its facts."""

from __future__ import annotations

import uuid

from loguru import logger
from sqlalchemy import select

from nexus_common.auth import Principal, encode_principal_header
from nexus_common.db import session_scope
from nexus_common.http import client, outbound_principal
from nexus_common.models import Project
from nexus_common.ubo_status import PENDING_PRIVATE_REVIEW

PENDING_NOTE = PENDING_PRIVATE_REVIEW


def request_after_extraction(org_id: uuid.UUID, project_id: uuid.UUID, actor: str) -> bool:
    """Flag the project conservatively and request a best-effort rule rerun.

    A successful HTTP response does not prove that entity resolution, graph rebuilding,
    supplemental rules, or human review have completed; the pending note remains.
    """
    with session_scope(org_id) as session:
        project = session.execute(
            select(Project).where(Project.id == project_id, Project.is_deleted == 0).with_for_update()
        ).scalar_one_or_none()
        if project is None:
            return False
        project.completeness = "incomplete"
        reason = project.status_reason or ""
        if PENDING_NOTE not in reason:
            project.status_reason = f"{reason}\n{PENDING_NOTE}".strip()[-2000:]
        project.updated_by = actor

    principal = Principal(user_id=None, org_id=org_id, org_code="", actor=actor)
    try:
        with client("agent") as http, outbound_principal(encode_principal_header(principal)):
            response = http.post(f"/internal/agent/projects/{project_id}/rerun-rules")
        if response.status_code >= 400:
            logger.warning(
                "private rules refresh not accepted for project {}: HTTP {}", project_id, response.status_code
            )
            return False
        return True
    except Exception as exc:
        logger.warning("private rules refresh unavailable for project {}: {}", project_id, type(exc).__name__)
        return False
