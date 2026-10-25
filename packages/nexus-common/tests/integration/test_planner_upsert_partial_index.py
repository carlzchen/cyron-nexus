"""Planner regression (final review, first live run): upsert against a partial unique index.

`ON CONFLICT (...) WHERE is_deleted = $1` cannot be matched to `... WHERE is_deleted = 0` by Postgres, so the
predicate must reach the server as a literal. Ingest crashed on its first real project because of this.
"""

import uuid

import psycopg
import pytest

from nexus_common.db import Repository, session_scope
from nexus_common.db.migrate import dsn
from nexus_common.models import Document, Project, ProjectDocument, ProjectGroup

pytestmark = pytest.mark.integration


class _Docs(Repository[Document]):
    model = Document


class _Groups(Repository[ProjectGroup]):
    model = ProjectGroup


class _Projects(Repository[Project]):
    model = Project


class _Links(Repository[ProjectDocument]):
    model = ProjectDocument


def test_upsert_with_expression_index_where_matches_partial_index(pg_urls: dict[str, str]) -> None:
    org_id = uuid.uuid4()
    with psycopg.connect(dsn(pg_urls["owner"]), autocommit=True) as conn:
        conn.execute(
            "INSERT INTO orgs(id,code,name,kind,created_by,updated_by) VALUES (%s,%s,'n','broker','t','t')",
            (org_id, f"o-{org_id.hex[:8]}"),
        )
    suffix = uuid.uuid4().hex[:8]
    with session_scope(None) as session:
        doc = _Docs(session).add(
            source="sse",
            doc_type="prospectus_filing",
            title="t",
            object_key=f"k/{suffix}.pdf",
            sha256=suffix * 8,
            mime_type="application/pdf",
            is_synthetic=True,
        )
        doc_id = doc.id
    with session_scope(org_id) as session:
        group = _Groups(session).add(org_id=org_id, code=f"g-{suffix}", name="g")
        project = _Projects(session).add(
            org_id=org_id,
            group_id=group.id,
            scenario="cn_ipo",
            issuer_key=f"sse:{suffix}",
            title="p",
            exchange="sse",
            board="star",
        )
        values = {"org_id": org_id, "project_id": project.id, "document_id": doc_id, "inquiry_round": None}
        first = _Links(session).upsert(
            ["project_id", "document_id"],
            values,
            index_where=ProjectDocument.is_deleted == 0,
            update_fields=["inquiry_round", "updated_by"],
        )
        # psycopg prepares after 5 executions and Postgres switches the prepared statement to a generic plan after
        # 5 more; a generic plan cannot infer the partial index from `is_deleted = $n` (real project: 21 files).
        for round_no in range(1, 31):
            second = _Links(session).upsert(
                ["project_id", "document_id"],
                {**values, "inquiry_round": round_no % 3 + 1},
                index_where=ProjectDocument.is_deleted == 0,
                update_fields=["inquiry_round", "updated_by"],
            )
    assert second.id == first.id
    assert second.inquiry_round == 30 % 3 + 1
