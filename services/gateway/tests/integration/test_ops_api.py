"""Integration tests for the T59 ops API: org settings/audit, cross-org isolation and export approval.

PostgreSQL comes from the shared ``pg_urls`` fixture (random port). No container is started by this module
itself; the gate runs integration tests with a concurrency cap.
"""

from __future__ import annotations

import uuid
from collections.abc import Iterator
from dataclasses import dataclass
from typing import Any

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, select
from sqlalchemy.engine import Engine

from nexus_common.auth import make_dev_token
from nexus_common.db import reset_engine, session_scope
from nexus_common.models import (
    AuditLog,
    ConfigChange,
    DdTemplate,
    Export,
    Org,
    OrgSetting,
    Project,
    ProjectGroup,
    ProjectMember,
    Review,
    User,
)
from nexus_gateway import deps, middleware
from nexus_gateway.app import create_app

pytestmark = pytest.mark.integration


@pytest.fixture(autouse=True)
def dev_auth_secrets(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    from nexus_common.config import get_settings

    monkeypatch.setenv("NEXUS_DEV_JWT_SECRET", "t" * 40)
    monkeypatch.setenv("NEXUS_SERVICE_TOKEN", "s" * 32)
    get_settings.cache_clear()
    yield
    monkeypatch.undo()
    get_settings.cache_clear()


@pytest.fixture(autouse=True)
def relaxed_limits(monkeypatch: pytest.MonkeyPatch) -> None:
    for module in (deps, middleware):
        monkeypatch.setattr(module, "ORG_RATE_PER_S", 100000.0)
        monkeypatch.setattr(module, "ORG_BURST", 100000)
        monkeypatch.setattr(module, "USER_RATE_PER_S", 100000.0)
        monkeypatch.setattr(module, "USER_BURST", 100000)
        monkeypatch.setattr(module, "ROUTE_RATE_PER_S", 100000.0)
        monkeypatch.setattr(module, "ROUTE_BURST", 100000)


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


@pytest.fixture
def client() -> Iterator[TestClient]:
    with TestClient(create_app()) as test_client:
        yield test_client


@dataclass(frozen=True)
class Seed:
    org: Any
    other_org: Any
    group: ProjectGroup
    admin: User
    analyst: User
    reviewer: User
    project: Project
    other_project: Project
    export: Export
    template: DdTemplate


def _add(session: Any, model: type[Any], **values: Any) -> Any:
    values.setdefault("created_by", "user:seed")
    if hasattr(model, "updated_by"):
        values.setdefault("updated_by", "user:seed")
    row = model(**values)
    session.add(row)
    session.flush()
    session.refresh(row)
    return row


def _create_org(owner_engine: Engine) -> Any:
    from sqlalchemy import text

    code = f"org-{uuid.uuid4().hex[:12]}"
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


def _user(session: Any, org: Org, name: str) -> User:
    return _add(
        session,
        User,
        org_id=org.id,
        keycloak_sub=f"sub-{name}-{uuid.uuid4().hex}",
        display_name=name,
        email=f"{name}-{uuid.uuid4().hex[:8]}@example.com",
    )


def _seed(owner_engine: Engine) -> Seed:
    org = _create_org(owner_engine)
    other_org = _create_org(owner_engine)
    with session_scope(org.id) as session:
        group = _add(session, ProjectGroup, org_id=org.id, code="g1", name="Group 1")
        admin = _user(session, org, "admin")
        analyst = _user(session, org, "analyst")
        reviewer = _user(session, org, "reviewer")
        project = _add(
            session,
            Project,
            org_id=org.id,
            group_id=group.id,
            scenario="cn_ipo",
            exchange="sse",
            board="star",
            external_ref="T59A",
            issuer_key=f"sse:T59A-{uuid.uuid4().hex[:6]}",
            title="T59 Project",
            confidentiality="normal",
            status="reviewing",
            created_by=f"user:{analyst.id}",
        )
        _add(
            session,
            ProjectMember,
            org_id=org.id,
            project_id=project.id,
            user_id=analyst.id,
            member_role="analyst",
        )
        _add(
            session,
            ProjectMember,
            org_id=org.id,
            project_id=project.id,
            user_id=reviewer.id,
            member_role="reviewer",
        )
        template = _add(
            session,
            DdTemplate,
            org_id=org.id,
            code="t59_template",
            kind="custom",
            name="T59 template",
            version=1,
            docx_object_key="templates/t59.docx",
            mapping_yaml="items: []",
            placeholders=[],
            status="validated",
        )
        export = _add(
            session,
            Export,
            org_id=org.id,
            project_id=project.id,
            template_id=template.id,
            status="awaiting_approval",
            object_key=f"exports/{project.id}/{uuid.uuid4()}.zip",
            manifest={"generated_at": "2026-10-27T00:00:00Z", "files": []},
            manifest_sha256="a" * 64,
            template_version=1,
            item_counts={"generated": 1, "manual_required": 0, "not_applicable": 0, "failed": 0},
        )
    with session_scope(other_org.id) as session:
        other_group = _add(session, ProjectGroup, org_id=other_org.id, code="g1", name="Other Group")
        other_project = _add(
            session,
            Project,
            org_id=other_org.id,
            group_id=other_group.id,
            scenario="cn_ipo",
            exchange="sse",
            board="star",
            external_ref="T59B",
            issuer_key=f"sse:T59B-{uuid.uuid4().hex[:6]}",
            title="Other Project",
            confidentiality="normal",
            status="created",
        )
    return Seed(
        org=org,
        other_org=other_org,
        group=group,
        admin=admin,
        analyst=analyst,
        reviewer=reviewer,
        project=project,
        other_project=other_project,
        export=export,
        template=template,
    )


def _headers(
    seed: Seed,
    user: User,
    *,
    roles: list[str],
    groups: list[str] | None = None,
) -> dict[str, str]:
    token = make_dev_token(
        sub=user.keycloak_sub,
        org_code=seed.org.code,
        roles=roles,
        groups=groups if groups is not None else [],
    )
    return {"Authorization": f"Bearer {token}"}


def test_org_settings_audit(owner_engine: Engine, client: TestClient) -> None:
    seed = _seed(owner_engine)
    headers = _headers(seed, seed.admin, roles=["org_admin"])

    updated = client.patch(
        "/api/v1/org/settings",
        json={
            "allow_cloud_llm_for_private": True,
            "private_retention_days": 30,
            "reason": "T59 integration test",
        },
        headers=headers,
    )

    assert updated.status_code == 200, updated.text
    assert updated.json()["allow_cloud_llm_for_private"] is True
    assert updated.json()["private_retention_days"] == 30

    with session_scope(seed.org.id) as session:
        setting = session.get(OrgSetting, seed.org.id)
        assert setting is not None
        assert setting.allow_cloud_llm_for_private is True
        audit = session.execute(select(AuditLog).where(AuditLog.action == "org.settings.update")).scalar_one()
        assert audit.result == "ok"
        change = session.execute(
            select(ConfigChange).where(
                ConfigChange.key == "llm.allow_cloud_llm_for_private",
                ConfigChange.org_id == seed.org.id,
            )
        ).scalar_one()
        assert change.new_value is True

    analyst = client.get(
        "/api/v1/org/settings",
        headers=_headers(seed, seed.analyst, roles=["analyst"], groups=["g1"]),
    )
    assert analyst.status_code == 403
    assert analyst.json()["code"] == "FORBIDDEN"


def test_degrade_and_eval_admin_only(owner_engine: Engine, client: TestClient) -> None:
    seed = _seed(owner_engine)
    org_admin = _headers(seed, seed.admin, roles=["org_admin"])
    platform_admin = _headers(seed, seed.admin, roles=["platform_admin"])

    assert client.get("/api/v1/system/degrade", headers=org_admin).status_code == 200
    denied = client.get("/api/v1/eval/runs", headers=org_admin)
    assert denied.status_code == 403
    assert denied.json()["code"] == "FORBIDDEN"
    assert client.get("/api/v1/eval/runs", headers=platform_admin).status_code == 200

    injection = {"component": "vllm", "mode": "timeout", "duration_s": 30}
    assert (
        client.post("/api/v1/system/fault-injections", json=injection, headers=org_admin).status_code == 403
    )
    created = client.post("/api/v1/system/fault-injections", json=injection, headers=platform_admin)
    assert created.status_code == 201, created.text
    assert created.json()["component"] == "vllm"


def test_cross_org_project_is_404_and_audited(owner_engine: Engine, client: TestClient) -> None:
    seed = _seed(owner_engine)
    headers = _headers(seed, seed.analyst, roles=["analyst"], groups=["g1"])

    response = client.get(f"/api/v1/projects/{seed.other_project.id}/exports", headers=headers)

    assert response.status_code == 404
    assert response.json()["code"] == "PROJECT_NOT_FOUND"
    with session_scope(seed.org.id) as session:
        denied = session.execute(
            select(AuditLog).where(
                AuditLog.action == "read.denied",
                AuditLog.target_id == str(seed.other_project.id),
            )
        ).scalar_one()
        assert denied.result == "denied"


def test_approve_export_requires_listed_reviewer(owner_engine: Engine, client: TestClient) -> None:
    seed = _seed(owner_engine)
    reason = {"reason": "两轮复核完成"}

    analyst = client.post(
        f"/api/v1/projects/{seed.project.id}/exports/{seed.export.id}:approve",
        json=reason,
        headers=_headers(seed, seed.analyst, roles=["analyst"], groups=["g1"]),
    )
    assert analyst.status_code == 403
    assert analyst.json()["code"] == "FORBIDDEN"

    reviewer = client.post(
        f"/api/v1/projects/{seed.project.id}/exports/{seed.export.id}:approve",
        json=reason,
        headers=_headers(seed, seed.reviewer, roles=["reviewer"]),
    )
    assert reviewer.status_code == 200, reviewer.text
    assert reviewer.json()["status"] == "approved"
    assert reviewer.json()["approved_by"] == str(seed.reviewer.id)

    with session_scope(seed.org.id) as session:
        review = session.execute(
            select(Review).where(
                Review.target_id == seed.export.id,
                Review.decision == "approve_export",
            )
        ).scalar_one()
        assert review.reviewer_id == seed.reviewer.id


def test_export_manifest_only_signs_after_approval_for_listed_reviewer(
    owner_engine: Engine, client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    from nexus_gateway.routers import exports

    seed = _seed(owner_engine)
    signed: list[str] = []

    def presign(bucket: str, key: str, **kwargs: Any) -> str:
        signed.append(key)
        return "https://example.test/approved.zip"

    monkeypatch.setattr(exports.storage, "presigned_get", presign)
    path = f"/api/v1/projects/{seed.project.id}/exports/{seed.export.id}/manifest"
    reviewer = _headers(seed, seed.reviewer, roles=["reviewer"])
    analyst = _headers(seed, seed.analyst, roles=["analyst"], groups=["g1"])
    for headers in (reviewer, analyst):
        draft = client.get(path, headers=headers)
        assert draft.status_code == 200
        assert draft.json()["download_url"] is None
    assert not signed
    approved = client.post(
        f"/api/v1/projects/{seed.project.id}/exports/{seed.export.id}:approve",
        json={"reason": "核对完成"},
        headers=reviewer,
    )
    assert approved.status_code == 200
    denied = client.get(path, headers=analyst)
    assert denied.status_code == 200
    assert denied.json()["download_url"] is None
    assert not signed
    allowed = client.get(path, headers=reviewer)
    assert allowed.status_code == 200
    assert allowed.json()["download_url"] == "https://example.test/approved.zip"
    assert len(signed) == 1


def test_export_preview_requires_reviewer_and_reads_verified_draft(
    owner_engine: Engine, client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    import hashlib
    from io import BytesIO
    from zipfile import ZipFile

    from docx import Document

    from nexus_common.models import ExportItem
    from nexus_gateway.routers import exports

    seed = _seed(owner_engine)
    doc = Document()
    doc.add_paragraph("请核查的草稿事实")
    payload = BytesIO()
    doc.save(payload)
    archive = BytesIO()
    with ZipFile(archive, "w") as zipped:
        zipped.writestr("item.docx", payload.getvalue())
    with session_scope(seed.org.id) as session:
        _add(
            session,
            ExportItem,
            org_id=seed.org.id,
            export_id=seed.export.id,
            code="5-1",
            title="测试底稿",
            status="generated",
            sort_order=1,
            object_key="item.docx",
            sha256=hashlib.sha256(payload.getvalue()).hexdigest(),
        )
    monkeypatch.setattr(exports.storage, "get_object_bounded", lambda *args: archive.getvalue())
    path = f"/api/v1/projects/{seed.project.id}/exports/{seed.export.id}/items/5-1/preview"
    analyst = client.get(path, headers=_headers(seed, seed.analyst, roles=["analyst"], groups=["g1"]))
    assert analyst.status_code == 403
    reviewer = client.get(path, headers=_headers(seed, seed.reviewer, roles=["reviewer"]))
    assert reviewer.status_code == 200, reviewer.text
    assert "请核查的草稿事实" in reviewer.json()["text"]
    assert reviewer.json()["truncated"] is False
    with session_scope(seed.org.id) as session:
        audit = session.execute(
            select(AuditLog).where(
                AuditLog.action == "export.item.preview", AuditLog.target_id == str(seed.export.id)
            )
        ).scalar_one()
        assert audit.result == "ok"
