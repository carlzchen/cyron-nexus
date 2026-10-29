"""Integration tests for the flag / candidate review routes (T23 AC1–AC5 and the concurrency edge case).

Every test seeds its own organisation and project (dev-setup.md "测试约定") and talks to the real gateway app
over dev JWTs. Internal services are mocked with respx; nothing leaves the process except PostgreSQL.
"""

from __future__ import annotations

import threading
import uuid
from collections.abc import Iterator
from dataclasses import dataclass
from typing import Any

import httpx
import pytest
import respx
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, select
from sqlalchemy.engine import Engine

from nexus_common.auth import make_dev_token
from nexus_common.config import get_settings
from nexus_common.db import reset_engine, session_scope
from nexus_common.models import (
    Document,
    Entity,
    EntityCandidate,
    EntityLink,
    ExtractionRun,
    Fact,
    Flag,
    GraphEdge,
    Org,
    Project,
    ProjectDocument,
    ProjectGroup,
    ProjectMember,
    Review,
    RuleRun,
    RuleSet,
    User,
)
from nexus_gateway.app import create_app
from nexus_gateway.routers import flags as flags_router

pytestmark = pytest.mark.integration


@pytest.fixture(autouse=True)
def dev_auth_secrets(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """The container fixtures do not create `.env`; dev JWTs still need a non-empty HMAC key."""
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
    org_id: uuid.UUID
    org_code: str
    group_code: str
    project_id: uuid.UUID
    other_project_id: uuid.UUID
    reviewer_id: uuid.UUID
    reviewer_sub: str
    analyst_id: uuid.UUID
    analyst_sub: str
    dual_id: uuid.UUID
    dual_sub: str
    issuer_id: uuid.UUID
    person_a_id: uuid.UUID
    person_b_id: uuid.UUID
    candidate_id: uuid.UUID
    rule_run_id: uuid.UUID
    rule_set_id: uuid.UUID
    hit_flag_id: uuid.UUID
    insufficient_flag_id: uuid.UUID
    other_flag_id: uuid.UUID


def _add(session: Any, entity: type[Any], **values: Any) -> Any:
    values.setdefault("created_by", "user:seed")
    values.setdefault("updated_by", "user:seed")
    row = entity(**values)
    session.add(row)
    session.flush()
    session.refresh(row)
    return row


def _org(owner_engine: Engine) -> Org:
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


def _user(session: Any, org_id: uuid.UUID, name: str, sub: str) -> User:
    return _add(
        session,
        User,
        org_id=org_id,
        keycloak_sub=sub,
        display_name=name,
        email=f"{uuid.uuid4().hex[:12]}@example.com",
    )


def _project(
    session: Any,
    org_id: uuid.UUID,
    group_id: uuid.UUID,
    title: str,
    *,
    status: str = "reviewing",
    created_by: str = "user:seed",
) -> Project:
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
        status=status,
        created_by=created_by,
    )


def _person(session: Any, name: str, scope: str) -> Entity:
    # Public entities are written in the platform session (RLS: org session may only write private rows).
    return _add(session, Entity, kind="person", name=name, person_scope_key=scope, org_id=None)


def _document(session: Any, org_id: uuid.UUID, title: str) -> Document:
    digest = uuid.uuid4().hex + uuid.uuid4().hex
    return _add(
        session,
        Document,
        org_id=org_id,
        source="upload",
        doc_type="other",
        title=title,
        object_key=f"private-{org_id}/{digest}.pdf",
        sha256=digest,
        mime_type="application/pdf",
        parse_status="parsed",
    )


def _fact(
    session: Any,
    *,
    org_id: uuid.UUID,
    project_id: uuid.UUID,
    document_id: uuid.UUID,
    quote: str,
) -> Fact:
    run = _add(
        session,
        ExtractionRun,
        org_id=org_id,
        project_id=project_id,
        document_id=document_id,
        fact_kind="officer",
        model="fake",
        prompt_version="v1",
        status="succeeded",
    )
    return _add(
        session,
        Fact,
        org_id=org_id,
        document_id=document_id,
        extraction_run_id=run.id,
        kind="officer",
        payload={"name": "张三"},
        quote=quote,
        page_start=1,
        page_end=1,
        verify_status="verified",
        conflict=False,
        merge_key=f"officer:{uuid.uuid4().hex}",
    )


