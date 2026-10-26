"""T51 UBO graph: ratio products, same-person sums, cycle truncation, missing layers."""

from __future__ import annotations

import uuid
from collections import defaultdict
from decimal import Decimal

from nexus_contracts.generated.internal import UboQuery
from nexus_graph.service.types import Edge, Node
from nexus_graph.service.ubo_graph import compute_ubo


class FakeStore:
    """In-memory subgraph around a start node (same visibility rules as the real stores)."""

    backend = "neo4j"

    def __init__(self, nodes: list[Node], edges: list[Edge], *, backend: str = "neo4j") -> None:
        self.nodes = {node.id: node for node in nodes}
        self.edges = list(edges)
        self.backend = backend

    def subgraph(
        self,
        *,
        org_id: uuid.UUID,
        start_ids: list[uuid.UUID],
        depth: int,
        include_weak: bool,
    ) -> tuple[list[Node], list[Edge], bool]:
        adjacency: dict[uuid.UUID, list[Edge]] = defaultdict(list)
        for edge in self.edges:
            if edge.org_id is not None and edge.org_id != org_id:
                continue
            if not include_weak and edge.strength == "weak":
                continue
            adjacency[edge.src].append(edge)
            adjacency[edge.dst].append(edge)

        seen = set(start_ids)
        frontier = set(start_ids)
        kept: dict[str, Edge] = {}
        for _ in range(max(0, depth)):
            next_frontier: set[uuid.UUID] = set()
            for node_id in frontier:
                for edge in adjacency.get(node_id, ()):
                    kept[edge.edge_key] = edge
                    other = edge.dst if edge.src == node_id else edge.src
                    if other not in seen:
                        seen.add(other)
                        next_frontier.add(other)
            if not next_frontier:
                break
            frontier = next_frontier

        nodes = [self.nodes[node_id] for node_id in seen if node_id in self.nodes]
        edges = [edge for edge in kept.values() if edge.src in seen and edge.dst in seen]
        return nodes, edges, False


def _node(name: str, *, kind: str = "company") -> Node:
    return Node(id=uuid.uuid4(), kind=kind, name=name, uscc=None, org_id=None)


def _holds(holder: Node, held: Node, ratio: str, *, provider: str = "document") -> Edge:
    return Edge(
        edge_key=uuid.uuid4().hex,
        src=holder.id,
        dst=held.id,
        rel_type="HOLDS",
        strength="strong",
        provider=provider,
        props={"ratio": ratio},
    )


def _compute(root: Node, nodes: list[Node], edges: list[Edge], **kwargs: object):
    return compute_ubo(
        UboQuery(root_entity_id=root.id),
        org_id=uuid.uuid4(),
        project_id=uuid.uuid4(),
        store=FakeStore(nodes, edges, **kwargs),  # type: ignore[arg-type]
        project_entity_ids={node.id for node in nodes},
    )


def test_ratio_product_and_sum() -> None:
    """B holds 60% of A; C/D hold 50% each of B; C also holds 10% of A directly."""
    a = _node("被穿透公司A")
    b = _node("中间公司B")
    c = _node("自然人C", kind="person")
    d = _node("自然人D", kind="person")
    edges = [
        _holds(b, a, "0.6"),
        _holds(c, b, "0.5"),
        _holds(d, b, "0.5"),
        _holds(c, a, "0.1"),
    ]

    result = _compute(a, [a, b, c, d], edges)

    ratios = {owner.person_entity_id: Decimal(owner.ratio) for owner in result.owners}
    assert ratios == {c.id: Decimal("0.4"), d.id: Decimal("0.3")}
    assert result.incomplete is False
    assert result.cycles_truncated is False
    assert result.layers == {"document": 4}
    assert all(owner.path for owner in result.owners)


def test_cycle_truncated() -> None:
    """AC3: A<->B cycle is cut; the external person C still owns 30% and is not inflated."""
    a = _node("公司A")
    b = _node("公司B")
    c = _node("外部自然人C", kind="person")
    edges = [
        _holds(b, a, "0.4"),
        _holds(a, b, "0.6"),
        _holds(c, a, "0.3"),
    ]

    result = _compute(a, [a, b, c], edges)

    assert result.cycles_truncated is True
    assert [owner.person_entity_id for owner in result.owners] == [c.id]
    assert Decimal(result.owners[0].ratio) == Decimal("0.3")
    assert result.incomplete is False


def test_missing_layer_incomplete() -> None:
    """AC4: the second layer is missing -> incomplete=true, first-layer owner C is kept."""
    a = _node("公司A")
    b = _node("中间公司B")
    c = _node("自然人C", kind="person")
    edges = [
        _holds(b, a, "0.6"),
        _holds(c, a, "0.3"),
    ]

    result = _compute(a, [a, b, c], edges)

    assert result.incomplete is True
    assert [owner.person_entity_id for owner in result.owners] == [c.id]
    assert Decimal(result.owners[0].ratio) == Decimal("0.3")
    assert result.cycles_truncated is False


def test_same_person_is_summed_by_entity_not_name() -> None:
    """Two different person entities with the same name are separate beneficial owners."""
    a = _node("公司A")
    first = _node("张伟", kind="person")
    second = _node("张伟", kind="person")
    edges = [_holds(first, a, "0.2"), _holds(second, a, "0.3")]

    result = _compute(a, [a, first, second], edges)

    assert len(result.owners) == 2
    assert {owner.person_entity_id for owner in result.owners} == {first.id, second.id}
