"""T19 acceptance tests: GET /internal/rules/rulesets and POST /internal/rules/runs.

Fixture data: one project with a 30% shareholder, one issuer officer, one top customer, and a
graph linking the shareholder to the customer. The graph service is replaced by respx (see
``conftest.py``); facts, rule sets, flags and rule runs live in the shared Postgres container.
"""

from __future__ import annotations

import re
import uuid
from dataclasses import dataclass
from typing import Any

import httpx
import pytest
from fastapi.testclient import TestClient

from nexus_common.auth import PRINCIPAL_HEADER, SERVICE_TOKEN_HEADER, Principal, encode_principal_header

pytestmark = pytest.mark.integration

CN_IPO_RULE_IDS = [
    "CN-01",
    "CN-02",
    "CN-03",
    "CN-04",
    "CN-05",
    "CN-06",
    "CN-07",
    "CN-08",
    "CN-09",
    "CN-10",
    "CN-11",
]


# --------------------------------------------------------------------------- graph payloads


def _ref(entity_id: uuid.UUID, name: str, kind: str = "company") -> dict[str, Any]:
    return {"id": str(entity_id), "kind": kind, "name": name, "uscc": None}


def _node(entity_id: uuid.UUID, name: str, kind: str = "company") -> dict[str, Any]:
    return {
        "id": str(entity_id),
        "kind": kind,
        "name": name,
        "uscc": None,
        "is_issuer": False,
        "is_private": False,
    }


def _edge(
    src: uuid.UUID, dst: uuid.UUID, rel_type: str, props: dict[str, Any] | None = None
) -> dict[str, Any]:
    return {
        "edge_key": uuid.uuid4().hex * 2,
        "rel_type": rel_type,
        "src": str(src),
        "dst": str(dst),
        "strength": "strong",
        "provider": "document",
        "as_of": None,
        "props": props or {},
    }


def _step(
    src: uuid.UUID,
    dst: uuid.UUID,
    *,
    src_name: str,
    dst_name: str,
    rel_type: str = "HOLDS",
    props: dict[str, Any] | None = None,
    fact_ids: tuple[uuid.UUID, ...] = (),
) -> dict[str, Any]:
    return {
        "edge_key": uuid.uuid4().hex * 2,
        "rel_type": rel_type,
        "src": str(src),
        "dst": str(dst),
        "src_ref": _ref(src, src_name),
        "dst_ref": _ref(dst, dst_name),
        "provider": "document",
        "fact_ids": [str(fact_id) for fact_id in fact_ids],
        "props": props or {},
    }


def _found_path(source: uuid.UUID, target: uuid.UUID, steps: list[dict[str, Any]]) -> dict[str, Any]:
    return {"source": str(source), "target": str(target), "hops": len(steps), "steps": steps}


# --------------------------------------------------------------------------- test harness


@dataclass
class Api:
    """TestClient plus the internal-service headers for one org."""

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
        self, project_id: uuid.UUID, rule_ids: list[str] | None = None, *, code: str = "cn_ipo"
    ) -> httpx.Response:
        body: dict[str, Any] = {"project_id": str(project_id), "rule_set_code": code}
        if rule_ids is not None:
            body["rule_ids"] = rule_ids
        return self.client.post("/internal/rules/runs", json=body, headers=self.headers)

    def rulesets(self) -> httpx.Response:
        return self.client.get("/internal/rules/rulesets", headers=self.headers)


def _service_token() -> str:
    from nexus_common.config import get_settings

    return get_settings().service_token.get_secret_value()


@dataclass
class World:
    seed: Any  # conftest.Seed
    graph: Any  # conftest.GraphCalls
    api: Api
    org_id: uuid.UUID
    project_id: uuid.UUID
    issuer: uuid.UUID
    shareholder: uuid.UUID
    director: uuid.UUID
    customer: uuid.UUID
    shareholder_fact_id: uuid.UUID
    officer_fact_id: uuid.UUID
    customer_fact_id: uuid.UUID

    # -- graph responses -------------------------------------------------------------------
    def mock_hit(self) -> None:
        self.graph.down = False
        self.graph.backend = "neo4j"
        self.graph.neighbor_edges = [_edge(self.shareholder, self.customer, "HOLDS", {"ratio": "0.30"})]
        self.graph.nodes = [
            _node(self.shareholder, "股东乙有限公司"),
            _node(self.customer, "客户丁有限公司"),
        ]
        self.graph.paths = [
            _found_path(
                self.shareholder,
                self.customer,
                [
                    _step(
                        self.shareholder,
                        self.customer,
                        src_name="股东乙有限公司",
                        dst_name="客户丁有限公司",
                        props={"ratio": "0.30"},
                        fact_ids=(self.shareholder_fact_id,),
                    )
                ],
            )
        ]

    def mock_no_path(self) -> None:
        """The counterparty still has equity data, but no path reaches it any more."""
        self.graph.down = False
        self.graph.backend = "neo4j"
        self.graph.neighbor_edges = [_edge(self.shareholder, self.customer, "HOLDS", {"ratio": "0.30"})]
        self.graph.nodes = [
            _node(self.shareholder, "股东乙有限公司"),
            _node(self.customer, "客户丁有限公司"),
        ]
        self.graph.paths = []


