"""T51 AC1/AC2/AC5 + cross-issuer edge cases (weak edges, root issuer, hop bounds)."""

from __future__ import annotations

import uuid
from collections import defaultdict, deque

from fastapi import FastAPI
from fastapi.testclient import TestClient

from nexus_common.auth import Principal, internal_principal
from nexus_common.errors import NexusError
from nexus_contracts.generated.internal import CrossIssuerQuery
from nexus_graph.app import create_app
from nexus_graph.routers import entities
from nexus_graph.service.cross_issuer import IssuerProject, find_issuers
from nexus_graph.service.types import Edge, Node


class FakeStore:
    """In-memory ``GraphStore``: undirected BFS with the same visibility rules as Neo4j/PG."""

    backend = "neo4j"

    def __init__(self, nodes: list[Node], edges: list[Edge], *, backend: str = "neo4j") -> None:
        self.nodes = {node.id: node for node in nodes}
        self.edges = list(edges)
        self.backend = backend
        self.seen_orgs: list[uuid.UUID] = []

    def _adjacency(self, org_id: uuid.UUID, include_weak: bool) -> dict[uuid.UUID, list[Edge]]:
        adjacency: dict[uuid.UUID, list[Edge]] = defaultdict(list)
        for edge in self.edges:
            if edge.org_id is not None and edge.org_id != org_id:
                continue
            if not include_weak and edge.strength == "weak":
                continue
            adjacency[edge.src].append(edge)
            adjacency[edge.dst].append(edge)
        return adjacency

    def find_paths(
        self,
        *,
        org_id: uuid.UUID,
        sources: list[uuid.UUID],
        targets: list[uuid.UUID],
        max_hops: int,
        rel_types: list[str] | None,
        include_weak: bool,
        exclude_entities: list[uuid.UUID],
        limit: int,
    ) -> tuple[list[list[Edge]], dict[uuid.UUID, Node], bool]:
        self.seen_orgs.append(org_id)
        del exclude_entities
        adjacency = self._adjacency(org_id, include_weak)
        best: dict[uuid.UUID, list[Edge]] = {}
        queue: deque[tuple[uuid.UUID, list[Edge], frozenset[uuid.UUID]]] = deque(
            (source, [], frozenset({source})) for source in sources
        )
        while queue:
            node_id, path, visited = queue.popleft()
            if len(path) >= max_hops:
                continue
            for edge in adjacency.get(node_id, ()):
                if rel_types is not None and edge.rel_type not in rel_types:
                    continue
                other = edge.dst if edge.src == node_id else edge.src
                if other in visited:
                    continue
                new_path = [*path, edge]
                if other not in best:
                    best[other] = new_path
                    queue.append((other, new_path, visited | {other}))
        paths = [best[target] for target in targets if target in best]
        return paths[:limit], self.nodes, False


class FakeCatalog:
    def __init__(self, projects: list[IssuerProject], *, known_roots: set[uuid.UUID] | None = None) -> None:
        self.projects = projects
        self.known_roots = known_roots

    def issuer_projects(self, root_id: uuid.UUID) -> list[IssuerProject]:
        if self.known_roots is not None and root_id not in self.known_roots:
            raise NexusError("ENTITY_NOT_FOUND", f"entity {root_id} not found")
        return list(self.projects)


def _node(name: str, *, kind: str = "company") -> Node:
    return Node(id=uuid.uuid4(), kind=kind, name=name, uscc=None, org_id=None)


def _edge(
    src: uuid.UUID,
    dst: uuid.UUID,
    *,
    strength: str = "strong",
    org_id: uuid.UUID | None = None,
) -> Edge:
    return Edge(
        edge_key=uuid.uuid4().hex,
        src=src,
        dst=dst,
        rel_type="HOLDS",
        strength=strength,
        provider="document",
        props={"ratio": "0.5"},
        org_id=org_id,
    )


def _project(
    issuer: Node,
    org_id: uuid.UUID | None,
    *,
    is_deleted: int = 0,
    project_id: uuid.UUID | None = None,
) -> IssuerProject:
    return IssuerProject(
        project_id=project_id or uuid.uuid4(),
        issuer_id=issuer.id,
        issuer_name=issuer.name,
        issuer_kind=issuer.kind,
        org_id=org_id,
        is_deleted=is_deleted,
    )


def test_shortest_paths_within_hops() -> None:
    """AC1: max_hops=3 keeps the 2-hop issuer, drops the 4-hop ones, truncated=false."""
    org_id = uuid.uuid4()
    root = _node("起点")
    near = _node("近端发行人")
    far_one = _node("远端发行人一")
    far_two = _node("远端发行人二")
    x, a, b, c, d, e, f = (
        _node(name) for name in ("中间一", "中间二", "中间三", "中间四", "中间五", "中间六", "中间七")
    )

    edges = [
        _edge(root.id, x.id),
        _edge(x.id, near.id),
        _edge(root.id, a.id),
        _edge(a.id, b.id),
        _edge(b.id, c.id),
        _edge(c.id, far_one.id),
        _edge(root.id, d.id),
        _edge(d.id, e.id),
        _edge(e.id, f.id),
        _edge(f.id, far_two.id),
    ]
    store = FakeStore([root, near, far_one, far_two, x, a, b, c, d, e, f], edges)
    catalog = FakeCatalog([_project(near, org_id), _project(far_one, org_id), _project(far_two, org_id)])

    result = find_issuers(
        CrossIssuerQuery(entity_id=root.id, max_hops=3),
        org_id=org_id,
        store=store,
        catalog=catalog,
    )

    assert [entry.issuer.id for entry in result.issuers] == [near.id]
    assert result.issuers[0].hops == 2
    assert len(result.issuers[0].path) == 2
    assert result.truncated is False
    assert result.backend.root == "neo4j"


