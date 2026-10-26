"""``FactsPort`` over Postgres (plan.md T19).

A project's facts are the verified facts extracted from the documents attached to that project.
The session runs with the principal's org (RLS): public documents' facts (``org_id IS NULL``) and
the org's private documents are both visible. Only ``verified`` / ``verified_fuzzy`` facts take
part in rules (planning/data-model.md#facts).
"""

from __future__ import annotations

from uuid import UUID

from sqlalchemy import select

from nexus_common.db import session_scope
from nexus_common.documents import superseded_in_project
from nexus_common.errors import NexusError
from nexus_common.models import Fact, Project, ProjectDocument
from nexus_rules.service.sets import VERIFIED_STATUSES, FactView


class PostgresFactsPort:
    """``FactsPort`` implementation reading ``facts`` through ``session_scope(org_id)``."""

    def __init__(self, org_id: UUID, project_id: UUID) -> None:
        self._org_id = org_id
        self._project_id = project_id

    def facts(self, kind: str) -> list[FactView]:
        with session_scope(self._org_id) as session:
            stmt = (
                select(Fact)
                .join(ProjectDocument, ProjectDocument.document_id == Fact.document_id)
                .where(
                    ProjectDocument.project_id == self._project_id,
                    ProjectDocument.is_deleted == 0,
                    Fact.is_deleted == 0,
                    Fact.kind == kind,
                    Fact.verify_status.in_(sorted(VERIFIED_STATUSES)),
                )
            )
            stale = superseded_in_project(session, self._project_id)  # X17: only the latest prospectus
            if stale:
                stmt = stmt.where(Fact.document_id.not_in(stale))
            rows = list(session.execute(stmt).scalars().all())
            return [
                FactView(
                    kind=row.kind,
                    payload=row.payload or {},
                    subject_id=row.subject_entity_id,
                    object_id=row.object_entity_id,
                    verify_status=row.verify_status,
                    id=row.id,
                )
                for row in rows
            ]

    def issuer_entity_id(self) -> UUID:
        with session_scope(self._org_id) as session:
            issuer = session.execute(
                select(Project.issuer_entity_id).where(
                    Project.id == self._project_id,
                    Project.is_deleted == 0,
                )
            ).scalar_one_or_none()
        if issuer is None:
            raise NexusError("VALIDATION_ERROR", "project has no issuer entity; run entity resolution first")
        return issuer


__all__ = ["PostgresFactsPort"]
