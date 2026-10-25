"""T18 AC1: graph.build_project is idempotent for the same fact set."""

from __future__ import annotations

import pytest
from neo4j import GraphDatabase

from nexus_graph.service import types

pytestmark = pytest.mark.integration


def test_ac1_build_project_twice_keeps_node_and_edge_counts(seed, neo4j_conf: dict[str, str]) -> None:
    org_id = seed.org()
    issuer = seed.entity(org_id, "company", "发行人甲股份有限公司")
    holder = seed.entity(org_id, "company", "控股股东乙有限公司")
    director = seed.entity(org_id, "person", "张伟")
    customer = seed.entity(org_id, "company", "大客户丙有限公司")
    project_id = seed.project(org_id, issuer_id=issuer)
    document_id = seed.document(org_id, project_id)

    seed.fact(
        org_id,
        project_id,
        document_id,
        kind="shareholder",
        subject=holder,
        object_=issuer,
        payload={
            "holder_name": "控股股东乙有限公司",
            "holder_type": "company",
            "company_name": "发行人甲股份有限公司",
            "is_direct": True,
            "ratio": {"value": "0.35"},
            "as_of": "2024-12-31",
        },
    )
    seed.fact(
        org_id,
        project_id,
        document_id,
        kind="officer",
        subject=director,
        object_=issuer,
        payload={
            "person_name": "张伟",
            "company_name": "发行人甲股份有限公司",
            "positions": ["director"],
            "position_text": "董事",
        },
    )
    seed.fact(
        org_id,
        project_id,
        document_id,
        kind="top_customer",
        subject=customer,
        payload={
            "counterparty_name": "大客户丙有限公司",
            "year": 2024,
            "amount": {"value": "10000000.00", "currency": "CNY", "unit_text": "元"},
            "is_natural_person": False,
        },
    )

    first = seed.build(org_id, project_id)
    second = seed.build(org_id, project_id)

    assert first["neo4j_written"] is True, first
    assert first["edges_upserted"] == 3
    assert first["nodes_upserted"] == 4
    assert second["edges_upserted"] == 3
    assert second["nodes_upserted"] == 4
    assert second["edges_retired"] == 0
    assert second["pg_written"] is True

    rows = seed.edges(org_id, project_id)
    assert len(rows) == 3
    assert len({row.edge_key for row in rows}) == 3
    assert {(row.src_entity_id, row.dst_entity_id, row.rel_type) for row in rows} == {
        (holder, issuer, "HOLDS"),
        (director, issuer, "DIRECTOR_OF"),
        (issuer, customer, "CUSTOMER_OF"),
    }

    node_ids = [str(value) for value in (issuer, holder, director, customer)]
    edge_keys = [row.edge_key for row in rows]
    driver = GraphDatabase.driver(neo4j_conf["uri"], auth=(neo4j_conf["user"], neo4j_conf["password"]))
    try:
        with driver.session() as session:
            node_count = session.run(
                "MATCH (n) WHERE n.id IN $ids RETURN count(n) AS c", ids=node_ids
            ).single()["c"]
            edge_count = session.run(
                "MATCH ()-[r:REL]->() WHERE r.edge_key IN $keys RETURN count(r) AS c",
                keys=edge_keys,
            ).single()["c"]
    finally:
        driver.close()

    assert node_count == 4
    assert edge_count == 3


def test_retired_edge_is_deleted_from_neo4j(seed, neo4j_conf: dict[str, str]) -> None:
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
    officer_fact = seed.fact(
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
    seed.build(org_id, project_id)
    retired_key = types.edge_key(None, director, shareholder, "DIRECTOR_OF")
    assert seed.edge_row(org_id, retired_key) is not None

    seed.delete_fact(org_id, officer_fact)
    rebuilt = seed.build(org_id, project_id)
    assert rebuilt["edges_retired"] == 1
    assert rebuilt["neo4j_written"] is True
    assert seed.edge_row(org_id, retired_key) is None

    driver = GraphDatabase.driver(neo4j_conf["uri"], auth=(neo4j_conf["user"], neo4j_conf["password"]))
    try:
        with driver.session() as session:
            count = session.run(
                "MATCH ()-[r:REL {edge_key: $key}]-() RETURN count(r) AS c",
                key=retired_key,
            ).single()["c"]
    finally:
        driver.close()
    assert count == 0

    # The Neo4j-backed path/subgraph endpoints must not serve the retired relationship.
    client = seed.client(org_id)
    paths = client.post(
        "/internal/graph/paths",
        json={
            "project_id": str(project_id),
            "sources": [str(issuer)],
            "targets": [str(shareholder)],
            "max_hops": 2,
        },
    )
    assert paths.status_code == 200, paths.text
    returned_keys = {step["edge_key"] for path in paths.json()["paths"] for step in path["steps"]}
    assert retired_key not in returned_keys

    graph = client.get(f"/internal/graph/projects/{project_id}/subgraph", params={"depth": 3})
    assert graph.status_code == 200, graph.text
    assert retired_key not in {edge["edge_key"] for edge in graph.json()["edges"]}


def test_same_edge_from_two_documents_keeps_all_fact_ids(seed) -> None:
    org_id = seed.org()
    issuer = seed.entity(org_id, "company", "发行人甲股份有限公司")
    holder = seed.entity(org_id, "company", "股东乙有限公司")
    project_id = seed.project(org_id, issuer_id=issuer)
    document_one = seed.document(org_id, project_id)
    document_two = seed.document(org_id, project_id)
    fact_one = seed.fact(
        org_id,
        project_id,
        document_one,
        kind="shareholder",
        subject=holder,
        object_=issuer,
        payload={
            "holder_name": "股东乙有限公司",
            "holder_type": "company",
            "company_name": "发行人甲股份有限公司",
            "is_direct": True,
        },
    )
    fact_two = seed.fact(
        org_id,
        project_id,
        document_two,
        kind="shareholder",
        subject=holder,
        object_=issuer,
        payload={
            "holder_name": "股东乙有限公司",
            "holder_type": "company",
            "company_name": "发行人甲股份有限公司",
            "is_direct": True,
        },
    )
    key = types.edge_key(None, holder, issuer, "HOLDS")
    seed.edge(
        org_id,
        src=holder,
        dst=issuer,
        rel_type="HOLDS",
        fact_ids=[fact_one],
    )
    seed.edge(
        org_id,
        src=holder,
        dst=issuer,
        rel_type="HOLDS",
        fact_ids=[fact_two],
    )

    row = seed.edge_row(org_id, key)
    assert row is not None
    assert set(row.fact_ids) == {fact_one, fact_two}
