"""KYB graph construction from registry holders, with scoped identities and gaps."""

import uuid
from typing import Any

import pytest
from sqlalchemy import select

from nexus_common.db import session_scope
from nexus_common.models import Entity, Project

pytestmark = pytest.mark.integration


def _kyb(seed: Any, org_id: uuid.UUID, issuer: uuid.UUID) -> uuid.UUID:
    project_id = seed.project(org_id, issuer_id=issuer)
    with session_scope(org_id) as session:
        project = session.get(Project, project_id)
        assert project is not None
        project.scenario = "kyb"
        project.exchange = None
        project.board = None
        project.issuer_key = f"kyb:{uuid.uuid4().hex}"
    return project_id


def _query(seed: Any, org_id: uuid.UUID, project_id: uuid.UUID, issuer: uuid.UUID) -> dict[str, Any]:
    with seed.client(org_id) as client:
        response = client.post(
            f"/internal/graph/projects/{project_id}/ubo", json={"root_entity_id": str(issuer)}
        )
    assert response.status_code == 200, response.text
    return response.json()


def test_public_registry_holder_is_scoped_and_unresolved_holder_marks_incomplete(seed: Any) -> None:
    org = seed.org()
    issuer = seed.entity(org, "company", "被核查企业")
    project_id = _kyb(seed, org, issuer)
    with session_scope(None) as session:
        other = Entity(
            kind="person",
            name="张三",
            person_scope_key="another-issuer",
            attrs={},
            created_by="test",
            updated_by="test",
        )
        session.add(other)
        session.flush()
        other_id = other.id
    seed.registry_fact(
        org,
        issuer,
        fact_kind="shareholder",
        provider="qcc_mcp",
        payload={
            "holders": [
                {"holder_name": "张三", "holder_type": "natural_person", "ratio": {"value": "0.60"}},
                {"holder_name": "无代码企业", "holder_type": "company", "ratio": {"value": "0.40"}},
            ]
        },
    )
    first = seed.build(org, project_id)
    second = seed.build(org, project_id)
    assert first["edges_upserted"] == 1
    assert second["edges_upserted"] == 1
    result = _query(seed, org, project_id, issuer)
    assert result["incomplete"] is True
    assert [owner["person_name"] for owner in result["owners"]] == ["张三"]
    assert result["owners"][0]["person_entity_id"] != str(other_id)
    with session_scope(org) as session:
        project = session.get(Project, project_id)
        assert project is not None
        scoped = session.scalars(
            select(Entity).where(Entity.name == "张三", Entity.person_scope_key == project.issuer_key)
        ).all()
        assert len(scoped) == 1
        assert scoped[0].org_id is None
        assert not session.scalars(select(Entity).where(Entity.name == "无代码企业")).all()


