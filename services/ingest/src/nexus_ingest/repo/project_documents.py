"""Project <-> document links (strict org table, data-model.md#project_documents)."""

from __future__ import annotations

import uuid

from sqlalchemy import select

from nexus_common.db import Repository, session_scope
from nexus_common.models import Document, ProjectDocument


class ProjectDocumentRepo(Repository[ProjectDocument]):
    model = ProjectDocument

    def list_for_project(self, project_id: uuid.UUID) -> list[ProjectDocument]:
        return self.list(ProjectDocument.project_id == project_id)

    def documents_for_project(self, project_id: uuid.UUID) -> list[Document]:
        """Documents already linked to this project (public rows included via the RLS read policy)."""
        links = self.list_for_project(project_id)
        document_ids = [link.document_id for link in links]
        if not document_ids:
            return []
        stmt = select(Document).where(Document.id.in_(document_ids), Document.is_deleted == 0)
        return list(self.session.execute(stmt).scalars().all())

    def link(
        self, *, org_id: uuid.UUID, project_id: uuid.UUID, document_id: uuid.UUID, inquiry_round: int | None
    ) -> ProjectDocument:
        return self.upsert(
            ["project_id", "document_id"],
            {
                "org_id": org_id,
                "project_id": project_id,
                "document_id": document_id,
                "inquiry_round": inquiry_round,
            },
            index_where=ProjectDocument.is_deleted == 0,
            update_fields=["inquiry_round", "updated_by"],
        )


def existing_documents(org_id: uuid.UUID, project_id: uuid.UUID) -> list[Document]:
    with session_scope(org_id) as session:
        return ProjectDocumentRepo(session).documents_for_project(project_id)


def link_documents(
    org_id: uuid.UUID,
    project_id: uuid.UUID,
    links: list[tuple[uuid.UUID, int | None]],
) -> None:
    if not links:
        return
    with session_scope(org_id) as session:
        repo = ProjectDocumentRepo(session)
        for document_id, inquiry_round in links:
            repo.link(
                org_id=org_id,
                project_id=project_id,
                document_id=document_id,
                inquiry_round=inquiry_round,
            )