def test_other_org_private_edges_excluded() -> None:
    """AC2: a private edge of another org is invisible (query is executed as this org)."""
    org_a = uuid.uuid4()
    org_b = uuid.uuid4()
    root = _node("公开起点")
    middle = _node("公开中间")
    issuer = _node("发行人")

    store = FakeStore(
        [root, middle, issuer],
        [_edge(root.id, middle.id), _edge(middle.id, issuer.id, org_id=org_a)],
    )

    hidden = find_issuers(
        CrossIssuerQuery(entity_id=root.id, max_hops=3),
        org_id=org_b,
        store=store,
        catalog=FakeCatalog([_project(issuer, org_b)]),
    )
    assert hidden.issuers == []
    assert store.seen_orgs == [org_b]

    visible = find_issuers(
        CrossIssuerQuery(entity_id=root.id, max_hops=3),
        org_id=org_a,
        store=store,
        catalog=FakeCatalog([_project(issuer, org_a)]),
    )
    assert [entry.issuer.id for entry in visible.issuers] == [issuer.id]


def test_soft_deleted_projects_excluded() -> None:
    """AC5 / boundary 15: a soft-deleted project's issuer is not returned."""
    org_id = uuid.uuid4()
    root = _node("起点")
    active = _node("有效项目发行人")
    deleted = _node("已删除项目发行人")
    store = FakeStore(
        [root, active, deleted],
        [_edge(root.id, active.id), _edge(root.id, deleted.id)],
    )
    catalog = FakeCatalog(
        [
            _project(active, org_id),
            _project(deleted, org_id, is_deleted=1),
        ]
    )

    result = find_issuers(
        CrossIssuerQuery(entity_id=root.id, max_hops=2),
        org_id=org_id,
        store=store,
        catalog=catalog,
    )

    assert [entry.issuer.id for entry in result.issuers] == [active.id]
    assert result.truncated is False


def test_pg_snapshot_truncates_to_two_hops() -> None:
    """L3: pg_snapshot caps max_hops at 2 and flags the result as truncated."""
    org_id = uuid.uuid4()
    root = _node("起点")
    two_hop = _node("两跳发行人")
    three_hop = _node("三跳发行人")
    x, a, b = (_node(name) for name in ("中间一", "中间二", "中间三"))
    store = FakeStore(
        [root, two_hop, three_hop, x, a, b],
        [
            _edge(root.id, x.id),
            _edge(x.id, two_hop.id),
            _edge(root.id, a.id),
            _edge(a.id, b.id),
            _edge(b.id, three_hop.id),
        ],
        backend="pg_snapshot",
    )
    catalog = FakeCatalog([_project(two_hop, org_id), _project(three_hop, org_id)])

    result = find_issuers(
        CrossIssuerQuery(entity_id=root.id, max_hops=3),
        org_id=org_id,
        store=store,
        catalog=catalog,
    )

    assert [entry.issuer.id for entry in result.issuers] == [two_hop.id]
    assert result.issuers[0].hops == 2
    assert result.truncated is True
    assert result.backend.root == "pg_snapshot"


def test_root_itself_is_an_issuer_with_zero_hops() -> None:
    """Edge case: root is an issuer -> itself with hops=0 and an empty path."""
    org_id = uuid.uuid4()
    root = _node("发行人自己")
    result = find_issuers(
        CrossIssuerQuery(entity_id=root.id, max_hops=3),
        org_id=org_id,
        store=FakeStore([root], []),
        catalog=FakeCatalog([_project(root, org_id)]),
    )

    assert len(result.issuers) == 1
    assert result.issuers[0].issuer.id == root.id
    assert result.issuers[0].hops == 0
    assert result.issuers[0].path == []
    assert result.truncated is False


def test_weak_edges_are_skipped_by_default() -> None:
    """Edge case: a path containing a weak edge is only followed with include_weak=true."""
    org_id = uuid.uuid4()
    root = _node("起点")
    middle = _node("共同地址")
    issuer = _node("发行人")
    store = FakeStore(
        [root, middle, issuer],
        [_edge(root.id, middle.id, strength="weak"), _edge(middle.id, issuer.id)],
    )
    catalog = FakeCatalog([_project(issuer, org_id)])

    default = find_issuers(
        CrossIssuerQuery(entity_id=root.id, max_hops=2),
        org_id=org_id,
        store=store,
        catalog=catalog,
    )
    assert default.issuers == []

    included = find_issuers(
        CrossIssuerQuery(entity_id=root.id, max_hops=2, include_weak=True),
        org_id=org_id,
        store=store,
        catalog=catalog,
    )
    assert [entry.issuer.id for entry in included.issuers] == [issuer.id]


def _client() -> TestClient:
    app = FastAPI()
    app.include_router(entities.router)
    app.dependency_overrides[internal_principal] = lambda: Principal(
        user_id=None, org_id=uuid.uuid4(), org_code="test", actor="svc:test"
    )
    return TestClient(app)


def test_max_hops_out_of_bounds_is_422() -> None:
    """Edge case: max_hops 0 and 6 are rejected by the contract schema."""
    client = _client()
    entity_id = str(uuid.uuid4())
    for max_hops in (0, 6):
        response = client.post(
            "/internal/graph/cross-issuers",
            json={"entity_id": entity_id, "max_hops": max_hops},
        )
        assert response.status_code == 422, response.text


def test_routes_are_registered_on_the_service_app() -> None:
    paths = set(create_app().openapi()["paths"])
    assert {
        "/internal/graph/entities/search",
        "/internal/graph/cross-issuers",
        "/internal/graph/projects/{project_id}/ubo",
    } <= paths
