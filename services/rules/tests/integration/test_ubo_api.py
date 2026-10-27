"""T57 integration tests: POST /internal/rules/ubo and ``ubo_results`` persistence.

The graph service is replaced by respx (contract ``POST /internal/graph/projects/{id}/ubo``); facts
and rule sets live in the shared Postgres container. Every test uses its own org and project.
"""

from __future__ import annotations

import json
import re
import uuid
from dataclasses import dataclass, field
from decimal import Decimal
from typing import Any

import httpx
import psycopg
import pytest
import respx
from fastapi.testclient import TestClient
from sqlalchemy import select

from nexus_common.auth import PRINCIPAL_HEADER, SERVICE_TOKEN_HEADER, Principal, encode_principal_header
from nexus_common.config import get_settings
from nexus_common.db import session_scope
from nexus_common.models import UboResult

pytestmark = pytest.mark.integration


# --------------------------------------------------------------------------- API helpers


def _service_token() -> str:
    return get_settings().service_token.get_secret_value()


@dataclass
class Api:
    client: TestClient
    org_id: uuid.UUID

    @property
    def headers(self) -> dict[str, str]:
        principal = Principal(
            user_id=None,
            org_id=self.org_id,
            org_code="test-org",
            roles=frozenset(),
            group_codes=frozenset(),
            actor="svc:test",
        )
        return {
            SERVICE_TOKEN_HEADER: _service_token(),
            PRINCIPAL_HEADER: encode_principal_header(principal),
        }

    def run(
        self,
        project_id: uuid.UUID,
        *,
        entity_id: uuid.UUID | None = None,
        rule_ids: list[str] | None = None,
        persist: bool | None = None,
    ) -> httpx.Response:
        body: dict[str, Any] = {"project_id": str(project_id)}
        if entity_id is not None:
            body["entity_id"] = str(entity_id)
        if rule_ids is not None:
            body["rule_ids"] = rule_ids
        if persist is not None:
            body["persist"] = persist
        return self.client.post("/internal/rules/ubo", json=body, headers=self.headers)


def _dsn(url: str) -> str:
    return url.replace("postgresql+psycopg://", "postgresql://")


# --------------------------------------------------------------------------- graph stub


@dataclass
class UboGraph:
    """Mutable respx stub for the graph service's UBO endpoint."""

    router: respx.MockRouter
    owners: list[dict[str, Any]] = field(default_factory=list)
    incomplete: bool = False
    cycles_truncated: bool = False
    layers: dict[str, int] = field(default_factory=lambda: {"document": 1})
    backend: str | None = None
    down: bool = False
    requests: list[dict[str, Any]] = field(default_factory=list)

    def __post_init__(self) -> None:
        base = get_settings().graph_url.rstrip("/")
        self.router.post(url__regex=rf"{re.escape(base)}/internal/graph/projects/[0-9a-fA-F-]+/ubo").mock(
            side_effect=self._on_ubo
        )

    def _on_ubo(self, request: httpx.Request) -> Any:
        if self.down:
            raise httpx.ConnectError("graph service unavailable")
        body = json.loads(request.content)
        self.requests.append(body)
        payload: dict[str, Any] = {
            "root_entity_id": body["root_entity_id"],
            "owners": self.owners,
            "incomplete": self.incomplete,
            "cycles_truncated": self.cycles_truncated,
            "layers": self.layers,
        }
        if self.backend is not None:
            # Optional in the graph response today; HttpUboGraphPort reads it when present.
            payload["backend"] = self.backend
        return httpx.Response(200, json=payload)


def _owner(
    person: uuid.UUID | None,
    name: str,
    ratio: str,
    *,
    edge_key: str | None = None,
    incomplete: bool = False,
) -> dict[str, Any]:
    path: list[dict[str, Any]] = []
    if edge_key is not None:
        path.append({"edge_key": edge_key, "rel_type": "HOLDS", "ratio": ratio})
    return {
        "person_entity_id": str(person) if person is not None else None,
        "person_name": name,
        "ratio": ratio,
        "path": path,
        "incomplete": incomplete,
    }


@pytest.fixture
def ubo_graph() -> Any:
    with respx.mock(assert_all_called=False) as router:
        yield UboGraph(router=router)


# --------------------------------------------------------------------------- world


