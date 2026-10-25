"""Integration tests for gateway project/sub-resource loading (T13 AC1–AC4 + soft delete)."""

from __future__ import annotations

import uuid
from collections.abc import Iterator
from dataclasses import dataclass
from typing import Any

import pytest
from sqlalchemy import create_engine
from sqlalchemy.engine import Engine

from nexus_common.auth import Principal
from nexus_common.db import reset_engine, session_scope
from nexus_common.errors import NexusError
from nexus_common.models import (
    Document,
    Org,
    Project,
    ProjectDocument,
    ProjectGroup,
    ProjectMember,
    User,
)
from nexus_gateway.deps import load_in_project, load_project


@pytest.fixture
def db(pg_urls: dict[str, str]) -> Iterator[dict[str, str]]:
    reset_engine()
    yield pg_urls
    reset_engine()


@pytest.fixture
def owner_engine(db: dict[str, str]) -> Iterator[Engine]:
    engine = create_engine(db["owner"])
    try:
        yield engine
    finally:
        engine.dispose()


@dataclass(frozen=True)
class Fixture:
    org: Org
    group: ProjectGroup
    other_group: ProjectGroup
    project: Project
    other_project: Project
    document: Document
    other_document: Document
    reviewer: User
    outsider: User


def _org(owner_engine: Engine, code: str | None = None) -> Org:
    from sqlalchemy import text

    code = code or f"org-{uuid.uuid4().hex[:12]}"
    with owner_engine.begin() as conn:
        row = conn.execute(
            text(
                "INSERT INTO orgs (code, name, kind, created_by, updated_by) "
                "VALUES (:code, :name, 'broker', 'user:seed', 'user:seed') "
                "RETURNING id, code, name"
            ),
            {"code": code, "name": f"Org {code}"},
        ).one()
    return Org(id=row.id, code=row.code, name=row.name)


def _add(session: Any, model: type[Any], **values: Any) -> Any:
    values.setdefault("created_by", "user:seed")
    values.setdefault("updated_by", "user:seed")
    row = model(**values)
    session.add(row)
    session.flush()
    session.refresh(row)
    return row


def _user(session: object, org_id: uuid.UUID, name: str) -> User:
    return _add(
        session,
        User,
        org_id=org_id,
        keycloak_sub=f"sub-{uuid.uuid4().hex}",
        display_name=name,
        email=f"{name.lower().replace(' ', '-')}-{uuid.uuid4().hex[:8]}@example.com",
    )


def _project(session: object, org_id: uuid.UUID, group_id: uuid.UUID, title: str) -> Project:
    return _add(
        session,
        Project,
        org_id=org_id,
        group_id=group_id,
        scenario="cn_ipo",
        exchange="sse",
        issuer_key=f"sse:{uuid.uuid4().hex[:8]}",
        title=title,
        confidentiality="normal",
        status="created",
    )


def _document(session: object, org_id: uuid.UUID, title: str) -> Document:
    digest = uuid.uuid4().hex + uuid.uuid4().hex
    return _add(
        session,
        Document,  # type: ignore[arg-type]
        org_id=org_id,
        source="upload",
        doc_type="other",
        title=title,
        object_key=f"private-{org_id}/{digest}.pdf",
        sha256=digest,
        mime_type="application/pdf",
        parse_status="parsed",
    )


def _fixture(owner_engine: Engine) -> Fixture:
    org = _org(owner_engine)
    with session_scope(org.id) as session:
        group = _add(session, ProjectGroup, org_id=org.id, code="g1", name="G1")
        other_group = _add(session, ProjectGroup, org_id=org.id, code="g2", name="G2")
        project = _project(session, org.id, group.id, "Project One")
        other_project = _project(session, org.id, group.id, "Project Two")
        document = _document(session, org.id, "Doc One")
        other_document = _document(session, org.id, "Doc Two")
        _add(session, ProjectDocument, org_id=org.id, project_id=project.id, document_id=document.id)
        _add(
            session,
            ProjectDocument,
            org_id=org.id,
            project_id=other_project.id,
            document_id=other_document.id,
        )
        reviewer = _user(session, org.id, "Listed Reviewer")
        outsider = _user(session, org.id, "Outside Analyst")
        _add(
            session,
            ProjectMember,
            org_id=org.id,
            project_id=project.id,
            user_id=reviewer.id,
            member_role="reviewer",
        )
    return Fixture(
        org,
        group,
        other_group,
        project,
        other_project,
        document,
        other_document,
        reviewer,
        outsider,
    )