def test_kyb_refresh_does_not_return_obsolete_registry_owner(
    seed: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    org = seed.org()
    issuer = seed.entity(org, "company", "被核查企业")
    project_id = _kyb(seed, org, issuer)
    seed.registry_fact(
        org,
        issuer,
        fact_kind="shareholder",
        provider="qcc_mcp",
        payload={
            "holders": [
                {"holder_name": "旧股东", "holder_type": "natural_person", "ratio": {"value": "0.30"}},
            ]
        },
    )
    seed.build(org, project_id)
    assert [owner["person_name"] for owner in _query(seed, org, project_id, issuer)["owners"]] == ["旧股东"]
    with seed.client(org) as client:
        original = client.get(f"/internal/graph/projects/{project_id}/subgraph", params={"depth": 2})
        assert original.status_code == 200
        old_edge_key = original.json()["edges"][0]["edge_key"]
        old_holder = next(node["id"] for node in original.json()["nodes"] if node["name"] == "旧股东")
    seed.registry_fact(
        org,
        issuer,
        fact_kind="shareholder",
        provider="qcc_mcp",
        payload={
            "holders": [
                {"holder_name": "新股东", "holder_type": "natural_person", "ratio": {"value": "0.40"}},
            ]
        },
    )
    built = seed.build(org, project_id)
    assert built["edges_upserted"] == 1, built
    from nexus_graph.service.ubo_graph import _load_subgraph, _reconcile_kyb_registry

    nodes, edges, _ = _load_subgraph(org_id=org, root_id=issuer, max_hops=10, store=None)
    kept, gap = _reconcile_kyb_registry(org, project_id, nodes, edges)
    assert len(kept) == 1, (
        [(n.name, n.id) for n in nodes],
        [(e.edge_key, e.src, e.dst, e.provider, e.fact_ids) for e in edges],
        gap,
    )
    result = _query(seed, org, project_id, issuer)
    assert [owner["person_name"] for owner in result["owners"]] == ["新股东"]
    assert result["incomplete"] is True  # stale graph data was detected

    from nexus_graph.service import queries
    from nexus_graph.service.runtime import FALLBACK

    for use_fallback in (False, True):
        if use_fallback:
            monkeypatch.setattr(queries, "call_neo4j", lambda *args, **kwargs: FALLBACK)
        with seed.client(org) as client:
            graph = client.get(f"/internal/graph/projects/{project_id}/subgraph", params={"depth": 2})
            assert graph.status_code == 200, graph.text
            data = graph.json()
            names = {node["name"] for node in data["nodes"]}
            assert "新股东" in names
            assert "旧股东" not in names
            assert len(data["edges"]) == 1
            neighbor = client.post(
                "/internal/graph/neighbors", json={"project_id": str(project_id), "entity_ids": [str(issuer)]}
            )
            assert neighbor.status_code == 200, neighbor.text
            assert old_edge_key not in {edge["edge_key"] for edge in neighbor.json()["edges"]}
            detail = client.get(
                f"/internal/graph/edges/{old_edge_key}", params={"project_id": str(project_id)}
            )
            assert detail.status_code == 404

    # Keep the old person in the project via unrelated evidence: the old
    # ownership edge must still be rejected even though both endpoints are visible.
    document_id = seed.document(org, project_id)
    seed.fact(
        org,
        project_id,
        document_id,
        kind="officer",
        subject=uuid.UUID(old_holder),
        object_=issuer,
        payload={"person_name": "旧股东", "company_name": "被核查企业", "positions": ["director"]},
    )
    with seed.client(org) as client:
        paths = client.post(
            "/internal/graph/paths",
            json={
                "project_id": str(project_id),
                "sources": [old_holder],
                "targets": [str(issuer)],
                "max_hops": 2,
                "rel_types": ["HOLDS"],
            },
        )
        assert paths.status_code == 200, paths.text
        assert not paths.json()["paths"]
        detail = client.get(f"/internal/graph/edges/{old_edge_key}", params={"project_id": str(project_id)})
        assert detail.status_code == 404


def test_private_registry_person_is_not_published(seed: Any) -> None:
    org, other_org = seed.org(), seed.org()
    issuer = seed.entity(org, "company", "私有主体", public=False)
    project_id = _kyb(seed, org, issuer)
    seed.registry_fact(
        org,
        issuer,
        fact_kind="shareholder",
        provider="document",
        public=False,
        payload={
            "holders": [
                {"holder_name": "私有股东", "holder_type": "natural_person", "ratio": {"value": "0.50"}},
            ]
        },
    )
    seed.build(org, project_id)
    with session_scope(org) as session:
        person = session.scalars(select(Entity).where(Entity.name == "私有股东")).one()
        assert person.org_id == org
    with session_scope(None) as session:
        assert not session.scalars(select(Entity).where(Entity.name == "私有股东")).all()
    with session_scope(other_org) as session:
        assert not session.scalars(select(Entity).where(Entity.name == "私有股东")).all()


def test_kyb_graph_traverses_existing_second_layer_shareholders(seed: Any) -> None:
    org = seed.org()
    company_uscc = f"91110108{uuid.uuid4().int % 10**10:010d}"
    issuer = seed.entity(org, "company", "被核查企业")
    shareholder = seed.entity(org, "company", "中间控股企业", uscc=company_uscc)
    project_id = _kyb(seed, org, issuer)
    seed.registry_fact(
        org,
        issuer,
        fact_kind="shareholder",
        provider="qcc_mcp",
        payload={
            "holders": [
                {
                    "holder_name": "中间控股企业",
                    "holder_type": "company",
                    "holder_uscc": company_uscc,
                    "ratio": {"value": "0.60"},
                },
            ]
        },
    )
    seed.registry_fact(
        org,
        shareholder,
        fact_kind="shareholder",
        provider="qcc_mcp",
        payload={
            "holders": [
                {"holder_name": "二层自然人", "holder_type": "natural_person", "ratio": {"value": "0.50"}},
            ]
        },
    )
    built = seed.build(org, project_id)
    assert built["edges_upserted"] == 2
    result = _query(seed, org, project_id, issuer)
    assert [owner["person_name"] for owner in result["owners"]] == ["二层自然人"]
    assert float(result["owners"][0]["ratio"]) == pytest.approx(0.30)
    assert result["incomplete"] is True  # disclosed shares cover only part of each company


def test_top_free_float_holders_are_not_treated_as_complete_ownership(seed: Any) -> None:
    org = seed.org()
    issuer = seed.entity(org, "company", "上市公司")
    project_id = _kyb(seed, org, issuer)
    seed.registry_fact(
        org,
        issuer,
        fact_kind="shareholder",
        provider="akshare",
        payload={
            "holders": [
                {"holder_name": "流通股东", "holder_type": "natural_person", "ratio": {"value": "0.35"}}
            ]
        },
    )
    seed.build(org, project_id)
    result = _query(seed, org, project_id, issuer)
    assert [owner["person_name"] for owner in result["owners"]] == ["流通股东"]
    assert result["incomplete"] is True