def _path_step(issuer: Entity, person: Entity) -> dict[str, Any]:
    return {
        "edge_key": uuid.uuid4().hex + uuid.uuid4().hex,
        "rel_type": "DIRECTOR_OF",
        "src": str(issuer.id),
        "dst": str(person.id),
        "src_ref": {
            "id": str(issuer.id),
            "kind": "company",
            "name": issuer.name,
            "uscc": None,
        },
        "dst_ref": {"id": str(person.id), "kind": "person", "name": person.name},
        "provider": "document",
        "fact_ids": [],
        "props": {"position": "董事"},
    }


def _flag(
    session: Any,
    *,
    org_id: uuid.UUID,
    project_id: uuid.UUID,
    rule_run_id: uuid.UUID,
    rule_id: str,
    severity: str,
    outcome: str,
    dedupe_key: str,
    path: list[dict[str, Any]] | None = None,
    subject_id: uuid.UUID | None = None,
    object_id: uuid.UUID | None = None,
    missing_requirements: list[str] | None = None,
) -> Flag:
    return _add(
        session,
        Flag,
        org_id=org_id,
        project_id=project_id,
        rule_run_id=rule_run_id,
        rule_id=rule_id,
        rule_version="1.0.0",
        severity=severity,
        outcome=outcome,
        path=path or [],
        evidence=[],
        sac_refs=["5-12-14"],
        missing_requirements=missing_requirements or [],
        review_status="open",
        degraded_level=0,
        dedupe_key=dedupe_key,
        subject_entity_id=subject_id,
        object_entity_id=object_id,
    )


@pytest.fixture
def seed(owner_engine: Engine) -> Seed:
    org = _org(owner_engine)

    with session_scope(None) as session:
        rule_set = session.execute(
            select(RuleSet).where(
                RuleSet.code == "cn_ipo",
                RuleSet.is_active.is_(True),
                RuleSet.is_deleted == 0,
            )
        ).scalar_one()
        issuer = _add(session, Entity, kind="company", name="发行人", org_id=None)
        person_a = _person(session, "张三", f"sse:{uuid.uuid4().hex[:8]}")
        person_b = _person(session, "张三", f"sse:{uuid.uuid4().hex[:8]}")
        entity_a, entity_b = sorted((person_a.id, person_b.id))
        # Both ends are public, so the candidate is a public row (data-model.md#entity_candidates).
        candidate = _add(
            session,
            EntityCandidate,
            org_id=None,
            entity_a_id=entity_a,
            entity_b_id=entity_b,
            kind="possibly_same_person",
            confidence="0.800",
            evidence=[{"reason": "same_name", "detail": "同名"}],
        )

    with session_scope(org.id) as session:
        group = _add(session, ProjectGroup, org_id=org.id, code="g1", name="Group 1")
        reviewer = _user(session, org.id, "Reviewer One", f"reviewer-{org.id}")
        analyst = _user(session, org.id, "Analyst One", f"analyst-{org.id}")
        dual = _user(session, org.id, "Dual Role", f"dual-{org.id}")
        project = _project(
            session,
            org.id,
            group.id,
            "Review Project",
            created_by=f"user:{analyst.id}",
        )
        other_project = _project(session, org.id, group.id, "No Rule Run Project")
        project.issuer_entity_id = issuer.id
        session.flush()
        # Put one candidate end into the project's Postgres subgraph (deps._project_entity_ids).
        _add(
            session,
            GraphEdge,
            org_id=org.id,
            edge_key=uuid.uuid4().hex + uuid.uuid4().hex,
            src_entity_id=issuer.id,
            dst_entity_id=entity_a,
            rel_type="DIRECTOR_OF",
            strength="strong",
            props={},
            fact_ids=[],
            provider="document",
        )
        _add(
            session,
            ProjectMember,
            org_id=org.id,
            project_id=project.id,
            user_id=reviewer.id,
            member_role="reviewer",
        )
        _add(
            session,
            ProjectMember,
            org_id=org.id,
            project_id=project.id,
            user_id=analyst.id,
            member_role="analyst",
        )
        # Both roles on purpose: exercises SELF_REVIEW_FORBIDDEN (four eyes), not plain FORBIDDEN.
        _add(
            session,
            ProjectMember,
            org_id=org.id,
            project_id=project.id,
            user_id=dual.id,
            member_role="analyst",
        )
        _add(
            session,
            ProjectMember,
            org_id=org.id,
            project_id=project.id,
            user_id=dual.id,
            member_role="reviewer",
        )
        _add(
            session,
            ProjectMember,
            org_id=org.id,
            project_id=other_project.id,
            user_id=reviewer.id,
            member_role="reviewer",
        )
        rule_run = _add(
            session,
            RuleRun,
            org_id=org.id,
            project_id=project.id,
            rule_set_id=rule_set.id,
            status="succeeded",
            graph_backend="neo4j",
            degraded_level=0,
            coverage=[
                {
                    "rule_id": "CN-01",
                    "title": "客户/供应商与发行人一方存在关联路径",
                    "targets": 5,
                    "targets_with_data": 4,
                    "hits": 1,
                    "data_insufficient": 0,
                    "layers": {"document": 1},
                }
            ],
        )
        hit_flag = _flag(
            session,
            org_id=org.id,
            project_id=project.id,
            rule_run_id=rule_run.id,
            rule_id="CN-01",
            severity="high",
            outcome="hit",
            dedupe_key=f"CN-01:{issuer.id}:{entity_a}",
            path=[_path_step(issuer, person_a)],
            subject_id=issuer.id,
            object_id=entity_a,
        )
        insufficient_flag = _flag(
            session,
            org_id=org.id,
            project_id=project.id,
            rule_run_id=rule_run.id,
            rule_id="CN-04",
            severity="info",
            outcome="data_insufficient",
            dedupe_key="CN-04:-:-",
            missing_requirements=["top_customer"],
        )
        other_flag = _flag(
            session,
            org_id=org.id,
            project_id=other_project.id,
            rule_run_id=rule_run.id,
            rule_id="CN-08",
            severity="low",
            outcome="hit",
            dedupe_key=f"CN-08:{issuer.id}:{entity_a}",
            path=[_path_step(issuer, person_a)],
            subject_id=issuer.id,
            object_id=entity_a,
        )

    return Seed(
        org_id=org.id,
        org_code=org.code,
        group_code="g1",
        project_id=project.id,
        other_project_id=other_project.id,
        reviewer_id=reviewer.id,
        reviewer_sub=reviewer.keycloak_sub,
        analyst_id=analyst.id,
        analyst_sub=analyst.keycloak_sub,
        dual_id=dual.id,
        dual_sub=dual.keycloak_sub,
        issuer_id=issuer.id,
        person_a_id=entity_a,
        person_b_id=entity_b,
        candidate_id=candidate.id,
        rule_run_id=rule_run.id,
        rule_set_id=rule_set.id,
        hit_flag_id=hit_flag.id,
        insufficient_flag_id=insufficient_flag.id,
        other_flag_id=other_flag.id,
    )