@dataclass
class World:
    seed: Any
    api: Api
    org_id: uuid.UUID
    project_id: uuid.UUID
    issuer: uuid.UUID
    person_a: uuid.UUID
    person_b: uuid.UUID
    person_c: uuid.UUID
    officer: uuid.UUID
    document_id: uuid.UUID
    extraction_run_id: uuid.UUID

    def add_control_arrangement(
        self,
        person: uuid.UUID,
        *,
        control_type: str = "voting_proxy",
        name: str = "受托表决人丙",
        ratio: str = "0.10",
    ) -> uuid.UUID:
        return self.seed.fact(
            document_id=self.document_id,
            extraction_run_id=self.extraction_run_id,
            kind="control_arrangement",
            payload={
                "controller_name": name,
                "company_name": "发行人甲",
                "control_type": control_type,
                "ratio": {"value": ratio},
                "basis_text": "表决权委托",
            },
            subject_entity_id=self.issuer,
            object_entity_id=person,
        )

    def ubo_rows(self) -> list[UboResult]:
        with session_scope(self.org_id) as session:
            stmt = (
                select(UboResult)
                .where(UboResult.project_id == self.project_id)
                .order_by(UboResult.ratio.desc(), UboResult.person_name)
            )
            return list(session.execute(stmt).scalars().all())


def _to_kyb(seed: Any, org_id: uuid.UUID, project_id: uuid.UUID) -> None:
    """The shared seeder creates cn_ipo projects; flip this one to KYB (exchange must be NULL)."""
    with psycopg.connect(_dsn(seed.pg_urls["owner"])) as connection:
        connection.execute("SELECT set_config('app.org_id', %s, true)", (str(org_id),))
        connection.execute(
            "UPDATE projects SET scenario = 'kyb', exchange = NULL WHERE id = %s",
            (project_id,),
        )
        connection.commit()


@pytest.fixture
def world(seed: Any, ubo_graph: UboGraph, client: TestClient) -> World:
    org_id = seed.org()
    issuer = seed.entity("发行人甲股份有限公司")
    person_a = seed.entity("甲", "person")
    person_b = seed.entity("乙", "person")
    person_c = seed.entity("丙", "person")
    officer = seed.entity("高管甲", "person")
    project_id = seed.project(org_id, issuer)
    _to_kyb(seed, org_id, project_id)
    document_id = seed.document(org_id, project_id)
    extraction_run_id = seed.extraction_run(org_id, project_id, document_id)
    seed.fact(
        document_id=document_id,
        extraction_run_id=extraction_run_id,
        kind="officer",
        payload={
            "person_name": "高管甲",
            "company_name": "发行人甲股份有限公司",
            "positions": ["ceo"],
            "position_text": "首席执行官",
        },
        subject_entity_id=officer,
        object_entity_id=issuer,
    )
    return World(
        seed=seed,
        api=Api(client=client, org_id=org_id),
        org_id=org_id,
        project_id=project_id,
        issuer=issuer,
        person_a=person_a,
        person_b=person_b,
        person_c=person_c,
        officer=officer,
        document_id=document_id,
        extraction_run_id=extraction_run_id,
    )


# --------------------------------------------------------------------------- AC1


def test_ac1_returns_only_owners_at_25_percent_and_persists_them(world: World, ubo_graph: UboGraph) -> None:
    ubo_graph.owners = [
        _owner(world.person_a, "甲", "0.26", edge_key="a" * 64),
        _owner(world.person_b, "乙", "0.10", edge_key="b" * 64),
        _owner(world.person_b, "乙", "0.15", edge_key="c" * 64),
        _owner(world.person_c, "丙", "0.05", edge_key="d" * 64),
    ]

    response = world.api.run(world.project_id)

    assert response.status_code == 200
    body = response.json()
    assert body["entity_id"] == str(world.issuer)
    assert body["incomplete"] is False
    assert body["cycles_truncated"] is False
    assert body["degraded_level"] == 0
    assert [(item["person_entity_id"], item["ratio"]) for item in body["owners"]] == [
        (str(world.person_a), "0.26"),
        (str(world.person_b), "0.25"),
    ]
    assert {item["control_type"] for item in body["owners"]} == {"equity_25"}

    rows = world.ubo_rows()
    assert [(row.person_entity_id, row.control_type) for row in rows] == [
        (world.person_a, "equity_25"),
        (world.person_b, "equity_25"),
    ]
    assert [row.ratio for row in rows] == [Decimal("0.260000"), Decimal("0.250000")]

    runs = world.seed.rule_runs(world.org_id, world.project_id)
    assert len(runs) == 1
    assert str(runs[0].id) == body["rule_run_id"]
    assert runs[0].status == "succeeded"
    assert runs[0].coverage
    assert runs[0].coverage[0]["layers"] == {"document": 1}
    assert all(str(row.rule_run_id) == body["rule_run_id"] for row in rows)