@pytest.fixture
def world(seed: Any, graph: Any, client: TestClient) -> World:
    org_id = seed.org()
    issuer = seed.entity("发行人甲股份有限公司")
    shareholder = seed.entity("股东乙有限公司")
    director = seed.entity("董事丙", "person")
    customer = seed.entity("客户丁有限公司")
    project_id = seed.project(org_id, issuer)
    document_id = seed.document(org_id, project_id)
    extraction_run_id = seed.extraction_run(org_id, project_id, document_id)

    shareholder_fact_id = seed.fact(
        document_id=document_id,
        extraction_run_id=extraction_run_id,
        kind="shareholder",
        payload={
            "holder_name": "股东乙有限公司",
            "holder_type": "company",
            "company_name": "发行人甲股份有限公司",
            "ratio": {"value": "0.30", "raw_text": "30%"},
            "is_direct": True,
        },
        subject_entity_id=shareholder,
        object_entity_id=issuer,
    )
    officer_fact_id = seed.fact(
        document_id=document_id,
        extraction_run_id=extraction_run_id,
        kind="officer",
        payload={
            "person_name": "董事丙",
            "company_name": "发行人甲股份有限公司",
            "positions": ["director"],
            "position_text": "董事",
        },
        subject_entity_id=director,
        object_entity_id=issuer,
    )
    customer_fact_id = seed.fact(
        document_id=document_id,
        extraction_run_id=extraction_run_id,
        kind="top_customer",
        payload={
            "counterparty_name": "客户丁有限公司",
            "year": 2024,
            "amount": {"value": "12000000.00", "currency": "CNY", "unit_text": "万元"},
            "share": {"value": "0.20"},
            "is_natural_person": False,
        },
        subject_entity_id=issuer,
        object_entity_id=customer,
    )

    return World(
        seed=seed,
        graph=graph,
        api=Api(client=client, org_id=org_id),
        org_id=org_id,
        project_id=project_id,
        issuer=issuer,
        shareholder=shareholder,
        director=director,
        customer=customer,
        shareholder_fact_id=shareholder_fact_id,
        officer_fact_id=officer_fact_id,
        customer_fact_id=customer_fact_id,
    )


def _zero_counts(**overrides: int) -> dict[str, int]:
    counts = {"hit": 0, "data_insufficient": 0, "created": 0, "updated": 0, "retired": 0}
    counts.update(overrides)
    return counts


# --------------------------------------------------------------------------- AC1


def test_ac1_rule_hit_upserts_flag_and_writes_coverage(world: World) -> None:
    world.mock_hit()

    response = world.api.run(world.project_id, ["CN-01"])

    assert response.status_code == 200
    body = response.json()
    assert body["status"] == "succeeded"
    assert body["backend"] == "neo4j"
    assert body["degraded_level"] == 0
    assert body["counts"] == _zero_counts(hit=1, created=1)
    assert body["errors"] is None

    # coverage is returned and persisted on rule_runs.coverage
    assert len(body["coverage"]) == 1
    coverage = body["coverage"][0]
    assert coverage["rule_id"] == "CN-01"
    assert coverage["targets"] == 1
    assert coverage["targets_with_data"] == 1
    assert coverage["hits"] == 1
    assert coverage["data_insufficient"] == 0
    assert coverage["layers"]["document"] >= 1

    runs = world.seed.rule_runs(world.org_id, world.project_id)
    assert len(runs) == 1
    run = runs[0]
    assert str(run.id) == body["rule_run_id"]
    assert run.status == "succeeded"
    assert run.graph_backend == "neo4j"
    assert run.degraded_level == 0
    assert run.coverage == body["coverage"]
    assert run.finished_at is not None

    flags = world.seed.flags(world.org_id, world.project_id)
    assert len(flags) == 1
    flag = flags[0]
    assert flag.is_deleted == 0
    assert flag.rule_id == "CN-01"
    assert flag.rule_version == "1.1.0"
    assert flag.outcome == "hit"
    assert flag.review_status == "open"
    assert flag.severity == "high"
    assert flag.dedupe_key == f"CN-01:{world.shareholder}:{world.customer}"
    assert flag.subject_entity_id == world.shareholder
    assert flag.object_entity_id == world.customer
    assert flag.rule_run_id == run.id
    assert flag.sac_refs == ["5-12-14", "2-2-11-3", "2-3-7-3"]
    assert flag.missing_requirements == []
    assert flag.path
    assert flag.path[0]["rel_type"] == "HOLDS"
    assert flag.path[0]["src"] == str(world.shareholder)
    assert flag.path[0]["dst"] == str(world.customer)
    assert flag.evidence == [{"fact_id": str(world.shareholder_fact_id)}]


