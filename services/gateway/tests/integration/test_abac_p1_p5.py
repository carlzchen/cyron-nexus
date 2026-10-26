"""T50 ABAC integration tests: P1-P5 through the gateway, denied audit rows, fail closed.

PostgreSQL comes from the shared ``pg_urls`` fixture; OPA is mocked with respx (CI has no decision-point
container). The mock evaluates the request payload with the same Python mirror used by the unit tests,
so a wrong attribute in the gateway's OPA input changes the outcome and fails the test.
"""

from __future__ import annotations

import json
import uuid
from collections.abc import Iterator
from dataclasses import dataclass
from typing import Any

import httpx
import pytest
import respx
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, select, text
from sqlalchemy.engine import Engine
from sqlalchemy.orm import joinedload, selectinload

from nexus_common import resilience
from nexus_common.auth import Principal, make_dev_token
from nexus_common.config import get_settings
from nexus_common.db import reset_engine, session_scope
from nexus_common.errors import NexusError
from nexus_common.models import Project, ProjectGroup, ProjectMember, User
from nexus_gateway import deps
from nexus_gateway.app import create_app
from nexus_gateway.authz import authorize

pytestmark = pytest.mark.integration

OPA_ENDPOINT = "http://localhost:8181/v1/data/nexus/authz/decision"
ACTIONS = frozenset({"read", "write", "review", "export_approve", "manage_members", "manage_project"})


