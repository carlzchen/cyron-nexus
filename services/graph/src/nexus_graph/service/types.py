"""Small value objects shared by the graph stores and the service layer.

The public API shapes come from `nexus_contracts.generated.internal`; these dataclasses only
carry the information the two stores (Neo4j and the Postgres snapshot) need to exchange.
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from datetime import date
from typing import Any, Protocol
from uuid import UUID

from nexus_contracts.generated.internal import GraphEdge, GraphNode, PathStep

PUBLIC_ORG = "public"

WEAK_REL_TYPES = frozenset({"SAME_ADDRESS", "SAME_CONTACT", "POSSIBLY_SAME_PERSON", "POSSIBLY_SAME_COMPANY"})

REL_TYPES = frozenset(
    {
        "HOLDS",
        "DIRECTOR_OF",
        "SUPERVISOR_OF",
        "EXECUTIVE_OF",
        "LEGAL_REP_OF",
        "CUSTOMER_OF",
        "SUPPLIER_OF",
        "ACTS_IN_CONCERT",
        "VOTING_PROXY",
        "FAMILY_OF",
        "CONTROLS",
        "SAME_ADDRESS",
        "SAME_CONTACT",
        "POSSIBLY_SAME_PERSON",
        "POSSIBLY_SAME_COMPANY",
        "SAME_PERSON",
        "SAME_COMPANY",
    }
)


def org_label(org_id: UUID | None) -> str:
    return PUBLIC_ORG if org_id is None else str(org_id)


def strength_for(rel_type: str) -> str:
    return "weak" if rel_type in WEAK_REL_TYPES else "strong"


def edge_key(org_id: UUID | None, src: UUID, dst: UUID, rel_type: str, discriminator: str = "") -> str:
    """sha256(`<org|public>|src|dst|rel_type|discriminator`) (plan.md T18)."""
    material = "|".join((org_label(org_id), str(src), str(dst), rel_type, discriminator))
    return hashlib.sha256(material.encode("utf-8")).hexdigest()


def json_default(value: Any) -> Any:
    if isinstance(value, UUID):
        return str(value)
    if isinstance(value, date):
        return value.isoformat()
    raise TypeError(f"not JSON serialisable: {type(value).__name__}")


def props_json(props: dict[str, Any]) -> str:
    return json.dumps(props, ensure_ascii=False, sort_keys=True, default=json_default)


@dataclass(frozen=True)
class Node:
    id: UUID
    kind: str
    name: str
    uscc: str | None
    org_id: UUID | None
    is_issuer: bool = False

    @property
    def is_private(self) -> bool:
        return self.org_id is not None

    @property
    def neo4j_org(self) -> str:
        return org_label(self.org_id)


@dataclass(frozen=True)
class Edge:
    edge_key: str
    src: UUID
    dst: UUID
    rel_type: str
    strength: str
    provider: str
    props: dict[str, Any]
    fact_ids: tuple[UUID, ...] = ()
    as_of: date | None = None
    org_id: UUID | None = None


class GraphStore(Protocol):
    """The two interchangeable stores (Neo4j primary, PG snapshot for L3)."""

    backend: str

    def upsert_graph(self, nodes: Sequence[Node], edges: Sequence[Edge]) -> None: ...

    def subgraph(
        self,
        *,
        org_id: UUID,
        start_ids: Iterable[UUID],
        depth: int,
        include_weak: bool,
    ) -> tuple[list[Node], list[Edge], bool]: ...

    def find_paths(
        self,
        *,
        org_id: UUID,
        sources: Sequence[UUID],
        targets: Sequence[UUID],
        max_hops: int,
        rel_types: Sequence[str] | None,
        include_weak: bool,
        exclude_entities: Sequence[UUID],
        limit: int,
    ) -> tuple[list[list[Edge]], dict[UUID, Node], bool]: ...

    def neighbors(
        self,
        *,
        org_id: UUID,
        entity_ids: Sequence[UUID],
        rel_types: Sequence[str] | None,
        include_weak: bool,
    ) -> tuple[list[Node], list[Edge]]: ...

    def get_edge(self, *, org_id: UUID, edge_key: str) -> Edge | None: ...


def to_graph_node(node: Node) -> GraphNode:
    return GraphNode.model_validate(
        {
            "id": node.id,
            "kind": node.kind,
            "name": node.name,
            "uscc": node.uscc,
            "is_issuer": node.is_issuer,
            "is_private": node.is_private,
        }
    )


def to_graph_edge(edge: Edge) -> GraphEdge:
    return GraphEdge.model_validate(
        {
            "edge_key": edge.edge_key,
            "rel_type": edge.rel_type,
            "src": edge.src,
            "dst": edge.dst,
            "strength": edge.strength,
            "provider": edge.provider,
            "as_of": edge.as_of,
            "props": edge.props,
        }
    )


def to_path_step(edge: Edge, nodes: dict[UUID, Node]) -> PathStep:
    src = nodes[edge.src]
    dst = nodes[edge.dst]
    return PathStep.model_validate(
        {
            "edge_key": edge.edge_key,
            "rel_type": edge.rel_type,
            "src": edge.src,
            "dst": edge.dst,
            "src_ref": {
                "id": src.id,
                "kind": src.kind,
                "name": src.name,
                "uscc": src.uscc,
            },
            "dst_ref": {
                "id": dst.id,
                "kind": dst.kind,
                "name": dst.name,
                "uscc": dst.uscc,
            },
            "provider": edge.provider,
            "fact_ids": list(edge.fact_ids),
            "props": edge.props,
        }
    )