def test_ac1_persist_false_computes_without_writing_rows(world: World, ubo_graph: UboGraph) -> None:
    ubo_graph.owners = [_owner(world.person_a, "甲", "0.26", edge_key="a" * 64)]

    response = world.api.run(world.project_id, persist=False)

    assert response.status_code == 200
    assert response.json()["owners"]
    assert world.ubo_rows() == []


# --------------------------------------------------------------------------- AC2


def test_ac2_control_arrangement_hits_even_below_the_threshold(world: World, ubo_graph: UboGraph) -> None:
    world.add_control_arrangement(world.person_c, control_type="voting_proxy")
    ubo_graph.owners = [_owner(world.person_c, "丙", "0.10", edge_key="c" * 64)]

    response = world.api.run(world.project_id)

    assert response.status_code == 200
    body = response.json()
    assert [(item["person_entity_id"], item["control_type"]) for item in body["owners"]] == [
        (str(world.person_c), "voting_proxy")
    ]

    rows = world.ubo_rows()
    assert len(rows) == 1
    assert rows[0].control_type == "voting_proxy"
    assert rows[0].person_name == "受托表决人丙"


# --------------------------------------------------------------------------- AC3


def test_ac3_missing_chain_falls_back_to_senior_management(world: World, ubo_graph: UboGraph) -> None:
    ubo_graph.owners = []
    ubo_graph.incomplete = True

    response = world.api.run(world.project_id)

    assert response.status_code == 200
    body = response.json()
    assert body["incomplete"] is True
    assert [(item["person_entity_id"], item["control_type"]) for item in body["owners"]] == [
        (str(world.officer), "senior_management_fallback")
    ]

    rows = world.ubo_rows()
    assert len(rows) == 1
    assert rows[0].control_type == "senior_management_fallback"
    assert rows[0].incomplete is True
    assert "待客户提供" in (rows[0].missing_note or "")


# --------------------------------------------------------------------------- AC4


def test_ac4_cycle_is_truncated_and_flagged_without_duplicate_rows(world: World, ubo_graph: UboGraph) -> None:
    ubo_graph.owners = [_owner(world.person_a, "甲", "0.30", edge_key="a" * 64)]
    ubo_graph.cycles_truncated = True

    response = world.api.run(world.project_id)

    assert response.status_code == 200
    body = response.json()
    assert body["cycles_truncated"] is True
    assert len(body["owners"]) == 1
    assert body["owners"][0]["ratio"] == "0.3"

    rows = world.ubo_rows()
    assert len(rows) == 1
    assert rows[0].ratio == Decimal("0.300000")


# --------------------------------------------------------------------------- AC5


def test_ac5_second_run_upserts_rows_and_adds_a_new_rule_run(world: World, ubo_graph: UboGraph) -> None:
    ubo_graph.owners = [_owner(world.person_a, "甲", "0.26", edge_key="a" * 64)]

    first = world.api.run(world.project_id)
    assert first.status_code == 200
    first_body = first.json()
    first_rows = world.ubo_rows()
    assert len(first_rows) == 1

    ubo_graph.owners = [_owner(world.person_a, "甲", "0.28", edge_key="a" * 64)]
    second = world.api.run(world.project_id)
    assert second.status_code == 200
    second_body = second.json()

    rows = world.ubo_rows()
    assert len(rows) == 1
    assert rows[0].id == first_rows[0].id
    assert rows[0].ratio == Decimal("0.280000")
    assert str(rows[0].rule_run_id) == second_body["rule_run_id"]
    assert first_body["rule_run_id"] != second_body["rule_run_id"]

    runs = world.seed.rule_runs(world.org_id, world.project_id)
    assert len(runs) == 2
    assert {run.status for run in runs} == {"succeeded"}


# --------------------------------------------------------------------------- edge cases


def test_edge_pg_snapshot_returns_degraded_level_3_and_uses_two_hops(
    world: World, ubo_graph: UboGraph
) -> None:
    ubo_graph.owners = [_owner(world.person_a, "甲", "0.26", edge_key="a" * 64)]
    ubo_graph.backend = "pg_snapshot"

    response = world.api.run(world.project_id)

    assert response.status_code == 200
    body = response.json()
    assert body["degraded_level"] == 3
    assert ubo_graph.requests
    # The first call discovers the backend; the engine then re-runs with the L3 hop cap.
    assert ubo_graph.requests[-1]["max_hops"] == 2
    runs = world.seed.rule_runs(world.org_id, world.project_id)
    assert runs[0].degraded_level == 3
    assert runs[0].graph_backend == "pg_snapshot"


