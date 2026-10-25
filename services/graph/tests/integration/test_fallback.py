"""T18 AC3: Neo4j circuit open -> PG snapshot; node cap edge case."""

from __future__ import annotations

import uuid

import pybreaker
import pytest

from nexus_graph.service import runtime

pytestmark = pytest.mark.integration


def _open_breaker() -> pybreaker.CircuitBreaker:
    raise pybreaker.CircuitBreakerError("neo4j is open")


def test_ac3_paths_use_pg_snapshot_and_report_truncated(seed, monkeypatch: pytest.MonkeyPatch) -> None:
    org_id = seed.org()
    issuer = seed.entity(org_id, "company", "发行人甲股份有限公司")
    shareholder = seed.entity(org_id, "company", "股东乙有限公司")
    director = seed.entity(org_id, "person", "董事丙")
    project_id = seed.project(org_id, issuer_id=issuer)
    document_id = seed.document(org_id, project_id)
    seed.fact(
        org_id,
        project_id,
        document_id,
        kind="shareholder",
        subject=shareholder,
        object_=issuer,
        payload={
            "holder_name": "股东乙有限公司",
            "holder_type": "company",
            "company_name": "发行人甲股份有限公司",
            "is_direct": True,
            "ratio": {"value": "0.35"},
        },
    )
    seed.fact(
        org_id,
        project_id,
        document_id,
        kind="officer",
        subject=director,
        object_=shareholder,
        payload={
            "person_name": "董事丙",
            "company_name": "股东乙有限公司",
            "positions": ["director"],
            "position_text": "董事",
        },
    )
    monkeypatch.setattr(runtime, "_breaker_for_neo4j", _open_breaker)

    build = seed.build(org_id, project_id)
    assert build["pg_written"] is True
    assert build["neo4j_written"] is False
    assert build["degraded_level"] == 3

    response = seed.client(org_id).post(
        "/internal/graph/paths",
        json={
            "project_id": str(project_id),
            "sources": [str(director)],
            "targets": [str(issuer)],
            "max_hops": 3,
        },
    )
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["backend"] == "pg_snapshot"
    assert body["truncated"] is True
    assert body["paths"]
    assert body["paths"][0]["hops"] == 2


def test_subgraph_over_500_nodes_is_truncated(seed, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(runtime, "_breaker_for_neo4j", _open_breaker)
    org_id = seed.org()
    issuer = seed.entity(org_id, "company", "发行人甲股份有限公司")
    project_id = seed.project(org_id, issuer_id=issuer)
    leaves = seed.entities(org_id, "company", 500, prefix="子公司")
    seed.star(org_id, center=issuer, leaves=leaves)

    response = seed.client(org_id).get(
        f"/internal/graph/projects/{project_id}/subgraph",
        params={"depth": 1, "include_weak": "true"},
    )
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["backend"] == "pg_snapshot"
    assert body["truncated"] is True
    assert len(body["nodes"]) == 500
    assert {node["id"] for node in body["nodes"]} >= {str(issuer)}


def test_excluded_intermediates_are_filtered_before_limit(seed, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(runtime, "_breaker_for_neo4j", _open_breaker)
    org_id = seed.org()
    issuer = seed.entity(org_id, "company", "发行人甲股份有限公司")
    valid_middle = seed.entity(org_id, "company", "合法中间公司")
    excluded = [seed.entity(org_id, "company", f"排除中间公司{i}") for i in range(5)]
    target = seed.entity(org_id, "company", "目标公司")
    project_id = seed.project(org_id, issuer_id=issuer)
    document_id = seed.document(org_id, project_id)

    def proxy(subject: uuid.UUID, object_: uuid.UUID) -> None:
        seed.fact(
            org_id,
            project_id,
            document_id,
            kind="voting_proxy",
            subject=subject,
            object_=object_,
            payload={"principal_name": "甲", "proxy_name": "乙", "basis_text": "测试"},
        )

    proxy(issuer, valid_middle)
    proxy(valid_middle, target)
    for middle in excluded:
        proxy(issuer, middle)
        proxy(middle, target)
    seed.build(org_id, project_id)

    body = {
        "project_id": str(project_id),
        "sources": [str(issuer)],
        "targets": [str(target)],
        "max_hops": 2,
        "exclude_entities": [str(value) for value in excluded],
        "limit": 1,
    }
    response = seed.client(org_id).post("/internal/graph/paths", json=body)
    assert response.status_code == 200, response.text
    paths = response.json()["paths"]
    assert len(paths) == 1
    steps = paths[0]["steps"]
    assert [step["dst"] for step in steps] == [str(valid_middle), str(target)]
    assert all(step["src"] != str(value) for step in steps for value in excluded)


def test_limit_truncation_in_fallback(seed, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(runtime, "_breaker_for_neo4j", _open_breaker)
    org_id = seed.org()
    issuer = seed.entity(org_id, "company", "发行人甲股份有限公司")
    middles = [seed.entity(org_id, "company", f"中间公司{i}") for i in range(3)]
    target = seed.entity(org_id, "company", "目标公司")
    project_id = seed.project(org_id, issuer_id=issuer)
    document_id = seed.document(org_id, project_id)
    for middle in middles:
        for subject, object_ in ((issuer, middle), (middle, target)):
            seed.fact(
                org_id,
                project_id,
                document_id,
                kind="voting_proxy",
                subject=subject,
                object_=object_,
                payload={
                    "principal_name": "甲",
                    "proxy_name": "乙",
                    "basis_text": "测试",
                },
            )
    seed.build(org_id, project_id)
    response = seed.client(org_id).post(
        "/internal/graph/paths",
        json={
            "project_id": str(project_id),
            "sources": [str(issuer)],
            "targets": [str(target)],
            "max_hops": 2,
            "limit": 1,
        },
    )
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["backend"] == "pg_snapshot"
    assert len(body["paths"]) == 1
    assert body["truncated"] is True
