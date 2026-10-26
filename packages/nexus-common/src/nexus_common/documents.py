"""Which documents of a project count: only the latest prospectus version is extracted and used (X17).

A project collects every published prospectus version (A-share: 申报稿 / 上会稿 / 注册稿, often several
re-filings of each). They are near-duplicates, so only the latest one is extracted and fed to resolution and
rules; older versions stay parsed and searchable. Inquiry responses are rounds, not versions, and are all kept.
"""

from __future__ import annotations

import datetime
import uuid
from collections.abc import Iterable
from dataclasses import dataclass

from sqlalchemy import select
from sqlalchemy.orm import Session

from nexus_common.models import Document, ProjectDocument

#: Version groups: documents in one group are versions of the same disclosure.
PROSPECTUS_GROUPS: tuple[frozenset[str], ...] = (
    frozenset({"prospectus_filing", "prospectus_hearing", "prospectus_registration"}),
    frozenset({"prospectus_hk", "phip"}),
)
#: Later review stage wins when two versions carry the same publication date.
_STAGE_RANK: dict[str, int] = {
    "prospectus_filing": 1,
    "prospectus_hearing": 2,
    "prospectus_registration": 3,
    "phip": 1,
    "prospectus_hk": 2,
}


@dataclass(frozen=True, slots=True)
class DocumentVersion:
    id: uuid.UUID
    doc_type: str
    published_at: datetime.date | None
    created_at: datetime.datetime


def superseded(documents: Iterable[DocumentVersion]) -> set[uuid.UUID]:
    """Ids of prospectus versions that a later version of the same group replaces."""
    docs = list(documents)
    out: set[uuid.UUID] = set()
    for group in PROSPECTUS_GROUPS:
        members = [doc for doc in docs if doc.doc_type in group]
        if len(members) < 2:
            continue
        latest = max(
            members,
            key=lambda doc: (
                doc.published_at or datetime.date.min,
                _STAGE_RANK.get(doc.doc_type, 0),
                doc.created_at,
                str(doc.id),
            ),
        )
        out.update(doc.id for doc in members if doc.id != latest.id)
    return out


def superseded_in_project(session: Session, project_id: uuid.UUID) -> set[uuid.UUID]:
    """`superseded` over the live documents attached to `project_id` (public and the session's org)."""
    rows = session.execute(
        select(Document.id, Document.doc_type, Document.published_at, Document.created_at)
        .join(ProjectDocument, ProjectDocument.document_id == Document.id)
        .where(
            ProjectDocument.project_id == project_id,
            ProjectDocument.is_deleted == 0,
            Document.is_deleted == 0,
        )
    ).all()
    return superseded(DocumentVersion(*row) for row in rows)


__all__ = ["PROSPECTUS_GROUPS", "DocumentVersion", "superseded", "superseded_in_project"]
