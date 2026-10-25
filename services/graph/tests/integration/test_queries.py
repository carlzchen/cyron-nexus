"""T18 AC2/AC4/AC5 + cycle and limit edge cases over the HTTP contract."""

from __future__ import annotations

import uuid

import pytest

from nexus_graph.service import types

pytestmark = pytest.mark.integration


def _body(project_id: uuid.UUID, sources: list[uuid.UUID], targets: list[uuid.UUID], **extra):
    payload = {
        "project_id": str(project_id),
        "sources": [str(value) for value in sources],
        "targets": [str(value) for value in targets],
        "max_hops": extra.pop("max_hops", 2),
    }
    payload.update(extra)
    return payload


def test_ac2_two_hop_path_preserves_real_edge_direction(seed) -> None:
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
    build = seed.build(org_id, project_id)
    assert build["neo4j_written"] is True

    response = seed.client(org_id).post("/internal/graph/paths", json=_body(project_id, [director], [issuer]))
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["backend"] == "neo4j"
    assert len(body["paths"]) == 1
    path = body["paths"][0]
    assert path["source"] == str(director)
    assert path["target"] == str(issuer)
    assert path["hops"] == 2
    steps = path["steps"]
    assert [(step["src"], step["dst"], step["rel_type"]) for step in steps] == [
        (str(director), str(shareholder), "DIRECTOR_OF"),
        (str(shareholder), str(issuer), "HOLDS"),
    ]
    assert steps[0]["src_ref"]["name"] == "董事丙"
    assert steps[1]["dst_ref"]["name"] == "发行人甲股份有限公司"


def test_ac4_entity_outside_project_subgraph_is_entity_not_found(seed) -> None:
    org_id = seed.org()
    issuer = seed.entity(org_id, "company", "发行人甲股份有限公司")
    outsider = seed.entity(org_id, "company", "隔壁项目有限公司")
    project_id = seed.project(org_id, issuer_id=issuer)
    document_id = seed.document(org_id, project_id)
    seed.fact(
        org_id,
        project_id,
        document_id,
        kind="shareholder",
        subject=issuer,
        object_=issuer,
        payload={
            "holder_name": "发行人甲股份有限公司",
            "holder_type": "company",
            "company_name": "发行人甲股份有限公司",
            "is_direct": True,
        },
    )
    seed.build(org_id, project_id)

    response = seed.client(org_id).post("/internal/graph/paths", json=_body(project_id, [outsider], [issuer]))
    assert response.status_code == 404
    assert response.json()["code"] == "ENTITY_NOT_FOUND"


def test_ac5_private_edge_of_another_org_is_invisible(seed) -> None:
    org_a = seed.org()
    org_b = seed.org()
    company_x = seed.entity(org_a, "company", "公开公司X")
    company_y = seed.entity(org_a, "company", "公开公司Y")

    project_a = seed.project(org_a, issuer_id=company_x)
    private_document = seed.document(org_a, project_a, public=False)
    seed.fact(
        org_a,
        project_a,
        private_document,
        kind="voting_proxy",
        subject=company_x,
        object_=company_y,
        public=False,
        payload={
            "principal_name": "公开公司X",
            "proxy_name": "公开公司Y",
            "basis_text": "私下签署的委托持股协议",
        },
    )
    build = seed.build(org_a, project_a)
    assert build["neo4j_written"] is True
    private_key = types.edge_key(org_a, company_x, company_y, "VOTING_PROXY")

    project_b = seed.project(org_b, issuer_id=company_x)
    client_b = seed.client(org_b)
    neighbors = client_b.post(
        "/internal/graph/neighbors",
        json={
            "project_id": str(project_b),
            "entity_ids": [str(company_x)],
            "include_weak": True,
        },
    )
    assert neighbors.status_code == 200, neighbors.text
    visible = neighbors.json()
    assert private_key not in {edge["edge_key"] for edge in visible["edges"]}
    assert str(company_y) not in {node["id"] for node in visible["nodes"]}

    edge = client_b.get(f"/internal/graph/edges/{private_key}", params={"project_id": str(project_b)})
    assert edge.status_code == 404
    assert edge.json()["code"] == "EDGE_NOT_FOUND"

    own = seed.client(org_a).post(
        "/internal/graph/neighbors",
        json={
            "project_id": str(project_a),
            "entity_ids": [str(company_x)],
            "include_weak": True,
        },
    )
    assert own.status_code == 200
    assert private_key in {edge["edge_key"] for edge in own.json()["edges"]}