def _client() -> TestClient:
    return TestClient(create_app())


def _token(seed: Seed, sub: str, roles: list[str], groups: list[str] | None = None) -> str:
    return make_dev_token(sub=sub, org_code=seed.org_code, roles=roles, groups=groups or ["g1"])


def _reviewer_token(seed: Seed) -> str:
    return _token(seed, seed.reviewer_sub, ["reviewer"])


def _analyst_token(seed: Seed) -> str:
    return _token(seed, seed.analyst_sub, ["analyst"])


def _headers(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


def _flag_url(seed: Seed, suffix: str = "") -> str:
    return f"/api/v1/projects/{seed.project_id}/flags{suffix}"


def _candidate_url(seed: Seed, suffix: str = "") -> str:
    return f"/api/v1/projects/{seed.project_id}/candidates{suffix}"


def _assert_problem(response: httpx.Response, status: int, code: str) -> None:
    assert response.status_code == status, response.text
    body = response.json()
    assert body["code"] == code
    assert response.headers["content-type"].startswith("application/problem+json")


def _rerun_payload(*, created: int = 3, retired: int = 1) -> dict[str, Any]:
    return {
        "rule_run_id": str(uuid.uuid4()),
        "status": "succeeded",
        "backend": "neo4j",
        "degraded_level": 0,
        "counts": {
            "hit": created,
            "data_insufficient": 0,
            "created": created,
            "updated": 0,
            "retired": retired,
        },
        "coverage": [],
    }


def _rerun_route(seed: Seed) -> str:
    return f"{get_settings().agent_url}/internal/agent/projects/{seed.project_id}/rerun-rules"


# --------------------------------------------------------------------------- AC1


def test_ac1_analyst_confirm_is_forbidden_but_comment_succeeds(seed: Seed) -> None:
    token = _analyst_token(seed)
    with _client() as client:
        forbidden = client.post(
            _flag_url(seed, f"/{seed.hit_flag_id}/reviews"),
            json={"decision": "confirm", "reason": "同意命中"},
            headers=_headers(token),
        )
        commented = client.post(
            _flag_url(seed, f"/{seed.hit_flag_id}/reviews"),
            json={"decision": "comment", "reason": "需要再核对一遍"},
            headers=_headers(token),
        )

    _assert_problem(forbidden, 403, "FORBIDDEN")
    assert commented.status_code == 201, commented.text
    body = commented.json()
    assert body["decision"] == "comment"
    assert body["target_type"] == "flag"
    assert body["target_id"] == str(seed.hit_flag_id)
    assert body["reviewer"]["user_id"] == str(seed.analyst_id)

    with session_scope(seed.org_id) as session:
        flag = session.get(Flag, seed.hit_flag_id)
        assert flag is not None
        assert flag.review_status == "open"


# --------------------------------------------------------------------------- AC2


def test_ac2_dismiss_without_category_is_422(seed: Seed) -> None:
    with _client() as client:
        response = client.post(
            _flag_url(seed, f"/{seed.hit_flag_id}/reviews"),
            json={"decision": "dismiss", "reason": "误报"},
            headers=_headers(_reviewer_token(seed)),
        )

    _assert_problem(response, 422, "VALIDATION_ERROR")
    assert "dismiss_category" in response.json()["detail"]

    with session_scope(seed.org_id) as session:
        reviews = session.execute(select(Review).where(Review.target_id == seed.hit_flag_id)).scalars().all()
        assert reviews == []


def test_dismiss_with_category_marks_flag_dismissed(seed: Seed) -> None:
    with _client() as client:
        response = client.post(
            _flag_url(seed, f"/{seed.hit_flag_id}/reviews"),
            json={
                "decision": "dismiss",
                "reason": "招股书已披露",
                "dismiss_category": "already_disclosed",
            },
            headers=_headers(_reviewer_token(seed)),
        )

    assert response.status_code == 201, response.text
    assert response.json()["dismiss_category"] == "already_disclosed"
    with session_scope(seed.org_id) as session:
        flag = session.get(Flag, seed.hit_flag_id)
        assert flag is not None
        assert flag.review_status == "dismissed"


def test_category_on_non_dismiss_is_422(seed: Seed) -> None:
    with _client() as client:
        response = client.post(
            _flag_url(seed, f"/{seed.hit_flag_id}/reviews"),
            json={
                "decision": "confirm",
                "reason": "确认",
                "dismiss_category": "other",
            },
            headers=_headers(_reviewer_token(seed)),
        )
    _assert_problem(response, 422, "VALIDATION_ERROR")


# --------------------------------------------------------------------------- AC3


def test_ac3_acknowledge_data_insufficient_flag_confirms_it(seed: Seed) -> None:
    with _client() as client:
        response = client.post(
            _flag_url(seed, f"/{seed.insufficient_flag_id}/reviews"),
            json={"decision": "acknowledge", "reason": "已知数据缺失，接受风险"},
            headers=_headers(_reviewer_token(seed)),
        )

    assert response.status_code == 201, response.text
    assert response.json()["decision"] == "acknowledge"
    with session_scope(seed.org_id) as session:
        flag = session.get(Flag, seed.insufficient_flag_id)
        assert flag is not None
        assert flag.review_status == "confirmed"


def test_acknowledge_on_hit_flag_is_422(seed: Seed) -> None:
    with _client() as client:
        response = client.post(
            _flag_url(seed, f"/{seed.hit_flag_id}/reviews"),
            json={"decision": "acknowledge", "reason": "不适用"},
            headers=_headers(_reviewer_token(seed)),
        )
    _assert_problem(response, 422, "VALIDATION_ERROR")


# --------------------------------------------------------------------------- AC4


@respx.mock
def test_ac4_confirm_candidate_returns_flag_delta_and_calls_agent_rerun(seed: Seed) -> None:
    route = respx.post(_rerun_route(seed)).mock(
        return_value=httpx.Response(200, json=_rerun_payload(created=3, retired=1))
    )

    with _client() as client:
        response = client.post(
            _candidate_url(seed, f"/{seed.candidate_id}/reviews"),
            json={"decision": "confirm", "reason": "同名且同任职单位，确认为同一人"},
            headers=_headers(_reviewer_token(seed)),
        )

    assert response.status_code == 201, response.text
    body = response.json()
    assert body["flags_created"] == 3
    assert body["flags_retired"] == 1
    assert body["review"]["target_type"] == "entity_candidate"
    assert body["review"]["target_id"] == str(seed.candidate_id)
    assert route.call_count == 1

    with session_scope(seed.org_id) as session:
        links = (
            session.execute(
                select(EntityLink).where(
                    EntityLink.candidate_id == seed.candidate_id, EntityLink.is_deleted == 0
                )
            )
            .scalars()
            .all()
        )
        assert len(links) == 1
        assert links[0].link_type == "same_person"
        assert links[0].org_id == seed.org_id

        edges = (
            session.execute(
                select(GraphEdge).where(
                    GraphEdge.rel_type == "SAME_PERSON",
                    GraphEdge.src_entity_id == seed.person_a_id,
                    GraphEdge.is_deleted == 0,
                )
            )
            .scalars()
            .all()
        )
        assert len(edges) == 1
        assert edges[0].provider == "review"
        assert edges[0].strength == "strong"


# --------------------------------------------------------------------------- AC5


def test_ac5_latest_rule_run_without_runs_is_404(seed: Seed) -> None:
    with _client() as client:
        response = client.get(
            f"/api/v1/projects/{seed.other_project_id}/rule-runs/latest",
            headers=_headers(_reviewer_token(seed)),
        )
    _assert_problem(response, 404, "RULE_RUN_NOT_FOUND")


def test_latest_rule_run_returns_coverage(seed: Seed) -> None:
    with _client() as client:
        response = client.get(
            f"/api/v1/projects/{seed.project_id}/rule-runs/latest",
            headers=_headers(_reviewer_token(seed)),
        )

    assert response.status_code == 200, response.text
    body = response.json()
    assert body["rule_set_code"] == "cn_ipo"
    assert body["rule_set_version"] == "1.1.0"
    assert body["status"] == "succeeded"
    assert body["backend"] == "neo4j"
    assert body["coverage"][0]["rule_id"] == "CN-01"
    assert body["coverage"][0]["targets_with_data"] == 4


# --------------------------------------------------------------------------- edge case: concurrent reviews


def test_concurrent_reviews_append_both_and_last_writer_wins(
    seed: Seed, monkeypatch: pytest.MonkeyPatch
) -> None:
    token = _reviewer_token(seed)
    first_holds_lock = threading.Event()
    second_attempting = threading.Event()
    release_first = threading.Event()
    original = flags_router._lock_flag_row
    calls = 0

    def wrapped(session: Any, project: Project, flag_id: uuid.UUID) -> Flag:
        nonlocal calls
        calls += 1
        index = calls
        if index == 2:
            # The second request is about to block on the first request's row lock.
            second_attempting.set()
        row = original(session, project, flag_id)
        if index == 1:
            first_holds_lock.set()
            assert release_first.wait(20), "main thread never released the first review"
        return row

    monkeypatch.setattr(flags_router, "_lock_flag_row", wrapped)
    responses: dict[str, httpx.Response] = {}

    def first() -> None:
        with _client() as client:
            responses["first"] = client.post(
                _flag_url(seed, f"/{seed.hit_flag_id}/reviews"),
                json={"decision": "confirm", "reason": "第一条"},
                headers=_headers(token),
            )

    def second() -> None:
        with _client() as client:
            responses["second"] = client.post(
                _flag_url(seed, f"/{seed.hit_flag_id}/reviews"),
                json={
                    "decision": "dismiss",
                    "reason": "第二条",
                    "dismiss_category": "different_person",
                },
                headers=_headers(token),
            )

    first_thread = threading.Thread(target=first, name="first-review")
    first_thread.start()
    assert first_holds_lock.wait(20), "first review never acquired the row lock"
    second_thread = threading.Thread(target=second, name="second-review")
    second_thread.start()
    assert second_attempting.wait(20), "second review never reached the row lock"
    release_first.set()
    first_thread.join(30)
    second_thread.join(30)
    assert not first_thread.is_alive()
    assert not second_thread.is_alive()

    assert responses["first"].status_code == 201, responses["first"].text
    assert responses["second"].status_code == 201, responses["second"].text

    with session_scope(seed.org_id) as session:
        reviews = (
            session.execute(
                select(Review)
                .where(Review.target_type == "flag", Review.target_id == seed.hit_flag_id)
                .order_by(Review.created_at, Review.id)
            )
            .scalars()
            .all()
        )
        assert len(reviews) == 2
        flag = session.get(Flag, seed.hit_flag_id)
        assert flag is not None
        # The second transaction acquired the row lock after the first committed, so it wins.
        assert flag.review_status == "dismissed"


# --------------------------------------------------------------------------- reads, filters and 4-eyes / state guards


def test_list_flags_sorts_by_severity_and_filters(seed: Seed) -> None:
    with _client() as client:
        all_flags = client.get(_flag_url(seed), headers=_headers(_reviewer_token(seed)))
        insufficient = client.get(
            _flag_url(seed), params={"outcome": "data_insufficient"}, headers=_headers(_reviewer_token(seed))
        )
        high = client.get(
            _flag_url(seed), params={"severity": "high"}, headers=_headers(_reviewer_token(seed))
        )

    assert all_flags.status_code == 200
    body = all_flags.json()
    assert [item["rule_id"] for item in body["items"]] == ["CN-01", "CN-04"]
    assert body["total"] == 2
    assert body["items"][0]["still_hit"] is True
    assert body["items"][1]["still_hit"] is True

    assert [item["rule_id"] for item in insufficient.json()["items"]] == ["CN-04"]
    assert [item["rule_id"] for item in high.json()["items"]] == ["CN-01"]


def test_flag_detail_enriches_path_and_explanation(seed: Seed) -> None:
    with _client() as client:
        response = client.get(
            _flag_url(seed, f"/{seed.hit_flag_id}"), headers=_headers(_reviewer_token(seed))
        )

    assert response.status_code == 200, response.text
    body = response.json()
    assert body["title"] == "客户/供应商与发行人一方存在关联路径"
    assert body["paths_count"] == 1
    assert body["path"][0]["src_ref"]["name"] == "发行人"
    assert body["path"][0]["dst_ref"]["name"] == "张三"
    assert body["path"][0]["rel_type"] == "DIRECTOR_OF"
    assert body["alt_paths"] == []
    assert body["subject"]["id"] == str(seed.issuer_id)
    assert "张三" in body["explanation"]
    assert body["evidence"] == []
    assert body["reviews"] == []

    with _client() as client:
        after_comment = client.post(
            _flag_url(seed, f"/{seed.hit_flag_id}/reviews"),
            json={"decision": "comment", "reason": "看看路径"},
            headers=_headers(_analyst_token(seed)),
        )
        detail = client.get(_flag_url(seed, f"/{seed.hit_flag_id}"), headers=_headers(_reviewer_token(seed)))
    assert after_comment.status_code == 201
    assert [review["decision"] for review in detail.json()["reviews"]] == ["comment"]


def test_flag_from_another_project_is_404(seed: Seed) -> None:
    with _client() as client:
        response = client.get(
            _flag_url(seed, f"/{seed.other_flag_id}"), headers=_headers(_reviewer_token(seed))
        )
    _assert_problem(response, 404, "FLAG_NOT_FOUND")


def test_self_review_is_forbidden(seed: Seed) -> None:
    with session_scope(seed.org_id) as session:
        project = session.get(Project, seed.project_id)
        assert project is not None
        project.created_by = f"user:{seed.reviewer_id}"
        session.flush()

    with _client() as client:
        response = client.post(
            _flag_url(seed, f"/{seed.hit_flag_id}/reviews"),
            json={"decision": "confirm", "reason": "自己审自己"},
            headers=_headers(_reviewer_token(seed)),
        )
    _assert_problem(response, 409, "SELF_REVIEW_FORBIDDEN")


def test_review_while_rules_rerun_is_409_rules_rerunning(seed: Seed) -> None:
    with session_scope(seed.org_id) as session:
        project = session.get(Project, seed.project_id)
        assert project is not None
        project.status = "ruling"
        session.flush()

    with _client() as client:
        response = client.post(
            _flag_url(seed, f"/{seed.hit_flag_id}/reviews"),
            json={"decision": "confirm", "reason": "重跑期间"},
            headers=_headers(_reviewer_token(seed)),
        )
    _assert_problem(response, 409, "RULES_RERUNNING")


def test_review_outside_reviewing_state_is_invalid_project_state(seed: Seed) -> None:
    with session_scope(seed.org_id) as session:
        project = session.get(Project, seed.project_id)
        assert project is not None
        project.status = "done"
        session.flush()

    with _client() as client:
        response = client.post(
            _flag_url(seed, f"/{seed.hit_flag_id}/reviews"),
            json={"decision": "confirm", "reason": "已完成后补审"},
            headers=_headers(_reviewer_token(seed)),
        )
    _assert_problem(response, 409, "INVALID_PROJECT_STATE")


def test_list_candidates_and_cross_project_404(seed: Seed) -> None:
    token = _reviewer_token(seed)
    with _client() as client:
        listed = client.get(_candidate_url(seed), headers=_headers(token))
        filtered = client.get(_candidate_url(seed), params={"status": "confirmed"}, headers=_headers(token))
        foreign = client.post(
            f"/api/v1/projects/{seed.other_project_id}/candidates/{seed.candidate_id}/reviews",
            json={"decision": "comment", "reason": "越权探测"},
            headers=_headers(token),
        )

    assert listed.status_code == 200, listed.text
    body = listed.json()
    assert body["total"] == 1
    item = body["items"][0]
    assert item["id"] == str(seed.candidate_id)
    assert item["kind"] == "possibly_same_person"
    assert item["status"] == "pending"
    assert item["confidence"] == "0.8"
    assert item["evidence"] == [{"reason": "same_name", "detail": "同名", "fact_id": None}]

    assert filtered.status_code == 200
    assert filtered.json()["items"] == []

    # POST on another project's path must not reveal the candidate.
    _assert_problem(foreign, 404, "CANDIDATE_NOT_FOUND")


def test_flag_evidence_is_scoped_to_project_documents(seed: Seed) -> None:
    with session_scope(seed.org_id) as session:
        own_doc = _document(session, seed.org_id, "本项目招股书")
        foreign_doc = _document(session, seed.org_id, "其他项目私有材料")
        _add(
            session,
            ProjectDocument,
            org_id=seed.org_id,
            project_id=seed.project_id,
            document_id=own_doc.id,
        )
        _add(
            session,
            ProjectDocument,
            org_id=seed.org_id,
            project_id=seed.other_project_id,
            document_id=foreign_doc.id,
        )
        own_fact = _fact(
            session,
            org_id=seed.org_id,
            project_id=seed.project_id,
            document_id=own_doc.id,
            quote="本项目内引用：张三担任董事",
        )
        foreign_fact = _fact(
            session,
            org_id=seed.org_id,
            project_id=seed.other_project_id,
            document_id=foreign_doc.id,
            quote="其他项目私有引文，不得泄露",
        )
        flag = session.get(Flag, seed.hit_flag_id)
        assert flag is not None
        flag.evidence = [{"fact_id": str(own_fact.id)}, {"fact_id": str(foreign_fact.id)}]
        session.flush()

    with _client() as client:
        response = client.get(
            _flag_url(seed, f"/{seed.hit_flag_id}"), headers=_headers(_reviewer_token(seed))
        )

    assert response.status_code == 200, response.text
    evidence = response.json()["evidence"]
    assert len(evidence) == 1
    assert evidence[0]["fact_id"] == str(own_fact.id)
    assert evidence[0]["quote"]["text"] == "本项目内引用：张三担任董事"
    assert "其他项目私有引文，不得泄露" not in response.text


def test_analyst_member_reviewer_confirm_is_self_review_forbidden(seed: Seed) -> None:
    token = _token(seed, seed.dual_sub, ["analyst", "reviewer"])

    with _client() as client:
        flag_response = client.post(
            _flag_url(seed, f"/{seed.hit_flag_id}/reviews"),
            json={"decision": "confirm", "reason": "双重角色"},
            headers=_headers(token),
        )
        candidate_response = client.post(
            _candidate_url(seed, f"/{seed.candidate_id}/reviews"),
            json={"decision": "confirm", "reason": "双重角色"},
            headers=_headers(token),
        )

    _assert_problem(flag_response, 409, "SELF_REVIEW_FORBIDDEN")
    _assert_problem(candidate_response, 409, "SELF_REVIEW_FORBIDDEN")
    with session_scope(seed.org_id) as session:
        links = (
            session.execute(
                select(EntityLink).where(
                    EntityLink.candidate_id == seed.candidate_id, EntityLink.is_deleted == 0
                )
            )
            .scalars()
            .all()
        )
        assert links == []


def test_repeated_flag_confirm_appends_reviews(seed: Seed) -> None:
    token = _reviewer_token(seed)
    with _client() as client:
        first = client.post(
            _flag_url(seed, f"/{seed.hit_flag_id}/reviews"),
            json={"decision": "confirm", "reason": "第一次确认"},
            headers=_headers(token),
        )
        second = client.post(
            _flag_url(seed, f"/{seed.hit_flag_id}/reviews"),
            json={"decision": "confirm", "reason": "第二次确认"},
            headers=_headers(token),
        )

    assert first.status_code == 201, first.text
    assert second.status_code == 201, second.text
    with session_scope(seed.org_id) as session:
        reviews = (
            session.execute(
                select(Review).where(Review.target_type == "flag", Review.target_id == seed.hit_flag_id)
            )
            .scalars()
            .all()
        )
        assert len(reviews) == 2
        flag = session.get(Flag, seed.hit_flag_id)
        assert flag is not None
        assert flag.review_status == "confirmed"


@respx.mock
def test_candidate_rerun_failure_is_saved_and_retry_is_idempotent(seed: Seed) -> None:
    route = respx.post(_rerun_route(seed)).mock(
        side_effect=[
            httpx.Response(500),
            httpx.Response(200, json=_rerun_payload(created=1, retired=0)),
        ]
    )
    token = _reviewer_token(seed)

    with _client() as client:
        first = client.post(
            _candidate_url(seed, f"/{seed.candidate_id}/reviews"),
            json={"decision": "confirm", "reason": "确认"},
            headers=_headers(token),
        )

    _assert_problem(first, 502, "UPSTREAM_UNAVAILABLE")
    assert first.json()["detail"] == "决策已保存，请重试以同步核查提示"
    with session_scope(seed.org_id) as session:
        links = (
            session.execute(
                select(EntityLink).where(
                    EntityLink.candidate_id == seed.candidate_id, EntityLink.is_deleted == 0
                )
            )
            .scalars()
            .all()
        )
        assert len(links) == 1

    with _client() as client:
        retried = client.post(
            _candidate_url(seed, f"/{seed.candidate_id}/reviews"),
            json={"decision": "confirm", "reason": "重试同步核查提示"},
            headers=_headers(token),
        )

    assert retried.status_code == 201, retried.text
    assert retried.json()["flags_created"] == 1
    assert retried.json()["flags_retired"] == 0
    assert route.call_count == 2
    with session_scope(seed.org_id) as session:
        links = (
            session.execute(
                select(EntityLink).where(
                    EntityLink.candidate_id == seed.candidate_id, EntityLink.is_deleted == 0
                )
            )
            .scalars()
            .all()
        )
        assert len(links) == 1


@respx.mock
def test_dismiss_confirmed_candidate_reruns_rules(seed: Seed) -> None:
    route = respx.post(_rerun_route(seed)).mock(
        side_effect=[
            httpx.Response(200, json=_rerun_payload(created=2, retired=0)),
            httpx.Response(200, json=_rerun_payload(created=0, retired=2)),
        ]
    )
    token = _reviewer_token(seed)

    with _client() as client:
        confirmed = client.post(
            _candidate_url(seed, f"/{seed.candidate_id}/reviews"),
            json={"decision": "confirm", "reason": "先确认"},
            headers=_headers(token),
        )
        dismissed = client.post(
            _candidate_url(seed, f"/{seed.candidate_id}/reviews"),
            json={"decision": "dismiss", "reason": "复核后否定"},
            headers=_headers(token),
        )

    assert confirmed.status_code == 201, confirmed.text
    assert dismissed.status_code == 201, dismissed.text
    assert dismissed.json()["flags_retired"] == 2
    assert route.call_count == 2
    with session_scope(seed.org_id) as session:
        links = (
            session.execute(
                select(EntityLink).where(
                    EntityLink.candidate_id == seed.candidate_id, EntityLink.is_deleted == 0
                )
            )
            .scalars()
            .all()
        )
        assert links == []
