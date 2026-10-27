"""Private material requires project membership in addition to project ABAC."""

from datetime import UTC, datetime
from types import SimpleNamespace
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient

from nexus_common.auth import Principal
from nexus_gateway.app import create_app
from nexus_gateway.deps import gateway_principal, is_project_member
from nexus_gateway.routers import bank, documents, uploads


def test_membership_rejects_deleted_missing_and_cross_org() -> None:
    org, user = uuid4(), uuid4()
    principal = Principal(
        user_id=user, org_id=org, org_code="a", roles=frozenset({"analyst"}), group_codes=frozenset({"g"})
    )
    member = SimpleNamespace(user_id=user, is_deleted=0)
    project = SimpleNamespace(org_id=org, project_members=[member])
    assert is_project_member(project, principal)
    member.is_deleted = 1
    assert not is_project_member(project, principal)
    member.is_deleted = 0
    project.org_id = uuid4()
    assert not is_project_member(project, principal)
    project.org_id = org
    project.project_members = []
    assert not is_project_member(project, principal)


def test_non_member_cannot_access_private_file_bank_or_uploads_but_can_read_public_file(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    org, user, project_id, document_id = uuid4(), uuid4(), uuid4(), uuid4()
    principal = Principal(
        user_id=user, org_id=org, org_code="a", roles=frozenset({"analyst"}), group_codes=frozenset({"g"})
    )
    project = SimpleNamespace(id=project_id, org_id=org, project_members=[])
    document = SimpleNamespace(id=document_id, org_id=org, object_key="test")
    app = create_app()
    app.dependency_overrides[gateway_principal] = lambda: principal
    monkeypatch.setattr(documents, "load_project", lambda *args: project)
    monkeypatch.setattr(documents, "load_in_project", lambda *args: document)
    monkeypatch.setattr(documents, "_presign", lambda *args: "https://example.test/public")
    monkeypatch.setattr(documents, "_expires_at", lambda *args: datetime.now(UTC))
    monkeypatch.setattr(bank, "load_project_checked", lambda *args: project)
    monkeypatch.setattr(uploads, "load_project_checked", lambda *args: project)
    client = TestClient(app)
    path = f"/api/v1/projects/{project_id}"
    assert client.get(f"{path}/documents/{document_id}/file").status_code == 403
    assert client.get(f"{path}/bank/transactions").status_code == 403
    assert client.get(f"{path}/bank/imports").status_code == 403
    assert client.get(f"{path}/uploads").status_code == 403
    document.org_id = None
    assert client.get(f"{path}/documents/{document_id}/file").status_code == 200