def test_registry_derived_entity_is_queryable(seed) -> None:
    org_id = seed.org()
    issuer = seed.entity(org_id, "company", "发行人甲股份有限公司")
    registry_holder = seed.entity(org_id, "company", "登记股东R有限公司")
    project_id = seed.project(org_id, issuer_id=issuer)
    seed.registry_fact(
        org_id,
        issuer,
        fact_kind="shareholder",
        payload={
            "holders": [
                {
                    "holder_name": "登记股东R有限公司",
                    "holder_type": "company",
                    "ratio": {"value": "0.12"},
                }
            ]
        },
    )
    build = seed.build(org_id, project_id)
    assert build["neo4j_written"] is True
    registry_key = types.edge_key(None, registry_holder, issuer, "HOLDS")
    assert seed.edge_row(org_id, registry_key) is not None

    client = seed.client(org_id)
    graph = client.get(f"/internal/graph/projects/{project_id}/subgraph", params={"depth": 2})
    assert graph.status_code == 200, graph.text
    assert str(registry_holder) in {node["id"] for node in graph.json()["nodes"]}

    neighbors = client.post(
        "/internal/graph/neighbors",
        json={"project_id": str(project_id), "entity_ids": [str(registry_holder)]},
    )
    assert neighbors.status_code == 200, neighbors.text
    assert registry_key in {edge["edge_key"] for edge in neighbors.json()["edges"]}

    paths = client.post(
        "/internal/graph/paths",
        json=_body(project_id, [registry_holder], [issuer], max_hops=1),
    )
    assert paths.status_code == 200, paths.text
    assert paths.json()["paths"][0]["steps"][0]["edge_key"] == registry_key

    edge = client.get(f"/internal/graph/edges/{registry_key}", params={"project_id": str(project_id)})
    assert edge.status_code == 200, edge.text
    assert edge.json()["edge"]["rel_type"] == "HOLDS"


def test_cycles_terminate_and_limit_sets_truncated(seed) -> None:
    org_id = seed.org()
    issuer = seed.entity(org_id, "company", "发行人甲股份有限公司")
    cycled = seed.entity(org_id, "company", "环形股东乙有限公司")
    via_one = seed.entity(org_id, "company", "客户丙一")
    via_two = seed.entity(org_id, "company", "客户丙二")
    via_three = seed.entity(org_id, "company", "客户丙三")
    target = seed.entity(org_id, "company", "客户丁")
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
            payload={
                "principal_name": "甲",
                "proxy_name": "乙",
                "basis_text": "测试",
            },
        )

    # A <-> B cycle: a naive traversal would revisit these forever.
    proxy(issuer, cycled)
    proxy(cycled, issuer)
    for middle in (via_one, via_two, via_three):
        proxy(issuer, middle)
        proxy(middle, target)

    seed.build(org_id, project_id)
    client = seed.client(org_id)

    cycle = client.post(
        "/internal/graph/paths",
        json=_body(project_id, [issuer], [cycled], max_hops=3),
    )
    assert cycle.status_code == 200, cycle.text
    assert all(path["hops"] <= 3 for path in cycle.json()["paths"])

    limited = client.post(
        "/internal/graph/paths",
        json=_body(project_id, [issuer], [target], max_hops=2, limit=1),
    )
    assert limited.status_code == 200, limited.text
    body = limited.json()
    assert len(body["paths"]) == 1
    assert body["truncated"] is True
