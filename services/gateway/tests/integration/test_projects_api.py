"""Integration tests for the projects and issuers gateway routes (T21).

The gateway talks to ingest/agent through nexus_common.http.client; every upstream call is mocked with
respx. PostgreSQL comes from the shared ``pg_urls`` fixture (random port, migrations already applied).
"""

from __future__ import annotations

import uuid
from collections.abc import Iterator
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

import httpx
import pytest
import respx
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, select, text
from sqlalchemy.engine import Engine

from nexus_common.auth import make_dev_token
from nexus_common.db import reset_engine, session_scope
from nexus_common.models import (
    PipelineTask,
    Project,
    ProjectGroup,
    ProjectMember,
    ProjectRun,
    ProjectStatusChange,
    Review,
    User,
)
from nexus_gateway import deps
from nexus_gateway.app import create_app

pytestmark = pytest.mark.integration

INGEST_URL = "http://localhost:8001"
AGENT_URL = "http://localhost:8005"

ISSUER: dict[str, Any] = {
    "exchange": "sse",
    "external_ref": "SSE001",
    "name": "Acme STAR Co., Ltd.",
    "board": "star",
    "audit_status": "已受理",
    "sponsor": "Sponsor Securities",
    "accepted_on": "2026-01-02",
    "updated_on": "2026-02-03",
}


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
def relaxed_rate_limits(monkeypatch: pytest.MonkeyPatch) -> None:
    """The limiter is covered by T13; project/issuer tests must not depend on Redis timing."""
    monkeypatch.setattr(deps, "ORG_RATE_PER_S", 100000.0)
    monkeypatch.setattr(deps, "ORG_BURST", 100000)
    monkeypatch.setattr(deps, "USER_RATE_PER_S", 100000.0)
    monkeypatch.setattr(deps, "USER_BURST", 100000)
    monkeypatch.setattr(deps, "ROUTE_RATE_PER_S", 100000.0)
    monkeypatch.setattr(deps, "ROUTE_BURST", 100000)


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
    outsider: User
    project: Project
    other_project: Project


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
            display_name="Reviewer One",
            email=f"reviewer-{uuid.uuid4().hex[:8]}@example.com",
        )
        outsider = _add(
            session,
            User,
            org_id=org.id,
            keycloak_sub=f"sub-outsider-{uuid.uuid4().hex}",
            display_name="Outsider Analyst",
            email=f"outsider-{uuid.uuid4().hex[:8]}@example.com",
        )
        project = _add(
            session,
            Project,
            org_id=org.id,
            group_id=group.id,
            scenario="cn_ipo",
            exchange="sse",
            board="star",
            external_ref="EXISTS",
            issuer_key="sse:EXISTS",
            title="Existing Project",
            confidentiality="normal",
            status="created",
            created_by=f"user:{creator.id}",
        )
        other_project = _add(
            session,
            Project,
            org_id=org.id,
            group_id=other_group.id,
            scenario="cn_ipo",
            exchange="sse",
            board="main",
            external_ref="SECRET",
            issuer_key="sse:SECRET",
            title="Secret Project",
            confidentiality="normal",
            status="created",
            created_by=f"user:{outsider.id}",
        )
        _add(
            session,
            ProjectMember,
            org_id=org.id,
            project_id=project.id,
            user_id=creator.id,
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
    return Seed(
        org=org,
        group=group,
        other_group=other_group,
        creator=creator,
        reviewer=reviewer,
        outsider=outsider,
        project=project,
        other_project=other_project,
    )


def _headers(
    seed: Seed,
    user: User,
    *,
    roles: list[str] | None = None,
    groups: list[str] | None = None,
) -> dict[str, str]:
    token = make_dev_token(
        sub=user.keycloak_sub,
        org_code=seed.org.code,
        roles=roles or ["analyst"],
        groups=groups if groups is not None else ["g1"],
    )
    return {"Authorization": f"Bearer {token}"}


def _creator_headers(seed: Seed) -> dict[str, str]:
    return _headers(seed, seed.creator, roles=["analyst"], groups=["g1"])


def _task(
    session: Any,
    seed: Seed,
    project: Project,
    *,
    status: str = "failed",
    step: str = "parse",
    task_key: str | None = None,
) -> PipelineTask:
    return _add(
        session,
        PipelineTask,
        org_id=seed.org.id,
        project_id=project.id,
        run_no=1,
        step=step,
        task_key=task_key or f"parse:{project.id}:{uuid.uuid4()}",
        status=status,
        attempts=1,
    )


def _agent_run_response(request: httpx.Request) -> httpx.Response:
    project_id = request.url.path.split("/")[-2]
    return httpx.Response(
        202,
        json={"project_id": project_id, "run_no": 1, "status": "ingesting"},
    )


# --------------------------------------------------------------------------- issuers


@respx.mock
def test_issuer_search_forwards_the_selected_exchange(owner_engine: Engine, client: TestClient) -> None:
    seed = _seed(owner_engine)
    route = respx.get(f"{INGEST_URL}/internal/ingest/issuers/search").mock(
        return_value=httpx.Response(200, json={"items": [ISSUER], "page": 1, "size": 20, "total": 1})
    )

    response = client.get(
        "/api/v1/issuers/search",
        params={"exchange": "sse", "q": "acme"},
        headers=_creator_headers(seed),
    )

    assert response.status_code == 200
    assert response.json()["items"][0]["external_ref"] == "SSE001"
    assert route.call_count == 1
    sent = route.calls[0].request
    assert sent.url.params["exchange"] == "sse"
    assert sent.url.params["q"] == "acme"
    assert sent.url.params["page"] == "1"
    assert sent.url.params["size"] == "20"


@respx.mock
def test_issuer_search_without_exchange_merges_every_supported_exchange(
    owner_engine: Engine, client: TestClient
) -> None:
    seed = _seed(owner_engine)
    boards = {"sse": "star", "szse": "chinext", "bse": "bse", "hkex": "hk_main"}

    def handler(request: httpx.Request) -> httpx.Response:
        exchange = request.url.params["exchange"]
        candidate = {
            **ISSUER,
            "exchange": exchange,
            "external_ref": f"{exchange.upper()}001",
            "board": boards[exchange],
        }
        return httpx.Response(200, json={"items": [candidate], "page": 1, "size": 20, "total": 1})

    route = respx.get(f"{INGEST_URL}/internal/ingest/issuers/search").mock(side_effect=handler)

    response = client.get(
        "/api/v1/issuers/search",
        params={"q": "acme"},
        headers=_creator_headers(seed),
    )

    assert response.status_code == 200
    body = response.json()
    assert [item["exchange"] for item in body["items"]] == ["sse", "szse", "bse", "hkex"]
    assert body["total"] == 4
    assert route.call_count == 4


@respx.mock
def test_issuer_search_bse_is_forwarded_to_ingest(owner_engine: Engine, client: TestClient) -> None:
    seed = _seed(owner_engine)
    bse_issuer = {
        **ISSUER,
        "exchange": "bse",
        "external_ref": "GF2023110003",
        "board": "bse",
    }
    route = respx.get(f"{INGEST_URL}/internal/ingest/issuers/search").mock(
        return_value=httpx.Response(200, json={"items": [bse_issuer], "page": 1, "size": 20, "total": 1})
    )

    response = client.get(
        "/api/v1/issuers/search",
        params={"exchange": "bse", "q": "acme"},
        headers=_creator_headers(seed),
    )

    assert response.status_code == 200
    assert response.json()["items"][0]["external_ref"] == "GF2023110003"
    assert route.call_count == 1
    assert route.calls.last.request.url.params["exchange"] == "bse"


def test_issuer_search_out_of_range_page_is_empty(owner_engine: Engine, client: TestClient) -> None:
    seed = _seed(owner_engine)
    response = client.get(
        "/api/v1/issuers/search",
        params={"exchange": "sse", "q": "acme", "page": 0},
        headers=_creator_headers(seed),
    )
    assert response.status_code == 200
    body = response.json()
    assert {k: body[k] for k in ("items", "page", "size", "total")} == {
        "items": [],
        "page": 0,
        "size": 20,
        "total": 0,
    }


# --------------------------------------------------------------------------- create


@respx.mock
def test_ac1_create_project_starts_run_and_creator_is_analyst_member(
    owner_engine: Engine, client: TestClient
) -> None:
    seed = _seed(owner_engine)
    ingest_route = respx.get(f"{INGEST_URL}/internal/ingest/issuers/sse/SSE001").mock(
        return_value=httpx.Response(200, json=ISSUER)
    )
    agent_route = respx.post(url__regex=rf"{AGENT_URL}/internal/agent/projects/[0-9a-f-]+/runs").mock(
        side_effect=_agent_run_response
    )

    response = client.post(
        "/api/v1/projects",
        json={"exchange": "sse", "external_ref": "SSE001", "group_id": str(seed.group.id)},
        headers=_creator_headers(seed),
    )

    assert response.status_code == 201
    body = response.json()
    new_id = uuid.UUID(body["id"])

    assert ingest_route.call_count == 1
    assert agent_route.call_count == 1

    # AC1 is asserted against the database, which is the source of truth (the agent mock writes nothing).
    with session_scope(seed.org.id) as session:
        project = session.execute(select(Project).where(Project.id == new_id)).scalar_one()
        assert project.issuer_key == "sse:SSE001"
        assert project.scenario == "cn_ipo"
        assert project.board == "star"
        assert project.exchange == "sse"
        assert project.external_ref == "SSE001"
        assert project.title == ISSUER["name"]
        assert project.group_id == seed.group.id
        assert project.confidentiality == "normal"
        assert project.status == "created"
        assert project.current_run_no == 0
        assert project.created_by == f"user:{seed.creator.id}"
        members = list(
            session.execute(select(ProjectMember).where(ProjectMember.project_id == project.id))
            .scalars()
            .all()
        )
        history = list(
            session.execute(select(ProjectStatusChange).where(ProjectStatusChange.project_id == project.id))
            .scalars()
            .all()
        )
    assert [(member.user_id, member.member_role) for member in members] == [(seed.creator.id, "analyst")]
    assert history == []
    assert body["status"] == "created"
    assert body["current_run_no"] == 0


@respx.mock
def test_ac2_restricted_project_returns_501(owner_engine: Engine, client: TestClient) -> None:
    seed = _seed(owner_engine)
    ingest_route = respx.get(f"{INGEST_URL}/internal/ingest/issuers/sse/SSE001").mock(
        return_value=httpx.Response(200, json=ISSUER)
    )

    response = client.post(
        "/api/v1/projects",
        json={
            "exchange": "sse",
            "external_ref": "SSE001",
            "group_id": str(seed.group.id),
            "confidentiality": "restricted",
        },
        headers=_creator_headers(seed),
    )

    assert response.status_code == 501
    assert response.json()["code"] == "NOT_IMPLEMENTED"
    assert ingest_route.call_count == 0
    with session_scope(seed.org.id) as session:
        assert (
            session.execute(select(Project).where(Project.issuer_key == "sse:SSE001")).scalars().first()
            is None
        )


@respx.mock
def test_create_project_does_not_write_agent_status(owner_engine: Engine, client: TestClient) -> None:
    seed = _seed(owner_engine)
    respx.get(f"{INGEST_URL}/internal/ingest/issuers/sse/SSE001").mock(
        return_value=httpx.Response(200, json=ISSUER)
    )

    def accepted_with_arbitrary_state(request: httpx.Request) -> httpx.Response:
        project_id = request.url.path.split("/")[-2]
        return httpx.Response(
            202,
            json={"project_id": project_id, "run_no": 7, "status": "done"},
        )

    respx.post(url__regex=rf"{AGENT_URL}/internal/agent/projects/[0-9a-f-]+/runs").mock(
        side_effect=accepted_with_arbitrary_state
    )

    response = client.post(
        "/api/v1/projects",
        json={"exchange": "sse", "external_ref": "SSE001", "group_id": str(seed.group.id)},
        headers=_creator_headers(seed),
    )

    assert response.status_code == 201
    body = response.json()
    assert body["status"] == "created"
    assert body["current_run_no"] == 0

    with session_scope(seed.org.id) as session:
        project = session.execute(select(Project).where(Project.id == uuid.UUID(body["id"]))).scalar_one()
        history = list(
            session.execute(select(ProjectStatusChange).where(ProjectStatusChange.project_id == project.id))
            .scalars()
            .all()
        )
    assert project.status == "created"
    assert project.current_run_no == 0
    assert history == []


@respx.mock
def test_ac3_duplicate_project_in_inaccessible_group_has_no_existing_id(
    owner_engine: Engine, client: TestClient
) -> None:
    seed = _seed(owner_engine)
    ingest_route = respx.get(f"{INGEST_URL}/internal/ingest/issuers/sse/SECRET").mock(
        return_value=httpx.Response(200, json={**ISSUER, "external_ref": "SECRET"})
    )

    response = client.post(
        "/api/v1/projects",
        json={"exchange": "sse", "external_ref": "SECRET", "group_id": str(seed.group.id)},
        headers=_creator_headers(seed),
    )

    assert response.status_code == 409
    body = response.json()
    assert body["code"] == "PROJECT_EXISTS"
    assert "existing_project_id" not in body
    assert ingest_route.call_count == 0


@respx.mock
def test_duplicate_project_in_visible_group_returns_existing_id(
    owner_engine: Engine, client: TestClient
) -> None:
    seed = _seed(owner_engine)
    respx.get(f"{INGEST_URL}/internal/ingest/issuers/sse/EXISTS").mock(
        return_value=httpx.Response(200, json={**ISSUER, "external_ref": "EXISTS"})
    )

    response = client.post(
        "/api/v1/projects",
        json={"exchange": "sse", "external_ref": "EXISTS", "group_id": str(seed.group.id)},
        headers=_creator_headers(seed),
    )

    assert response.status_code == 409
    body = response.json()
    assert body["code"] == "PROJECT_EXISTS"
    assert body["existing_project_id"] == str(seed.project.id)


# --------------------------------------------------------------------------- list / detail


def test_list_projects_respects_group_visibility(owner_engine: Engine, client: TestClient) -> None:
    seed = _seed(owner_engine)

    creator_response = client.get("/api/v1/projects", headers=_creator_headers(seed))
    assert creator_response.status_code == 200
    creator_body = creator_response.json()
    assert [item["id"] for item in creator_body["items"]] == [str(seed.project.id)]
    assert creator_body["total"] == 1

    admin_headers = _headers(seed, seed.creator, roles=["org_admin"], groups=[])
    admin_response = client.get("/api/v1/projects", headers=admin_headers)
    assert admin_response.status_code == 200
    assert admin_response.json()["total"] == 2


def test_list_projects_filters_status_and_paginates(owner_engine: Engine, client: TestClient) -> None:
    seed = _seed(owner_engine)
    empty = client.get(
        "/api/v1/projects",
        params={"status": "done"},
        headers=_creator_headers(seed),
    )
    assert empty.status_code == 200
    assert empty.json()["items"] == []

    out_of_range = client.get(
        "/api/v1/projects",
        params={"page": 0},
        headers=_creator_headers(seed),
    )
    assert out_of_range.status_code == 200
    assert out_of_range.json()["items"] == []


def test_get_project_returns_detail_with_counts(owner_engine: Engine, client: TestClient) -> None:
    seed = _seed(owner_engine)
    response = client.get(f"/api/v1/projects/{seed.project.id}", headers=_creator_headers(seed))

    assert response.status_code == 200
    body = response.json()
    assert body["id"] == str(seed.project.id)
    assert body["issuer_entity_id"] is None
    assert body["counts"] == {
        "documents": 0,
        "documents_parsed": 0,
        "documents_extracted": 0,
        "facts": 0,
        "flags_open": 0,
        "flags_total": 0,
        "flags_unacknowledged": 0,
        "candidates_pending": 0,
        "tasks_failed": 0,
    }


def test_get_project_from_another_group_is_not_found(owner_engine: Engine, client: TestClient) -> None:
    seed = _seed(owner_engine)
    response = client.get(f"/api/v1/projects/{seed.other_project.id}", headers=_creator_headers(seed))
    assert response.status_code == 404
    assert response.json()["code"] == "PROJECT_NOT_FOUND"


# --------------------------------------------------------------------------- delete


def test_ac5_delete_project_with_reviews_returns_conflict(owner_engine: Engine, client: TestClient) -> None:
    seed = _seed(owner_engine)
    with session_scope(seed.org.id) as session:
        _add(
            session,
            Review,
            org_id=seed.org.id,
            project_id=seed.project.id,
            target_type="project",
            target_id=seed.project.id,
            decision="complete_review",
            reason="all flags reviewed",
            reviewer_id=seed.reviewer.id,
            created_by=f"user:{seed.reviewer.id}",
        )

    response = client.delete(f"/api/v1/projects/{seed.project.id}", headers=_creator_headers(seed))

    assert response.status_code == 409
    assert response.json()["code"] == "PROJECT_HAS_REVIEWS"
    with session_scope(seed.org.id) as session:
        project = session.get(Project, seed.project.id)
        assert project is not None
        assert project.is_deleted == 0


def test_delete_project_soft_deletes(owner_engine: Engine, client: TestClient) -> None:
    seed = _seed(owner_engine)
    response = client.delete(f"/api/v1/projects/{seed.project.id}", headers=_creator_headers(seed))
    assert response.status_code == 204
    with session_scope(seed.org.id) as session:
        project = session.get(Project, seed.project.id)
        assert project is not None
        assert project.is_deleted == 1


def test_delete_project_with_active_run_returns_pipeline_running(
    owner_engine: Engine, client: TestClient
) -> None:
    seed = _seed(owner_engine)
    with session_scope(seed.org.id) as session:
        _add(
            session,
            ProjectRun,
            org_id=seed.org.id,
            project_id=seed.project.id,
            run_no=1,
            status="running",
        )

    response = client.delete(f"/api/v1/projects/{seed.project.id}", headers=_creator_headers(seed))

    assert response.status_code == 409
    assert response.json()["code"] == "PIPELINE_RUNNING"


# --------------------------------------------------------------------------- runs


@respx.mock
def test_start_run_forwards_to_agent(owner_engine: Engine, client: TestClient) -> None:
    seed = _seed(owner_engine)
    route = respx.post(f"{AGENT_URL}/internal/agent/projects/{seed.project.id}/runs").mock(
        return_value=httpx.Response(
            202,
            json={"project_id": str(seed.project.id), "run_no": 1, "status": "ingesting"},
        )
    )

    response = client.post(f"/api/v1/projects/{seed.project.id}/runs", headers=_creator_headers(seed))

    assert response.status_code == 202
    assert response.json() == {
        "project_id": str(seed.project.id),
        "run_no": 1,
        "status": "ingesting",
    }
    assert route.call_count == 1


def test_start_run_from_reviewing_is_invalid_state(owner_engine: Engine, client: TestClient) -> None:
    seed = _seed(owner_engine)
    with session_scope(seed.org.id) as session:
        project = session.get(Project, seed.project.id)
        assert project is not None
        project.status = "reviewing"

    response = client.post(f"/api/v1/projects/{seed.project.id}/runs", headers=_creator_headers(seed))

    assert response.status_code == 409
    assert response.json()["code"] == "INVALID_PROJECT_STATE"


def test_cancel_run_marks_run_cancelled_and_project_partial(owner_engine: Engine, client: TestClient) -> None:
    seed = _seed(owner_engine)
    with session_scope(seed.org.id) as session:
        project = session.get(Project, seed.project.id)
        assert project is not None
        project.status = "ingesting"
        run = _add(
            session,
            ProjectRun,
            org_id=seed.org.id,
            project_id=seed.project.id,
            run_no=1,
            status="running",
        )
        task = _task(session, seed, seed.project, status="running")

    response = client.post(
        f"/api/v1/projects/{seed.project.id}/runs/current:cancel",
        headers=_creator_headers(seed),
    )

    assert response.status_code == 202
    assert response.json() == {
        "project_id": str(seed.project.id),
        "run_no": 1,
        "status": "partial",
    }
    with session_scope(seed.org.id) as session:
        stored_run = session.get(ProjectRun, run.id)
        stored_task = session.get(PipelineTask, task.id)
        project = session.get(Project, seed.project.id)
        history = list(
            session.execute(
                select(ProjectStatusChange).where(
                    ProjectStatusChange.project_id == seed.project.id,
                    ProjectStatusChange.to_status == "partial",
                )
            )
            .scalars()
            .all()
        )
    assert stored_run is not None
    assert stored_run.status == "cancelled"
    assert stored_task is not None
    assert stored_task.status == "cancelled"
    assert project is not None
    assert project.status == "partial"
    assert len(history) == 1
    assert history[0].from_status == "ingesting"
    assert history[0].to_status == "partial"


def test_cancel_run_from_reviewing_sets_partial(owner_engine: Engine, client: TestClient) -> None:
    seed = _seed(owner_engine)
    with session_scope(seed.org.id) as session:
        project = session.get(Project, seed.project.id)
        assert project is not None
        project.status = "reviewing"
        _add(
            session,
            ProjectRun,
            org_id=seed.org.id,
            project_id=seed.project.id,
            run_no=1,
            status="interrupted",
        )

    response = client.post(
        f"/api/v1/projects/{seed.project.id}/runs/current:cancel",
        headers=_creator_headers(seed),
    )

    assert response.status_code == 202
    assert response.json()["status"] == "partial"
    with session_scope(seed.org.id) as session:
        project = session.get(Project, seed.project.id)
        history = list(
            session.execute(
                select(ProjectStatusChange).where(
                    ProjectStatusChange.project_id == seed.project.id,
                    ProjectStatusChange.from_status == "reviewing",
                    ProjectStatusChange.to_status == "partial",
                )
            )
            .scalars()
            .all()
        )
    assert project is not None
    assert project.status == "partial"
    assert len(history) == 1


def test_cancel_without_active_run_returns_no_active_run(owner_engine: Engine, client: TestClient) -> None:
    seed = _seed(owner_engine)
    response = client.post(
        f"/api/v1/projects/{seed.project.id}/runs/current:cancel",
        headers=_creator_headers(seed),
    )
    assert response.status_code == 409
    assert response.json()["code"] == "NO_ACTIVE_RUN"


# --------------------------------------------------------------------------- members


def test_list_members_includes_display_names(owner_engine: Engine, client: TestClient) -> None:
    seed = _seed(owner_engine)
    response = client.get(f"/api/v1/projects/{seed.project.id}/members", headers=_creator_headers(seed))
    assert response.status_code == 200
    body = response.json()
    assert {(item["user_id"], item["member_role"]) for item in body} == {
        (str(seed.creator.id), "analyst"),
        (str(seed.reviewer.id), "reviewer"),
    }
    assert all(item["display_name"] for item in body)


def test_ac4_adding_self_as_reviewer_is_forbidden(owner_engine: Engine, client: TestClient) -> None:
    seed = _seed(owner_engine)
    response = client.post(
        f"/api/v1/projects/{seed.project.id}/members",
        json={"user_id": str(seed.creator.id), "member_role": "reviewer"},
        headers=_creator_headers(seed),
    )

    assert response.status_code == 409
    assert response.json()["code"] == "SELF_REVIEW_FORBIDDEN"


def test_adding_an_analyst_as_reviewer_is_forbidden(owner_engine: Engine, client: TestClient) -> None:
    seed = _seed(owner_engine)
    _add_analyst = client.post(
        f"/api/v1/projects/{seed.project.id}/members",
        json={"user_id": str(seed.outsider.id), "member_role": "analyst"},
        headers=_creator_headers(seed),
    )
    assert _add_analyst.status_code == 201

    response = client.post(
        f"/api/v1/projects/{seed.project.id}/members",
        json={"user_id": str(seed.outsider.id), "member_role": "reviewer"},
        headers=_creator_headers(seed),
    )
    assert response.status_code == 409
    assert response.json()["code"] == "SELF_REVIEW_FORBIDDEN"


def test_adding_a_reviewer_as_analyst_is_forbidden(owner_engine: Engine, client: TestClient) -> None:
    seed = _seed(owner_engine)
    added = client.post(
        f"/api/v1/projects/{seed.project.id}/members",
        json={"user_id": str(seed.outsider.id), "member_role": "reviewer"},
        headers=_creator_headers(seed),
    )
    assert added.status_code == 201

    response = client.post(
        f"/api/v1/projects/{seed.project.id}/members",
        json={"user_id": str(seed.outsider.id), "member_role": "analyst"},
        headers=_creator_headers(seed),
    )
    assert response.status_code == 409
    assert response.json()["code"] == "SELF_REVIEW_FORBIDDEN"


def test_remove_member_from_another_project_is_not_found(owner_engine: Engine, client: TestClient) -> None:
    seed = _seed(owner_engine)
    with session_scope(seed.org.id) as session:
        foreign_member = _add(
            session,
            ProjectMember,
            org_id=seed.org.id,
            project_id=seed.other_project.id,
            user_id=seed.outsider.id,
            member_role="analyst",
        )

    response = client.delete(
        f"/api/v1/projects/{seed.project.id}/members/{foreign_member.id}",
        headers=_creator_headers(seed),
    )

    assert response.status_code == 404
    assert response.json()["code"] == "MEMBER_NOT_FOUND"
    with session_scope(seed.org.id) as session:
        stored = session.get(ProjectMember, foreign_member.id)
    assert stored is not None
    assert stored.is_deleted == 0


def test_create_project_in_foreign_group_is_forbidden(owner_engine: Engine, client: TestClient) -> None:
    seed = _seed(owner_engine)
    response = client.post(
        "/api/v1/projects",
        json={"exchange": "sse", "external_ref": "SSE001", "group_id": str(seed.other_group.id)},
        headers=_creator_headers(seed),
    )
    assert response.status_code == 403
    assert response.json()["code"] == "FORBIDDEN"


def test_add_and_remove_member(owner_engine: Engine, client: TestClient) -> None:
    seed = _seed(owner_engine)
    created = client.post(
        f"/api/v1/projects/{seed.project.id}/members",
        json={"user_id": str(seed.outsider.id), "member_role": "reviewer"},
        headers=_creator_headers(seed),
    )
    assert created.status_code == 201
    member = created.json()
    assert member["display_name"] == seed.outsider.display_name
    assert member["member_role"] == "reviewer"

    duplicate = client.post(
        f"/api/v1/projects/{seed.project.id}/members",
        json={"user_id": str(seed.outsider.id), "member_role": "reviewer"},
        headers=_creator_headers(seed),
    )
    assert duplicate.status_code == 409
    assert duplicate.json()["code"] == "MEMBER_EXISTS"

    removed = client.delete(
        f"/api/v1/projects/{seed.project.id}/members/{member['id']}",
        headers=_creator_headers(seed),
    )
    assert removed.status_code == 204
    with session_scope(seed.org.id) as session:
        stored = session.execute(
            select(ProjectMember).where(ProjectMember.id == uuid.UUID(member["id"]))
        ).scalar_one()
    assert stored.is_deleted == 1


def test_remove_creator_is_forbidden(owner_engine: Engine, client: TestClient) -> None:
    seed = _seed(owner_engine)
    with session_scope(seed.org.id) as session:
        member = session.execute(
            select(ProjectMember).where(
                ProjectMember.project_id == seed.project.id,
                ProjectMember.user_id == seed.creator.id,
            )
        ).scalar_one()
    response = client.delete(
        f"/api/v1/projects/{seed.project.id}/members/{member.id}",
        headers=_creator_headers(seed),
    )
    assert response.status_code == 403
    assert response.json()["code"] == "FORBIDDEN"


# --------------------------------------------------------------------------- history / tasks / issues


def test_history_is_ordered_oldest_first(owner_engine: Engine, client: TestClient) -> None:
    seed = _seed(owner_engine)
    with session_scope(seed.org.id) as session:
        _add(
            session,
            ProjectStatusChange,
            org_id=seed.org.id,
            project_id=seed.project.id,
            from_status="created",
            to_status="ingesting",
            reason="run started",
        )

    response = client.get(f"/api/v1/projects/{seed.project.id}/history", headers=_creator_headers(seed))

    assert response.status_code == 200
    assert response.json() == [
        {
            "from_status": "created",
            "to_status": "ingesting",
            "reason": "run started",
            "actor": "user:seed",
            "created_at": response.json()[0]["created_at"],
        }
    ]


def test_list_tasks_filters_status(owner_engine: Engine, client: TestClient) -> None:
    seed = _seed(owner_engine)
    with session_scope(seed.org.id) as session:
        _task(session, seed, seed.project, status="failed")
        _task(session, seed, seed.project, status="succeeded")

    failed = client.get(
        f"/api/v1/projects/{seed.project.id}/tasks",
        params={"status": "failed"},
        headers=_creator_headers(seed),
    )
    all_tasks = client.get(f"/api/v1/projects/{seed.project.id}/tasks", headers=_creator_headers(seed))

    assert failed.status_code == 200
    assert [item["status"] for item in failed.json()] == ["failed"]
    assert len(all_tasks.json()) == 2


def test_retry_task_replaces_it_with_a_queued_row(owner_engine: Engine, client: TestClient) -> None:
    seed = _seed(owner_engine)
    with session_scope(seed.org.id) as session:
        task = _task(session, seed, seed.project, status="failed")

    response = client.post(
        f"/api/v1/projects/{seed.project.id}/tasks/{task.id}:retry",
        headers=_creator_headers(seed),
    )

    assert response.status_code == 202
    body = response.json()
    assert body["status"] == "queued"
    assert body["attempts"] == 0
    assert body["task_key"] == task.task_key
    assert body["id"] != str(task.id)

    with session_scope(seed.org.id) as session:
        old = session.get(PipelineTask, task.id)
        new = session.get(PipelineTask, uuid.UUID(body["id"]))
    assert old is not None
    assert old.is_deleted == 1
    assert new is not None
    assert new.status == "queued"


def test_retry_task_from_another_project_is_not_found(owner_engine: Engine, client: TestClient) -> None:
    seed = _seed(owner_engine)
    with session_scope(seed.org.id) as session:
        foreign_task = _task(session, seed, seed.other_project, status="failed")

    response = client.post(
        f"/api/v1/projects/{seed.project.id}/tasks/{foreign_task.id}:retry",
        headers=_creator_headers(seed),
    )

    assert response.status_code == 404
    assert response.json()["code"] == "TASK_NOT_FOUND"


def test_retry_task_with_invalid_state_returns_conflict(owner_engine: Engine, client: TestClient) -> None:
    seed = _seed(owner_engine)
    with session_scope(seed.org.id) as session:
        task = _task(session, seed, seed.project, status="succeeded")

    response = client.post(
        f"/api/v1/projects/{seed.project.id}/tasks/{task.id}:retry",
        headers=_creator_headers(seed),
    )
    assert response.status_code == 409
    assert response.json()["code"] == "INVALID_TASK_STATE"


def test_skip_task_requires_a_reason(owner_engine: Engine, client: TestClient) -> None:
    seed = _seed(owner_engine)
    with session_scope(seed.org.id) as session:
        task = _task(session, seed, seed.project, status="dead")

    response = client.post(
        f"/api/v1/projects/{seed.project.id}/tasks/{task.id}:skip",
        json={},
        headers=_creator_headers(seed),
    )

    assert response.status_code == 422
    assert response.json()["code"] == "VALIDATION_ERROR"


def test_skip_task_keeps_completeness_incomplete(owner_engine: Engine, client: TestClient) -> None:
    seed = _seed(owner_engine)
    with session_scope(seed.org.id) as session:
        project = session.get(Project, seed.project.id)
        assert project is not None
        project.completeness = "incomplete"
        task = _task(session, seed, seed.project, status="dead")

    response = client.post(
        f"/api/v1/projects/{seed.project.id}/tasks/{task.id}:skip",
        json={"reason": "文件已从交易所下架"},
        headers=_creator_headers(seed),
    )

    assert response.status_code == 200
    assert response.json()["status"] == "skipped"
    with session_scope(seed.org.id) as session:
        stored = session.get(PipelineTask, task.id)
        project = session.get(Project, seed.project.id)
        audit = session.execute(
            text(
                "SELECT action, detail FROM audit_logs "
                "WHERE target_id = :target_id ORDER BY created_at DESC LIMIT 1"
            ),
            {"target_id": str(task.id)},
        ).one()
    assert stored is not None
    assert stored.status == "skipped"
    assert project is not None
    assert project.completeness == "incomplete"
    assert audit.action == "project.task.skip"
    assert audit.detail["reason"] == "文件已从交易所下架"


def test_issues_summarises_failed_skipped_and_degrade_reasons(
    owner_engine: Engine, client: TestClient
) -> None:
    seed = _seed(owner_engine)
    reason = {
        "level": 1,
        "component": "model_server",
        "reason": "embedding unavailable",
        "at": datetime(2026, 1, 2, tzinfo=UTC).isoformat(),
    }
    with session_scope(seed.org.id) as session:
        _add(
            session,
            ProjectRun,
            org_id=seed.org.id,
            project_id=seed.project.id,
            run_no=1,
            status="succeeded",
            degrade_reasons=[reason],
        )
        _task(session, seed, seed.project, status="failed")
        _task(session, seed, seed.project, status="dead")
        _task(session, seed, seed.project, status="skipped")

    response = client.get(f"/api/v1/projects/{seed.project.id}/issues", headers=_creator_headers(seed))

    assert response.status_code == 200
    body = response.json()
    assert body["completeness"] == "complete"
    assert len(body["failed_tasks"]) == 2
    assert len(body["skipped_tasks"]) == 1
    assert body["missing_documents"] == []
    assert len(body["degrade_reasons"]) == 1
    stored_reason = body["degrade_reasons"][0]
    assert stored_reason["level"] == 1
    assert stored_reason["component"] == "model_server"
    assert stored_reason["reason"] == "embedding unavailable"
    assert datetime.fromisoformat(stored_reason["at"]) == datetime(2026, 1, 2, tzinfo=UTC)


# --------------------------------------------------------------------------- review completion


@respx.mock
def test_complete_review_requires_listed_reviewer_and_forwards(
    owner_engine: Engine, client: TestClient
) -> None:
    seed = _seed(owner_engine)
    route = respx.post(f"{AGENT_URL}/internal/agent/projects/{seed.project.id}/review:complete").mock(
        return_value=httpx.Response(
            202,
            json={"project_id": str(seed.project.id), "run_no": 1, "status": "done"},
        )
    )

    forbidden = client.post(
        f"/api/v1/projects/{seed.project.id}/review:complete",
        headers=_creator_headers(seed),
    )
    assert forbidden.status_code == 403
    assert forbidden.json()["code"] == "FORBIDDEN"
    assert route.call_count == 0

    allowed = client.post(
        f"/api/v1/projects/{seed.project.id}/review:complete",
        headers=_headers(seed, seed.reviewer, roles=["reviewer"], groups=[]),
    )
    assert allowed.status_code == 202
    assert allowed.json()["status"] == "done"
    assert route.call_count == 1


@respx.mock
def test_complete_review_as_creator_is_self_review_forbidden(
    owner_engine: Engine, client: TestClient
) -> None:
    seed = _seed(owner_engine)
    with session_scope(seed.org.id) as session:
        _add(
            session,
            ProjectMember,
            org_id=seed.org.id,
            project_id=seed.project.id,
            user_id=seed.creator.id,
            member_role="reviewer",
        )
    route = respx.post(f"{AGENT_URL}/internal/agent/projects/{seed.project.id}/review:complete").mock(
        return_value=httpx.Response(
            202,
            json={"project_id": str(seed.project.id), "run_no": 1, "status": "done"},
        )
    )

    response = client.post(
        f"/api/v1/projects/{seed.project.id}/review:complete",
        headers=_headers(seed, seed.creator, roles=["analyst", "reviewer"], groups=["g1"]),
    )

    assert response.status_code == 409
    assert response.json()["code"] == "SELF_REVIEW_FORBIDDEN"
    assert route.call_count == 0


@respx.mock
def test_complete_review_as_analyst_member_is_self_review_forbidden(
    owner_engine: Engine, client: TestClient
) -> None:
    seed = _seed(owner_engine)
    with session_scope(seed.org.id) as session:
        _add(
            session,
            ProjectMember,
            org_id=seed.org.id,
            project_id=seed.project.id,
            user_id=seed.outsider.id,
            member_role="analyst",
        )
        _add(
            session,
            ProjectMember,
            org_id=seed.org.id,
            project_id=seed.project.id,
            user_id=seed.outsider.id,
            member_role="reviewer",
        )
    route = respx.post(f"{AGENT_URL}/internal/agent/projects/{seed.project.id}/review:complete").mock(
        return_value=httpx.Response(
            202,
            json={"project_id": str(seed.project.id), "run_no": 1, "status": "done"},
        )
    )

    response = client.post(
        f"/api/v1/projects/{seed.project.id}/review:complete",
        headers=_headers(seed, seed.outsider, roles=["reviewer"], groups=[]),
    )

    assert response.status_code == 409
    assert response.json()["code"] == "SELF_REVIEW_FORBIDDEN"
    assert route.call_count == 0


def test_kyb_create_associates_subject_and_dispatches_project_run(
    owner_engine: Engine, client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    from nexus_gateway.routers import kyb

    seed = _seed(owner_engine)
    uscc = "91110108777062155P"
    calls: list[str] = []

    def start_run(principal: Any, service: str, method: str, path: str, **kwargs: Any) -> Any:
        assert service == "agent"
        assert method == "POST"
        calls.append(path)
        return {"project_id": path.split("/")[-2], "run_no": 1, "status": "created"}

    monkeypatch.setattr(kyb, "call_internal", start_run)
    response = client.post(
        "/api/v1/kyb/projects",
        json={"uscc": uscc, "group_id": str(seed.group.id), "company_name": "机构输入的名称"},
        headers=_creator_headers(seed),
    )
    assert response.status_code == 201, response.text
    project_id = uuid.UUID(response.json()["id"])
    assert calls == [f"/internal/agent/projects/{project_id}/runs"]
    assert response.json()["completeness"] == "incomplete"
    with session_scope(seed.org.id) as session:
        from nexus_common.models import Entity

        project = session.get(Project, project_id)
        assert project is not None
        assert project.issuer_entity_id is not None
        entity = session.get(Entity, project.issuer_entity_id)
        assert entity is not None
        assert entity.org_id == seed.org.id
        assert entity.uscc == uscc
    result = client.get(f"/api/v1/kyb/projects/{project_id}/ubo", headers=_creator_headers(seed))
    assert result.status_code == 200
    assert result.json()["incomplete"] is True
    repeated = client.post(
        "/api/v1/kyb/projects",
        json={"uscc": uscc, "group_id": str(seed.group.id)},
        headers=_creator_headers(seed),
    )
    assert repeated.status_code == 409
    assert repeated.json()["existing_project_id"] == str(project_id)


def test_kyb_create_keeps_project_when_dispatch_unconfirmed(
    owner_engine: Engine, client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    from nexus_common.errors import NexusError
    from nexus_gateway.routers import kyb

    seed = _seed(owner_engine)

    def fail(*args: Any, **kwargs: Any) -> Any:
        raise NexusError("UPSTREAM_UNAVAILABLE", "unavailable")

    monkeypatch.setattr(kyb, "call_internal", fail)
    response = client.post(
        "/api/v1/kyb/projects",
        json={"uscc": "91110108777062155P", "group_id": str(seed.group.id)},
        headers=_creator_headers(seed),
    )
    assert response.status_code == 201
    assert response.json()["status"] == "created"
    assert "未确认" in response.json()["status_reason"]


def test_kyb_compute_recovers_existing_missing_subject(
    owner_engine: Engine, client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    from nexus_gateway.routers import kyb

    seed = _seed(owner_engine)
    with session_scope(seed.org.id) as session:
        row = session.get(Project, seed.project.id)
        assert row is not None
        row.scenario = "kyb"
        row.exchange = None
        row.board = None
        row.issuer_key = "kyb:91110108777062155P"
        row.issuer_entity_id = None

    def verify_subject(principal: Any, service: str, method: str, path: str, *, payload: Any) -> Any:
        with session_scope(seed.org.id) as session:
            project = session.get(Project, seed.project.id)
            assert project is not None
            assert project.issuer_entity_id is not None
            return {"entity_id": str(project.issuer_entity_id), "incomplete": True, "layers": {}}

    monkeypatch.setattr(kyb, "call_internal", verify_subject)
    response = client.post(f"/api/v1/kyb/projects/{seed.project.id}/ubo", headers=_creator_headers(seed))
    assert response.status_code == 200, response.text
    assert response.json()["incomplete"] is True
    with session_scope(seed.org.id) as session:
        row = session.get(Project, seed.project.id)
        assert row is not None
        assert row.issuer_entity_id is not None
        assert row.completeness == "incomplete"


def test_kyb_subject_scopes_user_input_and_reuses_public_or_same_org(
    owner_engine: Engine,
) -> None:
    from nexus_common.models import Entity
    from nexus_gateway.routers.kyb import _ensure_issuer

    seed = _seed(owner_engine)
    other = _create_org(owner_engine, f"org-{uuid.uuid4().hex[:12]}")
    uscc = "91110108777062155P"
    with session_scope(other.id) as session:
        other_id = _ensure_issuer(session, other.id, uscc, "另一机构的私有名称", "svc:test")
    with session_scope(seed.org.id) as session:
        ours_id = _ensure_issuer(session, seed.org.id, uscc, "本机构输入名称", "svc:test")
        assert ours_id != other_id
        assert _ensure_issuer(session, seed.org.id, uscc, "不同输入名称", "svc:test") == ours_id
    with session_scope(None) as session:
        assert session.get(Entity, ours_id) is None
        assert session.get(Entity, other_id) is None
        public = _add(session, Entity, kind="company", name="已验证公开名称", uscc=uscc, attrs={})
        public_id = public.id
    with session_scope(seed.org.id) as session:
        assert _ensure_issuer(session, seed.org.id, uscc, "不可覆盖公开名称", "svc:test") == public_id
        assert session.get(Entity, public_id).name == "已验证公开名称"


def test_kyb_subject_concurrent_creation_is_idempotent(owner_engine: Engine) -> None:
    from concurrent.futures import ThreadPoolExecutor
    from threading import Barrier

    from nexus_gateway.routers.kyb import _ensure_issuer

    seed = _seed(owner_engine)
    barrier = Barrier(2)

    def create() -> uuid.UUID:
        with session_scope(seed.org.id) as session:
            barrier.wait(timeout=10)
            return _ensure_issuer(session, seed.org.id, "91110108777062155P", "本机构主体", "svc:test")

    with ThreadPoolExecutor(max_workers=2) as executor:
        results = list(executor.map(lambda _: create(), range(2)))
    assert results[0] == results[1]


def test_kyb_duplicate_in_another_group_does_not_expose_project_id(
    owner_engine: Engine, client: TestClient
) -> None:
    seed = _seed(owner_engine)
    uscc = "91110108777062155P"
    with session_scope(seed.org.id) as session:
        project = session.get(Project, seed.other_project.id)
        assert project is not None
        project.scenario = "kyb"
        project.exchange = None
        project.board = None
        project.issuer_key = f"kyb:{uscc}"
    response = client.post(
        "/api/v1/kyb/projects",
        json={"uscc": uscc, "group_id": str(seed.group.id)},
        headers=_creator_headers(seed),
    )
    assert response.status_code == 409
    assert response.json()["code"] == "PROJECT_EXISTS"
    assert "existing_project_id" not in response.json()


def test_kyb_create_does_not_dispatch_without_run_permission(
    owner_engine: Engine, client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    from nexus_common.errors import NexusError
    from nexus_gateway.routers import kyb

    seed = _seed(owner_engine)

    def deny(*args: Any, **kwargs: Any) -> Any:
        raise NexusError("FORBIDDEN", "run denied")

    monkeypatch.setattr(kyb, "load_project_checked", deny)
    monkeypatch.setattr(kyb, "call_internal", lambda *args, **kwargs: pytest.fail("dispatch not authorized"))
    response = client.post(
        "/api/v1/kyb/projects",
        json={"uscc": "91110108777062155P", "group_id": str(seed.group.id)},
        headers=_creator_headers(seed),
    )
    assert response.status_code == 201
    assert "未确认" in response.json()["status_reason"]


def test_kyb_recompute_rejects_private_upload_arriving_during_calculation(
    owner_engine: Engine, client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    from nexus_common.models import Document, ProjectDocument
    from nexus_gateway.routers import kyb

    seed = _seed(owner_engine)
    with session_scope(seed.org.id) as session:
        project = session.get(Project, seed.project.id)
        assert project is not None
        project.scenario = "kyb"
        project.exchange = None
        project.board = None
        project.external_ref = None
        project.issuer_key = "kyb:91110108777062155P"
        project.issuer_entity_id = kyb._ensure_issuer(
            session, seed.org.id, "91110108777062155P", "测试", "svc:test"
        )
        issuer_id = project.issuer_entity_id

    def compute_with_concurrent_upload(*args: Any, **kwargs: Any) -> dict[str, Any]:
        with session_scope(seed.org.id) as session:
            document = Document(
                org_id=seed.org.id,
                source="upload",
                doc_type="contract",
                title="合成合同",
                object_key=f"uploads/{uuid.uuid4()}.pdf",
                sha256=uuid.uuid4().hex * 2,
                mime_type="application/pdf",
                parse_status="pending",
                created_by="test",
                updated_by="test",
            )
            session.add(document)
            session.flush()
            session.add(
                ProjectDocument(
                    org_id=seed.org.id,
                    project_id=seed.project.id,
                    document_id=document.id,
                    created_by="test",
                    updated_by="test",
                )
            )
        return {"entity_id": str(issuer_id), "incomplete": False}

    monkeypatch.setattr(kyb, "call_internal", compute_with_concurrent_upload)
    response = client.post(f"/api/v1/kyb/projects/{seed.project.id}/ubo", headers=_creator_headers(seed))
    assert response.status_code == 409
    assert response.json()["code"] == "RULES_RERUNNING"