@pytest.fixture(autouse=True)
def auth_and_opa(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    monkeypatch.setenv("NEXUS_DEV_JWT_SECRET", "t" * 40)
    monkeypatch.setenv("NEXUS_SERVICE_TOKEN", "s" * 32)
    monkeypatch.setenv("NEXUS_OPA_MODE", "on")
    monkeypatch.setenv("NEXUS_OPA_URL", "http://localhost:8181")
    monkeypatch.setattr(deps, "ORG_RATE_PER_S", 100000.0)
    monkeypatch.setattr(deps, "ORG_BURST", 100000)
    monkeypatch.setattr(deps, "USER_RATE_PER_S", 100000.0)
    monkeypatch.setattr(deps, "USER_BURST", 100000)
    monkeypatch.setattr(deps, "ROUTE_RATE_PER_S", 100000.0)
    monkeypatch.setattr(deps, "ROUTE_BURST", 100000)
    get_settings.cache_clear()
    resilience.reset_breakers()
    yield
    resilience.reset_breakers()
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


@pytest.fixture
def client() -> Iterator[TestClient]:
    with TestClient(create_app()) as test_client:
        yield test_client


@dataclass(frozen=True)
class Seed:
    org: Any
    group: ProjectGroup
    other_group: ProjectGroup
    creator: User
    reviewer: User
    other_reviewer: User
    outsider: User
    dual: User
    project: Project
    restricted: Project
    other_project: Project
    dual_project: Project


def _add(session: Any, model: type[Any], **values: Any) -> Any:
    values.setdefault("created_by", "user:seed")
    if hasattr(model, "updated_by"):
        values.setdefault("updated_by", "user:seed")
    row = model(**values)
    session.add(row)
    session.flush()
    session.refresh(row)
    return row


def _create_org(owner_engine: Engine, code: str) -> Any:
    from nexus_common.models import Org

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


def _seed(owner_engine: Engine) -> Seed:
    org = _create_org(owner_engine, f"org-{uuid.uuid4().hex[:12]}")
    with session_scope(org.id) as session:
        group = _add(session, ProjectGroup, org_id=org.id, code="g1", name="Group 1")
        other_group = _add(session, ProjectGroup, org_id=org.id, code="g2", name="Group 2")
        creator = _add(
            session,
            User,
            org_id=org.id,
            keycloak_sub=f"sub-creator-{uuid.uuid4().hex}",
            display_name="Creator Analyst",
            email=f"creator-{uuid.uuid4().hex[:8]}@example.com",
        )
        reviewer = _add(
            session,
            User,
            org_id=org.id,
            keycloak_sub=f"sub-reviewer-{uuid.uuid4().hex}",
            display_name="Listed Reviewer",
            email=f"reviewer-{uuid.uuid4().hex[:8]}@example.com",
        )
        other_reviewer = _add(
            session,
            User,
            org_id=org.id,
            keycloak_sub=f"sub-reviewer2-{uuid.uuid4().hex}",
            display_name="Unlisted Reviewer",
            email=f"reviewer2-{uuid.uuid4().hex[:8]}@example.com",
        )
        outsider = _add(
            session,
            User,
            org_id=org.id,
            keycloak_sub=f"sub-outsider-{uuid.uuid4().hex}",
            display_name="Other Group Analyst",
            email=f"outsider-{uuid.uuid4().hex[:8]}@example.com",
        )
        dual = _add(
            session,
            User,
            org_id=org.id,
            keycloak_sub=f"sub-dual-{uuid.uuid4().hex}",
            display_name="Analyst Reviewer",
            email=f"dual-{uuid.uuid4().hex[:8]}@example.com",
        )

        def make_project(
            *,
            project_group: ProjectGroup,
            external_ref: str,
            confidentiality: str,
            created_by: User,
        ) -> Project:
            return _add(
                session,
                Project,
                org_id=org.id,
                group_id=project_group.id,
                scenario="cn_ipo",
                exchange="sse",
                board="star",
                external_ref=external_ref,
                issuer_key=f"sse:{external_ref}",
                title=f"Project {external_ref}",
                confidentiality=confidentiality,
                status="created",
                created_by=f"user:{created_by.id}",
            )

        project = make_project(
            project_group=group, external_ref="NORMAL", confidentiality="normal", created_by=creator
        )
        restricted = make_project(
            project_group=group,
            external_ref="RESTRICTED",
            confidentiality="restricted",
            created_by=creator,
        )
        other_project = make_project(
            project_group=other_group,
            external_ref="OTHER",
            confidentiality="normal",
            created_by=outsider,
        )
        dual_project = make_project(
            project_group=group, external_ref="DUAL", confidentiality="normal", created_by=creator
        )

        for project_row, members in (
            (project, ((creator, "analyst"), (reviewer, "reviewer"))),
            (restricted, ((creator, "analyst"), (reviewer, "reviewer"))),
            (other_project, ((outsider, "analyst"),)),
            (dual_project, ((creator, "analyst"), (dual, "analyst"), (dual, "reviewer"))),
        ):
            for user, role in members:
                _add(
                    session,
                    ProjectMember,
                    org_id=org.id,
                    project_id=project_row.id,
                    user_id=user.id,
                    member_role=role,
                )
    return Seed(
        org=org,
        group=group,
        other_group=other_group,
        creator=creator,
        reviewer=reviewer,
        other_reviewer=other_reviewer,
        outsider=outsider,
        dual=dual,
        project=project,
        restricted=restricted,
        other_project=other_project,
        dual_project=dual_project,
    )


def _headers(seed: Seed, user: User, *, roles: list[str], groups: list[str]) -> dict[str, str]:
    token = make_dev_token(
        sub=user.keycloak_sub,
        org_code=seed.org.code,
        roles=roles,
        groups=groups,
    )
    return {"Authorization": f"Bearer {token}"}


def _reference_decision(payload: dict[str, Any]) -> tuple[bool, str]:
    user = payload["user"]
    proj = payload["project"]
    action = payload["action"]
    if user["org_id"] != proj["org_id"]:
        return False, "not_found:p1_org_mismatch"
    if action not in ACTIONS:
        return False, "forbidden:action_not_allowed"

    roles = set(user["roles"])
    groups = set(user["project_groups"])
    reviewers = set(proj["reviewer_ids"])
    analysts = set(proj["analyst_ids"])
    user_id = user.get("id") or ""
    actor = user.get("actor") or ""
    restricted = proj["confidentiality"] == "restricted"
    in_group = proj["group_id"] in groups
    listed = bool(user_id) and user_id in reviewers
    analyst = bool(user_id) and user_id in analysts
    creator = (bool(user_id) and proj["created_by"] == f"user:{user_id}") or (
        bool(actor) and proj["created_by"] == actor
    )

    visible = (
        (in_group and (not restricted or "analyst" in roles))
        or ("reviewer" in roles and (not restricted or listed))
        or ("org_admin" in roles and (not restricted or listed))
    )

    if action in {"manage_members", "manage_project"} and ("org_admin" in roles or creator):
        return True, "ok:p5_org_admin_manage" if "org_admin" in roles else "ok:creator"
    if not visible:
        if restricted and not listed and ("reviewer" in roles or "org_admin" in roles):
            return False, "not_found:restricted_not_listed"
        return False, "not_found:not_visible"
    if action == "read":
        if "analyst" in roles and in_group:
            return True, "ok:p2_analyst_group"
        if "reviewer" in roles and (not restricted or listed):
            return True, "ok:p3_reviewer_listed" if restricted else "ok:p3_reviewer_org"
        if "org_admin" in roles and (not restricted or listed):
            return True, "ok:p5_org_admin_listed" if restricted else "ok:p5_org_admin"
        return False, "forbidden:missing_role"
    if action == "write":
        return (
            (True, "ok:p2_analyst_group")
            if ("analyst" in roles and in_group)
            else (False, "forbidden:missing_role")
        )
    if action == "review":
        return (
            (True, "ok:p3_reviewer_listed")
            if ("reviewer" in roles and listed)
            else (False, "forbidden:missing_role")
        )
    if action == "export_approve":
        if "reviewer" in roles and listed and (analyst or creator):
            return False, "self_review:four_eyes"
        if "reviewer" in roles and listed:
            return True, "ok:p4_export_reviewer"
        return False, "forbidden:missing_role"
    return False, "forbidden:missing_role"


def _mock_opa() -> respx.Route:
    def handler(request: httpx.Request) -> httpx.Response:
        payload = json.loads(request.content)["input"]
        allow, reason = _reference_decision(payload)
        return httpx.Response(200, json={"result": {"allow": allow, "reason": reason}})

    return respx.post(OPA_ENDPOINT).mock(side_effect=handler)


def _problem(response: httpx.Response, status: int, code: str) -> None:
    assert response.status_code == status, response.text
    assert response.json()["code"] == code


# --------------------------------------------------------------------------- AC1 (cross-org)


@respx.mock
def test_cross_org_reads_yield_zero_rows(owner_engine: Engine, client: TestClient) -> None:
    seed = _seed(owner_engine)
    _mock_opa()
    other_org = _create_org(owner_engine, f"org-b-{uuid.uuid4().hex[:12]}")
    with session_scope(other_org.id) as session:
        stranger = _add(
            session,
            User,
            org_id=other_org.id,
            keycloak_sub=f"sub-stranger-{uuid.uuid4().hex}",
            display_name="Other Org",
            email=f"stranger-{uuid.uuid4().hex[:8]}@example.com",
        )
        stranger_sub = stranger.keycloak_sub

    for roles in (["analyst"], ["platform_admin"]):
        token = make_dev_token(sub=stranger_sub, org_code=other_org.code, roles=roles, groups=["g1"])
        headers = {"Authorization": f"Bearer {token}"}
        listing = client.get("/api/v1/projects", headers=headers)
        assert listing.status_code == 200, listing.text
        assert listing.json()["items"] == []
        assert listing.json()["total"] == 0

        single = client.get(f"/api/v1/projects/{seed.project.id}", headers=headers)
        _problem(single, 404, "PROJECT_NOT_FOUND")


# --------------------------------------------------------------------------- AC2


@respx.mock
def test_ac2_analyst_other_group_gets_404_and_denied_audit(owner_engine: Engine, client: TestClient) -> None:
    seed = _seed(owner_engine)
    route = _mock_opa()

    response = client.get(
        f"/api/v1/projects/{seed.project.id}",
        headers=_headers(seed, seed.outsider, roles=["analyst"], groups=["g2"]),
    )
    _problem(response, 404, "PROJECT_NOT_FOUND")

    payload = json.loads(route.calls.last.request.content)["input"]
    assert payload["action"] == "read"
    assert payload["user"]["project_groups"] == ["g2"]
    assert payload["project"]["group_id"] == "g1"

    with session_scope(seed.org.id) as session:
        audit = session.execute(
            text(
                "SELECT result, action, detail FROM audit_logs "
                "WHERE target_id = :target_id ORDER BY created_at DESC LIMIT 1"
            ),
            {"target_id": str(seed.project.id)},
        ).one()
    assert audit.result == "denied"
    assert audit.action == "abac.read"


# --------------------------------------------------------------------------- AC3


@respx.mock
def test_ac3_restricted_project_requires_listed_reviewer(owner_engine: Engine, client: TestClient) -> None:
    seed = _seed(owner_engine)
    route = _mock_opa()

    denied = client.get(
        f"/api/v1/projects/{seed.restricted.id}",
        headers=_headers(seed, seed.other_reviewer, roles=["reviewer"], groups=["g2"]),
    )
    _problem(denied, 404, "PROJECT_NOT_FOUND")
    denied_input = json.loads(route.calls.last.request.content)["input"]
    assert denied_input["project"]["confidentiality"] == "restricted"
    assert str(seed.other_reviewer.id) not in denied_input["project"]["reviewer_ids"]

    allowed = client.get(
        f"/api/v1/projects/{seed.restricted.id}",
        headers=_headers(seed, seed.reviewer, roles=["reviewer"], groups=["g2"]),
    )
    assert allowed.status_code == 200, allowed.text
    assert allowed.json()["id"] == str(seed.restricted.id)
    allowed_input = json.loads(route.calls.last.request.content)["input"]
    assert str(seed.reviewer.id) in allowed_input["project"]["reviewer_ids"]
    # P3: a listed reviewer may cross project groups.
    assert "g1" not in allowed_input["user"]["project_groups"]


# --------------------------------------------------------------------------- AC4


@respx.mock
def test_ac4_export_approval_enforces_four_eyes(owner_engine: Engine) -> None:
    seed = _seed(owner_engine)
    _mock_opa()

    with session_scope(seed.org.id) as session:
        dual_project = (
            session.execute(
                select(Project)
                .options(joinedload(Project.group), selectinload(Project.project_members))
                .where(Project.id == seed.dual_project.id)
            )
            .unique()
            .scalar_one()
        )
        with pytest.raises(NexusError) as exc:
            authorize(
                Principal(
                    user_id=seed.dual.id,
                    org_id=seed.org.id,
                    org_code=seed.org.code,
                    roles=frozenset({"analyst", "reviewer"}),  # type: ignore[arg-type]
                    group_codes=frozenset({"g1"}),
                    actor=f"user:{seed.dual.id}",
                ),
                "export_approve",
                dual_project,
            )
    assert exc.value.code == "SELF_REVIEW_FORBIDDEN"
    # contracts/openapi.yaml maps SELF_REVIEW_FORBIDDEN to 409 (the task text's "403" is a typo).
    assert exc.value.status == 409

    # A reviewer who is also org_admin is still allowed when they are neither analyst nor creator.
    with session_scope(seed.org.id) as session:
        restricted = (
            session.execute(
                select(Project)
                .options(joinedload(Project.group), selectinload(Project.project_members))
                .where(Project.id == seed.restricted.id)
            )
            .unique()
            .scalar_one()
        )
        authorize(
            Principal(
                user_id=seed.reviewer.id,
                org_id=seed.org.id,
                org_code=seed.org.code,
                roles=frozenset({"reviewer", "org_admin"}),  # type: ignore[arg-type]
                group_codes=frozenset({"g2"}),
                actor=f"user:{seed.reviewer.id}",
            ),
            "export_approve",
            restricted,
        )


# --------------------------------------------------------------------------- AC5


@respx.mock
def test_ac5_opa_unavailable_is_internal_error(owner_engine: Engine, client: TestClient) -> None:
    seed = _seed(owner_engine)
    respx.post(OPA_ENDPOINT).mock(side_effect=httpx.ConnectError("opa down"))

    response = client.get(
        f"/api/v1/projects/{seed.project.id}",
        headers=_headers(seed, seed.creator, roles=["analyst"], groups=["g1"]),
    )
    _problem(response, 500, "INTERNAL_ERROR")


# --------------------------------------------------------------------------- edge cases


@respx.mock
def test_analyst_with_empty_groups_is_not_found(owner_engine: Engine, client: TestClient) -> None:
    seed = _seed(owner_engine)
    _mock_opa()
    response = client.get(
        f"/api/v1/projects/{seed.project.id}",
        headers=_headers(seed, seed.outsider, roles=["analyst"], groups=[]),
    )
    _problem(response, 404, "PROJECT_NOT_FOUND")

    # Even a project they created is invisible without the group claim (P2).
    own = client.get(
        f"/api/v1/projects/{seed.other_project.id}",
        headers=_headers(seed, seed.outsider, roles=["analyst"], groups=[]),
    )
    _problem(own, 404, "PROJECT_NOT_FOUND")


@respx.mock
def test_platform_admin_cannot_read_project_content(owner_engine: Engine, client: TestClient) -> None:
    seed = _seed(owner_engine)
    _mock_opa()
    response = client.get(
        f"/api/v1/projects/{seed.project.id}",
        headers=_headers(seed, seed.outsider, roles=["platform_admin"], groups=[]),
    )
    _problem(response, 404, "PROJECT_NOT_FOUND")
