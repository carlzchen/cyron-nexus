"""Integration tests for GET /me and GET /org/users (T13 AC5–AC6 and inbound edge cases)."""

from __future__ import annotations

import re
import uuid
from collections.abc import Iterator
from dataclasses import dataclass
from typing import Any

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.engine import Engine

from nexus_common.auth import make_dev_token
from nexus_common.db import reset_engine, session_scope
from nexus_common.models import Org, Project, ProjectGroup, ProjectMember, User
from nexus_gateway import deps
from nexus_gateway.app import create_app

REQUEST_ID_RE = re.compile(r"^[0-9a-f]{32}$")


@pytest.fixture(autouse=True)
def dev_auth_secrets(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """The session fixtures do not create `.env`; dev JWTs still need a non-empty HMAC key."""
    from nexus_common.config import get_settings

    monkeypatch.setenv("NEXUS_DEV_JWT_SECRET", "t" * 40)
    monkeypatch.setenv("NEXUS_SERVICE_TOKEN", "s" * 32)
    get_settings.cache_clear()
    yield
    monkeypatch.undo()
    get_settings.cache_clear()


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
class Seed:
    org: Org
    group: ProjectGroup
    other_group: ProjectGroup
    project: Project
    reviewer: User
    plain: User


def _add(session: Any, model: type[Any], **values: Any) -> Any:
    values.setdefault("created_by", "user:seed")
    values.setdefault("updated_by", "user:seed")
    row = model(**values)
    session.add(row)
    session.flush()
    session.refresh(row)
    return row


def _create_org(owner_engine: Engine, code: str) -> Org:
    from sqlalchemy import text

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


def _seed(owner_engine: Engine, *, reviewer_count: int = 1) -> Seed:
    org = _create_org(owner_engine, f"org-{uuid.uuid4().hex[:12]}")
    with session_scope(org.id) as session:
        group = _add(session, ProjectGroup, org_id=org.id, code="g1", name="Group 1")
        other_group = _add(session, ProjectGroup, org_id=org.id, code="g2", name="Group 2")
        reviewer = _add(
            session,
            User,
            org_id=org.id,
            keycloak_sub=f"sub-{uuid.uuid4().hex}",
            display_name="Reviewer One",
            email=f"reviewer-{uuid.uuid4().hex[:8]}@example.com",
        )
        plain = _add(
            session,
            User,
            org_id=org.id,
            keycloak_sub=f"sub-{uuid.uuid4().hex}",
            display_name="Plain Analyst",
            email=f"plain-{uuid.uuid4().hex[:8]}@example.com",
        )
        project = _add(
            session,
            Project,
            org_id=org.id,
            group_id=group.id,
            scenario="cn_ipo",
            exchange="sse",
            issuer_key=f"sse:{uuid.uuid4().hex[:8]}",
            title="Acme IPO",
            confidentiality="normal",
            status="created",
        )
        _add(
            session,
            ProjectMember,
            org_id=org.id,
            project_id=project.id,
            user_id=reviewer.id,
            member_role="reviewer",
        )
    return Seed(org, group, other_group, project, reviewer, plain)


def _token(seed: Seed, *, sub: str, roles: list[str], groups: list[str]) -> str:
    # users.keycloak_sub is globally unique; keep each seeded org's token subject distinct.
    return make_dev_token(sub=f"{sub}-{seed.org.id}", org_code=seed.org.code, roles=roles, groups=groups)


def _subject(seed: Seed, sub: str) -> str:
    return f"{sub}-{seed.org.id}"


def _client() -> TestClient:
    return TestClient(create_app())


def test_ac5_me_returns_contract_shape_and_token_groups(owner_engine: Engine) -> None:
    seed = _seed(owner_engine)
    token = _token(seed, sub="alice", roles=["analyst"], groups=["g1"])

    with _client() as client:
        response = client.get("/api/v1/me", headers={"Authorization": f"Bearer {token}"})

    assert response.status_code == 200
    body = response.json()
    assert set(body) == {"user_id", "display_name", "org", "roles", "groups"}
    assert uuid.UUID(body["user_id"])
    assert body["display_name"] == _subject(seed, "alice")
    assert body["org"] == {"id": str(seed.org.id), "code": seed.org.code, "name": seed.org.name}
    assert body["roles"] == ["analyst"]
    assert body["groups"] == [{"id": str(seed.group.id), "code": "g1", "name": "Group 1"}]


def test_me_without_token_is_unauthorized() -> None:
    with _client() as client:
        response = client.get("/api/v1/me")
    assert response.status_code == 401
    assert response.json()["code"] == "UNAUTHORIZED"


def test_ac6_org_users_role_filter_lists_only_org_reviewers(owner_engine: Engine) -> None:
    seed = _seed(owner_engine)
    # A reviewer in another org must never appear (RLS + explicit org filter).
    other_org = _create_org(owner_engine, f"org-{uuid.uuid4().hex[:12]}")
    with session_scope(other_org.id) as session:
        other_group = _add(session, ProjectGroup, org_id=other_org.id, code="g1", name="Other group")
        other_user = _add(
            session,
            User,
            org_id=other_org.id,
            keycloak_sub=f"sub-{uuid.uuid4().hex}",
            display_name="Other Reviewer",
            email=f"other-{uuid.uuid4().hex[:8]}@example.com",
        )
        other_project = _add(
            session,
            Project,
            org_id=other_org.id,
            group_id=other_group.id,
            scenario="cn_ipo",
            exchange="sse",
            issuer_key=f"sse:{uuid.uuid4().hex[:8]}",
            title="Other IPO",
            status="created",
        )
        _add(
            session,
            ProjectMember,
            org_id=other_org.id,
            project_id=other_project.id,
            user_id=other_user.id,
            member_role="reviewer",
        )

    token = _token(seed, sub="admin", roles=["org_admin"], groups=["g1"])
    with _client() as client:
        response = client.get(
            "/api/v1/org/users",
            params={"role": "reviewer"},
            headers={"Authorization": f"Bearer {token}"},
        )

    assert response.status_code == 200
    body = response.json()
    ids = [item["user_id"] for item in body["items"]]
    assert ids == [str(seed.reviewer.id)]
    assert body["items"][0]["roles"] == ["reviewer"]
    assert body["total"] == 1
    assert body["page"] == 1
    assert body["size"] == 20


def test_org_users_requires_analyst_or_org_admin(owner_engine: Engine) -> None:
    seed = _seed(owner_engine)
    token = _token(seed, sub="viewer", roles=["reviewer"], groups=["g1"])
    with _client() as client:
        response = client.get("/api/v1/org/users", headers={"Authorization": f"Bearer {token}"})
    assert response.status_code == 403
    assert response.json()["code"] == "FORBIDDEN"


def test_org_users_query_and_out_of_range_page_are_empty(owner_engine: Engine) -> None:
    seed = _seed(owner_engine)
    token = _token(seed, sub="analyst", roles=["analyst"], groups=["g1"])
    with _client() as client:
        found = client.get(
            "/api/v1/org/users",
            params={"q": "plain"},
            headers={"Authorization": f"Bearer {token}"},
        )
        empty = client.get(
            "/api/v1/org/users",
            params={"page": 0},
            headers={"Authorization": f"Bearer {token}"},
        )
    assert found.status_code == 200
    assert [item["display_name"] for item in found.json()["items"]] == ["Plain Analyst"]
    assert empty.status_code == 200
    assert empty.json()["items"] == []


@pytest.mark.parametrize("bad_request_id", ["not-hex", "ABCDEF" * 4, "a" * 31, "a" * 33])
def test_invalid_x_request_id_is_regenerated(owner_engine: Engine, bad_request_id: str) -> None:
    seed = _seed(owner_engine)
    token = _token(seed, sub="alice", roles=["analyst"], groups=["g1"])
    with _client() as client:
        response = client.get(
            "/api/v1/me",
            headers={
                "Authorization": f"Bearer {token}",
                "X-Request-ID": bad_request_id,
            },
        )
    assert response.status_code == 200
    returned = response.headers["X-Request-ID"]
    assert returned != bad_request_id
    assert REQUEST_ID_RE.fullmatch(returned)


def test_valid_x_request_id_is_preserved(owner_engine: Engine) -> None:
    seed = _seed(owner_engine)
    token = _token(seed, sub="alice", roles=["analyst"], groups=["g1"])
    valid = uuid.uuid4().hex
    with _client() as client:
        response = client.get(
            "/api/v1/me",
            headers={"Authorization": f"Bearer {token}", "X-Request-ID": valid},
        )
    assert response.headers["X-Request-ID"] == valid


def test_organisation_rate_limit_returns_429_with_retry_after(
    owner_engine: Engine, redis_url: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    from nexus_common.resilience import _redis

    _redis.reset_clients()
    monkeypatch.setattr(deps, "ORG_RATE_PER_S", 0.000001)
    monkeypatch.setattr(deps, "ORG_BURST", 1)
    monkeypatch.setattr(deps, "USER_RATE_PER_S", 1000.0)
    monkeypatch.setattr(deps, "USER_BURST", 1000)
    monkeypatch.setattr(deps, "ROUTE_RATE_PER_S", 1000.0)
    monkeypatch.setattr(deps, "ROUTE_BURST", 1000)

    seed = _seed(owner_engine)
    token = _token(seed, sub="alice", roles=["analyst"], groups=["g1"])
    headers = {"Authorization": f"Bearer {token}"}
    with _client() as client:
        first = client.get("/api/v1/me", headers=headers)
        limited = client.get("/api/v1/me", headers=headers)

    assert first.status_code == 200
    assert limited.status_code == 429
    assert limited.json()["code"] == "RATE_LIMITED"
    assert int(limited.headers["Retry-After"]) >= 1