def test_edge_non_kyb_project_returns_422(seed: Any, client: TestClient) -> None:
    org_id = seed.org()
    issuer = seed.entity("非 KYB 发行人有限公司")
    project_id = seed.project(org_id, issuer)
    api = Api(client=client, org_id=org_id)

    response = api.run(project_id)

    assert response.status_code == 422
    assert response.json()["code"] == "VALIDATION_ERROR"


def test_unknown_project_returns_project_not_found(world: World) -> None:
    response = world.api.run(uuid.uuid4())

    assert response.status_code == 404
    assert response.json()["code"] == "PROJECT_NOT_FOUND"


def test_unknown_rule_id_returns_validation_error(world: World) -> None:
    response = world.api.run(world.project_id, rule_ids=["KYB-99"])

    assert response.status_code == 422
    assert response.json()["code"] == "VALIDATION_ERROR"


def test_concurrent_ubo_older_result_cannot_overwrite_newer(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event, Lock

    from nexus_common.context import task_context
    from nexus_common.errors import NexusError
    from nexus_common.models import Project, RuleRun
    from nexus_contracts.generated.internal import UboGraphResult, UboRunRequest
    from nexus_rules.routers import ubo as ubo_router

    entered, release = Event(), Event()
    counter_lock = Lock()
    calls = 0

    def graph(self: Any, query: Any) -> UboGraphResult:
        nonlocal calls
        with counter_lock:
            calls += 1
            index = calls
        if index == 1:
            entered.set()
            assert release.wait(timeout=15)
        person = world.person_a if index == 1 else world.person_b
        return UboGraphResult.model_validate(
            {
                "root_entity_id": str(world.issuer),
                "owners": [_owner(person, "旧结果" if index == 1 else "新结果", "0.30")],
                "incomplete": index == 2,
                "cycles_truncated": False,
                "layers": {"document": 1},
            }
        )

    monkeypatch.setattr(ubo_router.HttpUboGraphPort, "compute_ubo", graph)
    principal = Principal(
        user_id=None,
        org_id=world.org_id,
        org_code="test",
        roles=frozenset(),
        group_codes=frozenset(),
        actor="svc:test",
    )

    def run() -> Any:
        with task_context(world.org_id, "svc:test"):
            return ubo_router.compute_ubo(UboRunRequest(project_id=world.project_id, persist=True), principal)

    with ThreadPoolExecutor(max_workers=2) as pool:
        older = pool.submit(run)
        assert entered.wait(timeout=15)
        newer = pool.submit(run).result(timeout=15)
        release.set()
        with pytest.raises(NexusError) as exc:
            older.result(timeout=15)
    assert exc.value.code == "RULES_RERUNNING"
    assert newer.incomplete is True
    with session_scope(world.org_id) as session:
        project = session.get(Project, world.project_id)
        assert project is not None
        assert project.ubo_revision == 2
        runs = list(
            session.scalars(
                select(RuleRun)
                .where(RuleRun.project_id == world.project_id, RuleRun.ubo_revision.is_not(None))
                .order_by(RuleRun.ubo_revision)
            ).all()
        )
        assert [run.status for run in runs] == ["failed", "succeeded"]
        assert runs[1].ubo_incomplete is True
        assert runs[1].ubo_layers == {"document": 1}
    rows = world.ubo_rows()
    assert len(rows) == 1
    assert rows[0].person_entity_id == world.person_b
    assert rows[0].person_name == "新结果"


def test_ubo_incomplete_empty_result_persists_run_level_status(world: World, ubo_graph: UboGraph) -> None:
    from nexus_common.models import RuleRun

    ubo_graph.owners = []
    ubo_graph.incomplete = True
    # The seeded document facts are public; mutate them only in the platform session.
    with session_scope(None) as session:
        from nexus_common.models import Fact

        facts = session.scalars(select(Fact).where(Fact.document_id == world.document_id)).all()
        for fact in facts:
            fact.is_deleted = 1
    response = world.api.run(world.project_id)
    assert response.status_code == 200
    assert response.json()["incomplete"] is True
    assert world.ubo_rows() == []
    with session_scope(world.org_id) as session:
        run = session.get(RuleRun, uuid.UUID(response.json()["rule_run_id"]))
        assert run is not None
        assert run.ubo_incomplete is True
        assert run.ubo_entity_id == world.issuer
        assert run.ubo_revision == 1
        assert run.finished_at is not None