def _principal(
    fx: Fixture,
    *roles: str,
    groups: tuple[str, ...] = (),
    user_id: uuid.UUID | None = None,
) -> Principal:
    uid = user_id or uuid.uuid4()
    return Principal(
        user_id=uid,
        org_id=fx.org.id,
        org_code=fx.org.code,
        roles=frozenset(roles),  # type: ignore[arg-type]
        group_codes=frozenset(groups),
        actor=f"user:{uid}",
    )


def _assert_code(exc: pytest.ExceptionInfo[NexusError], code: str) -> None:
    assert exc.value.code == code
    assert exc.value.status == 404


def test_ac1_project_from_another_org_is_not_found(owner_engine: Engine) -> None:
    fx = _fixture(owner_engine)
    other_org = _org(owner_engine)
    with session_scope(other_org.id) as session:
        group = _add(session, ProjectGroup, org_id=other_org.id, code="g1", name="Other G1")
        foreign_project = _project(session, other_org.id, group.id, "Foreign Project")

    principal = _principal(fx, "analyst", groups=("g1",))
    with pytest.raises(NexusError) as exc:
        load_project(foreign_project.id, principal, "read")
    _assert_code(exc, "PROJECT_NOT_FOUND")


def test_ac2_same_org_other_group_analyst_is_not_found(owner_engine: Engine) -> None:
    fx = _fixture(owner_engine)
    with session_scope(fx.org.id) as session:
        project = _project(session, fx.org.id, fx.other_group.id, "Other group project")

    analyst = _principal(fx, "analyst", groups=("g1",))
    with pytest.raises(NexusError) as exc:
        load_project(project.id, analyst, "read")
    _assert_code(exc, "PROJECT_NOT_FOUND")


def test_ac3_listed_reviewer_outside_group_can_load_project(owner_engine: Engine) -> None:
    fx = _fixture(owner_engine)
    reviewer = _principal(fx, "reviewer", groups=("g2",), user_id=fx.reviewer.id)

    loaded = load_project(fx.project.id, reviewer, "read")

    assert loaded.id == fx.project.id
    assert loaded.org_id == fx.org.id


def test_soft_deleted_project_is_not_found(owner_engine: Engine) -> None:
    fx = _fixture(owner_engine)
    with session_scope(fx.org.id) as session:
        row = session.get(Project, fx.project.id)
        assert row is not None
        row.is_deleted = 1
        session.flush()

    analyst = _principal(fx, "analyst", groups=("g1",))
    with pytest.raises(NexusError) as exc:
        load_project(fx.project.id, analyst, "read")
    _assert_code(exc, "PROJECT_NOT_FOUND")


def test_ac4_document_from_another_project_is_not_found(owner_engine: Engine) -> None:
    fx = _fixture(owner_engine)

    loaded = load_in_project(fx.project, "document", fx.document.id)
    assert loaded.id == fx.document.id

    with pytest.raises(NexusError) as exc:
        load_in_project(fx.project, "document", fx.other_document.id)
    _assert_code(exc, "DOCUMENT_NOT_FOUND")
    assert exc.value.code == "DOCUMENT_NOT_FOUND"


def test_unknown_document_id_is_not_found(owner_engine: Engine) -> None:
    fx = _fixture(owner_engine)
    with pytest.raises(NexusError) as exc:
        load_in_project(fx.project, "document", uuid.uuid4())
    _assert_code(exc, "DOCUMENT_NOT_FOUND")