def test_ac1_second_hit_updates_the_same_flag(world: World) -> None:
    world.mock_hit()
    first = world.api.run(world.project_id, ["CN-01"]).json()
    assert first["counts"]["created"] == 1

    world.mock_hit()
    second = world.api.run(world.project_id, ["CN-01"]).json()

    assert second["counts"] == _zero_counts(hit=1, updated=1)
    flags = world.seed.flags(world.org_id, world.project_id)
    assert len(flags) == 1
    assert str(flags[0].rule_run_id) == second["rule_run_id"]
    assert flags[0].is_deleted == 0


# --------------------------------------------------------------------------- AC2


def test_ac2_open_flag_that_stops_hitting_is_soft_deleted(world: World) -> None:
    world.mock_hit()
    first = world.api.run(world.project_id, ["CN-01"]).json()
    assert first["counts"]["created"] == 1
    flag_id = world.seed.flags(world.org_id, world.project_id)[0].id

    world.mock_no_path()
    second = world.api.run(world.project_id, ["CN-01"]).json()

    assert second["status"] == "succeeded"
    assert second["counts"] == _zero_counts(retired=1)

    flags = world.seed.flags(world.org_id, world.project_id)
    assert len(flags) == 1
    assert flags[0].id == flag_id
    assert flags[0].is_deleted == 1


# --------------------------------------------------------------------------- AC3


def test_ac3_reviewed_flag_that_stops_hitting_is_kept_with_still_hit_false(world: World) -> None:
    world.mock_hit()
    first = world.api.run(world.project_id, ["CN-01"]).json()
    reviewed = world.seed.flags(world.org_id, world.project_id)[0]
    world.seed.set_review_status(world.org_id, reviewed.id, "confirmed")

    world.mock_no_path()
    second = world.api.run(world.project_id, ["CN-01"]).json()

    assert second["status"] == "succeeded"
    assert second["counts"] == _zero_counts(retired=1)

    flags = world.seed.flags(world.org_id, world.project_id)
    assert len(flags) == 1
    flag = flags[0]
    assert flag.id == reviewed.id
    assert flag.is_deleted == 0
    assert flag.review_status == "confirmed"
    # still_hit = (flags.rule_run_id == latest succeeded run). The reviewed flag keeps the run
    # that last found it, so the UI can label it "本次运行未再命中".
    assert str(flag.rule_run_id) == first["rule_run_id"]
    assert str(flag.rule_run_id) != second["rule_run_id"]


# --------------------------------------------------------------------------- AC4


def test_ac4_list_rulesets_returns_cn_ipo_1_1_0_with_eleven_rules(world: World) -> None:
    response = world.api.rulesets()

    assert response.status_code == 200
    rulesets = response.json()
    cn_ipo = [item for item in rulesets if item["code"] == "cn_ipo"]
    assert len(cn_ipo) == 1
    summary = cn_ipo[0]
    assert summary["version"] == "1.1.0"
    assert re.fullmatch(r"[0-9a-f]{64}", summary["sha256"])
    assert [rule["id"] for rule in summary["rules"]] == CN_IPO_RULE_IDS
    assert len(summary["rules"]) == 11
    for rule in summary["rules"]:
        assert rule["title"]
        assert rule["severity"] in {"high", "medium", "low", "info"}
        assert rule["sac_refs"]


def test_cn_ipo_1_1_0_full_run_has_no_unknown_executor(world: World) -> None:
    """AC8: the whole 1.1.0 rule set runs over HTTP; CN-05～07 do not abort the run."""
    world.mock_hit()

    response = world.api.run(world.project_id)

    assert response.status_code == 200
    body = response.json()
    assert body["status"] == "succeeded"
    assert body["errors"] is None
    assert [item["rule_id"] for item in body["coverage"]] == CN_IPO_RULE_IDS
    flags = world.seed.flags(world.org_id, world.project_id)
    insufficient = {flag.rule_id for flag in flags if flag.outcome == "data_insufficient"}
    assert {"CN-05", "CN-06"} <= insufficient


# --------------------------------------------------------------------------- edge cases


def test_edge_graph_unavailable_returns_failed_with_errors(world: World) -> None:
    world.graph.down = True

    response = world.api.run(world.project_id, ["CN-01"])

    assert response.status_code == 200
    body = response.json()
    assert body["status"] == "failed"
    assert body["counts"] == _zero_counts()
    assert body["coverage"] == []
    assert body["errors"]
    assert body["errors"][0]["rule_id"] == "CN-01"
    assert body["errors"][0]["message"]

    runs = world.seed.rule_runs(world.org_id, world.project_id)
    assert len(runs) == 1
    assert runs[0].status == "failed"
    assert str(runs[0].id) == body["rule_run_id"]
    assert runs[0].finished_at is not None
    assert world.seed.flags(world.org_id, world.project_id) == []


# --------------------------------------------------------------------------- request validation


def test_unknown_project_returns_project_not_found(world: World) -> None:
    response = world.api.run(uuid.uuid4(), ["CN-01"])

    assert response.status_code == 404
    assert response.json()["code"] == "PROJECT_NOT_FOUND"


def test_unknown_rule_id_returns_validation_error(world: World) -> None:
    response = world.api.run(world.project_id, ["CN-99"])

    assert response.status_code == 422
    assert response.json()["code"] == "VALIDATION_ERROR"
