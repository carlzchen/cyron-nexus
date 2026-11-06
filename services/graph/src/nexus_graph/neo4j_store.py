"""Neo4j implementation of the GraphStore (all relationships are `REL` + property `type`)."""

from __future__ import annotations

import json
import threading
import uuid
from collections.abc import Iterable, Mapping, Sequence
from datetime import date
from pathlib import Path
from typing import Any

from loguru import logger
from neo4j import Driver, GraphDatabase

from nexus_common.config import get_settings
from nexus_graph.service.types import PUBLIC_ORG, Edge, Node, org_label, props_json

_LABELS = {
    "company": "Company",
    "person": "Person",
    "trust": "Trust",
    "fund": "Fund",
}

_REPO_ROOT = Path(__file__).resolve().parents[4]


def _scalar_map(props: Mapping[str, Any]) -> dict[str, Any]:
    flat: dict[str, Any] = {}
    for key, value in props.items():
        if value is None:
            continue
        if isinstance(value, str | int | float | bool):
            flat[key] = value
        elif isinstance(value, list) and all(isinstance(item, str | int | float | bool) for item in value):
            flat[key] = value
        else:
            flat[key] = json.dumps(value, ensure_ascii=False, sort_keys=True)
    return flat


def _node_from_props(props: Mapping[str, Any]) -> Node:
    return Node(
        id=uuid.UUID(str(props["id"])),
        kind=str(props.get("kind") or "company"),
        name=str(props.get("name") or ""),
        uscc=props.get("uscc"),
        org_id=None if props.get("org_id") in (None, PUBLIC_ORG) else uuid.UUID(str(props["org_id"])),
        is_issuer=bool(props.get("is_issuer")),
    )


def _edge_from_rel(rel: Any) -> Edge:
    props: dict[str, Any] = {}
    raw = rel.get("props_json")
    if raw:
        try:
            loaded = json.loads(raw)
            if isinstance(loaded, dict):
                props = loaded
        except (TypeError, ValueError):
            props = {}
    as_of_raw = rel.get("as_of")
    as_of: date | None = None
    if as_of_raw:
        try:
            as_of = date.fromisoformat(str(as_of_raw))
        except ValueError:
            as_of = None
    fact_ids = tuple(uuid.UUID(str(fact_id)) for fact_id in (rel.get("fact_ids") or ()) if fact_id)
    org_value = rel.get("org_id")
    org_id = None if org_value in (None, PUBLIC_ORG) else uuid.UUID(str(org_value))
    start = rel.start_node
    end = rel.end_node
    return Edge(
        edge_key=str(rel["edge_key"]),
        src=uuid.UUID(str(start["id"])),
        dst=uuid.UUID(str(end["id"])),
        rel_type=str(rel.get("type") or "CONTROLS"),
        strength=str(rel.get("strength") or "strong"),
        provider=str(rel.get("provider") or "document"),
        props=props,
        fact_ids=fact_ids,
        as_of=as_of,
        org_id=org_id,
    )


class Neo4jStore:
    backend = "neo4j"

    def __init__(self) -> None:
        self._driver: Driver | None = None
        self._lock = threading.Lock()
        self._schema_ready = False

    def close(self) -> None:
        with self._lock:
            driver, self._driver = self._driver, None
            self._schema_ready = False
        if driver is not None:
            driver.close()

    def _driver_instance(self) -> Driver:
        with self._lock:
            if self._driver is None:
                settings = get_settings()
                self._driver = GraphDatabase.driver(
                    settings.neo4j_uri,
                    auth=(settings.neo4j_user, settings.neo4j_password.get_secret_value()),
                )
            return self._driver

    def _ensure_schema(self, session: Any) -> None:
        if self._schema_ready:
            return
        directory = _REPO_ROOT / "db" / "neo4j"
        if directory.is_dir():
            for path in sorted(directory.glob("*.cypher")):
                raw = path.read_text(encoding="utf-8")
                stripped = "\n".join(line.split("//", 1)[0] for line in raw.splitlines())
                for statement in stripped.split(";"):
                    text = statement.strip()
                    if text:
                        session.run(text).consume()
        self._schema_ready = True
        logger.debug("graph: Neo4j constraints ready")

    def upsert_graph(self, nodes: Sequence[Node], edges: Sequence[Edge]) -> None:
        driver = self._driver_instance()
        with driver.session() as session:
            self._ensure_schema(session)
            by_kind: dict[str, list[dict[str, Any]]] = {}
            for node in nodes:
                by_kind.setdefault(node.kind, []).append(
                    {
                        "id": str(node.id),
                        "kind": node.kind,
                        "name": node.name,
                        "uscc": node.uscc,
                        "org_id": node.neo4j_org,
                        "is_issuer": node.is_issuer,
                    }
                )
            for kind, rows in by_kind.items():
                label = _LABELS.get(kind, "Company")
                session.run(
                    f"""
                    UNWIND $nodes AS node
                    MERGE (n:{label} {{id: node.id}})
                    SET n.kind = node.kind,
                        n.name = node.name,
                        n.uscc = node.uscc,
                        n.org_id = node.org_id,
                        n.is_issuer = node.is_issuer
                    """,
                    nodes=rows,
                ).consume()
                issuer_ids = [row["id"] for row in rows if row["is_issuer"]]
                if issuer_ids:
                    session.run(
                        f"""
                        UNWIND $ids AS id
                        MATCH (n:{label} {{id: id}})
                        SET n:Issuer
                        """,
                        ids=issuer_ids,
                    ).consume()

            if edges:
                payload = [
                    {
                        "edge_key": edge.edge_key,
                        "type": edge.rel_type,
                        "strength": edge.strength,
                        "provider": edge.provider,
                        "as_of": edge.as_of.isoformat() if edge.as_of else None,
                        "org_id": org_label(edge.org_id),
                        "fact_ids": [str(fact_id) for fact_id in edge.fact_ids],
                        "props_json": props_json(edge.props),
                        "flat_props": _scalar_map(edge.props),
                        "src": str(edge.src),
                        "dst": str(edge.dst),
                    }
                    for edge in edges
                ]
                session.run(
                    """
                    UNWIND $edges AS edge
                    MATCH (a) WHERE a.id = edge.src
                    MATCH (b) WHERE b.id = edge.dst
                    MERGE (a)-[r:REL {edge_key: edge.edge_key}]->(b)
                    SET r.type = edge.type,
                        r.strength = edge.strength,
                        r.provider = edge.provider,
                        r.as_of = edge.as_of,
                        r.org_id = edge.org_id,
                        r.fact_ids = edge.fact_ids,
                        r.props_json = edge.props_json
                    SET r += edge.flat_props
                    """,
                    edges=payload,
                ).consume()

    def delete_edges(self, edge_keys: Sequence[str]) -> None:
        """Remove retired snapshot edges so Neo4j never serves edges PG has soft-deleted."""
        keys = list(dict.fromkeys(edge_keys))
        if not keys:
            return
        with self._driver_instance().session() as session:
            session.run(
                """
                UNWIND $keys AS key
                MATCH ()-[r:REL {edge_key: key}]-()
                DELETE r
                """,
                keys=keys,
            ).consume()

    def subgraph(
        self,
        *,
        org_id: uuid.UUID,
        start_ids: Iterable[uuid.UUID],
        depth: int,
        include_weak: bool,
        node_limit: int = 500,
    ) -> tuple[list[Node], list[Edge], bool]:
        ids = [str(value) for value in dict.fromkeys(start_ids)]
        if not ids:
            return [], [], False
        org = str(org_id)
        filters = """
            all(n IN nodes(p) WHERE n.org_id IN ['public', $org])
            AND all(r IN relationships(p) WHERE r.org_id IN ['public', $org]
                    AND ($include_weak OR r.strength = 'strong'))
        """
        nodes: dict[uuid.UUID, Node] = {}
        edges: dict[str, Edge] = {}
        with self._driver_instance().session() as session:
            if depth <= 0:
                records = session.run(
                    """
                    MATCH (s) WHERE s.id IN $ids AND s.org_id IN ['public', $org]
                    RETURN s
                    """,
                    ids=ids,
                    org=org,
                )
                for record in records:
                    node = _node_from_props(record["s"])
                    nodes[node.id] = node
                return list(nodes.values()), [], False

            records = session.run(
                f"""
                MATCH (s) WHERE s.id IN $ids AND s.org_id IN ['public', $org]
                MATCH p = (s)-[:REL*1..{int(depth)}]-(m)
                WHERE {filters}
                RETURN p
                LIMIT $row_limit
                """,
                ids=ids,
                org=org,
                include_weak=include_weak,
                row_limit=node_limit * 20,
            )
            for record in records:
                path = record["p"]
                for raw_node in path.nodes:
                    node = _node_from_props(raw_node)
                    nodes[node.id] = node
                for rel in path.relationships:
                    edge = _edge_from_rel(rel)
                    edges[edge.edge_key] = edge
        # Start entities with no qualifying path are absent from `nodes`; they are not part of the
        # subgraph, and looking them up would raise and push every read onto the PG fallback.
        ordered_ids = [
            node_id for node_id in dict.fromkeys(uuid.UUID(value) for value in ids) if node_id in nodes
        ]
        ordered_ids.extend(sorted((node_id for node_id in nodes if node_id not in ordered_ids), key=str))
        truncated = len(ordered_ids) > node_limit
        kept = set(ordered_ids[:node_limit])
        kept_nodes = [nodes[node_id] for node_id in ordered_ids if node_id in kept]
        kept_edges = [edge for edge in edges.values() if edge.src in kept and edge.dst in kept]
        return kept_nodes, sorted(kept_edges, key=lambda edge: edge.edge_key), truncated

    def find_paths(
        self,
        *,
        org_id: uuid.UUID,
        sources: Sequence[uuid.UUID],
        targets: Sequence[uuid.UUID],
        max_hops: int,
        rel_types: Sequence[str] | None,
        include_weak: bool,
        exclude_entities: Sequence[uuid.UUID],
        limit: int,
    ) -> tuple[list[list[Edge]], dict[uuid.UUID, Node], bool]:
        org = str(org_id)
        source_ids = [str(value) for value in sources]
        target_ids = [str(value) for value in targets]
        exclude_ids = [str(value) for value in exclude_entities]
        params: dict[str, Any] = {
            "sources": source_ids,
            "targets": target_ids,
            "org": org,
            "include_weak": include_weak,
            "rel_types": list(rel_types) if rel_types else None,
            "exclude": exclude_ids,
            "limit": limit + 1,
        }
        query = f"""
            MATCH (s), (t)
            WHERE s.id IN $sources AND t.id IN $targets
              AND s.org_id IN ['public', $org] AND t.org_id IN ['public', $org]
            MATCH p = (s)-[:REL*1..{int(max_hops)}]-(t)
            WHERE all(n IN nodes(p) WHERE n.org_id IN ['public', $org])
              AND all(r IN relationships(p) WHERE r.org_id IN ['public', $org]
                      AND ($include_weak OR r.strength = 'strong')
                      AND ($rel_types IS NULL OR r.type IN $rel_types))
              AND all(n IN nodes(p) WHERE NOT (n.id IN $exclude AND n <> s AND n <> t))
            RETURN p
            ORDER BY length(p)
            LIMIT $limit
        """
        paths: list[list[Edge]] = []
        nodes: dict[uuid.UUID, Node] = {}
        with self._driver_instance().session() as session:
            for record in session.run(query, **params):
                path = record["p"]
                for raw_node in path.nodes:
                    node = _node_from_props(raw_node)
                    nodes[node.id] = node
                paths.append([_edge_from_rel(rel) for rel in path.relationships])
        truncated = len(paths) > limit
        return paths[:limit], nodes, truncated

    def neighbors(
        self,
        *,
        org_id: uuid.UUID,
        entity_ids: Sequence[uuid.UUID],
        rel_types: Sequence[str] | None,
        include_weak: bool,
    ) -> tuple[list[Node], list[Edge]]:
        org = str(org_id)
        ids = [str(value) for value in entity_ids]
        nodes: dict[uuid.UUID, Node] = {}
        edges: dict[str, Edge] = {}
        with self._driver_instance().session() as session:
            records = session.run(
                """
                MATCH (n)-[r:REL]-(m)
                WHERE n.id IN $ids
                  AND n.org_id IN ['public', $org] AND m.org_id IN ['public', $org]
                  AND r.org_id IN ['public', $org]
                  AND ($include_weak OR r.strength = 'strong')
                  AND ($rel_types IS NULL OR r.type IN $rel_types)
                RETURN r
                """,
                ids=ids,
                org=org,
                include_weak=include_weak,
                rel_types=list(rel_types) if rel_types else None,
            )
            for record in records:
                rel = record["r"]
                edge = _edge_from_rel(rel)
                edges[edge.edge_key] = edge
                for raw_node in (rel.start_node, rel.end_node):
                    node = _node_from_props(raw_node)
                    nodes[node.id] = node
            isolated = session.run(
                """
                MATCH (n) WHERE n.id IN $ids AND n.org_id IN ['public', $org]
                RETURN n
                """,
                ids=ids,
                org=org,
            )
            for record in isolated:
                node = _node_from_props(record["n"])
                nodes[node.id] = node
        return list(nodes.values()), sorted(edges.values(), key=lambda edge: edge.edge_key)

    def get_edge(self, *, org_id: uuid.UUID, edge_key: str) -> Edge | None:
        with self._driver_instance().session() as session:
            record = session.run(
                """
                MATCH ()-[r:REL {edge_key: $edge_key}]-()
                WHERE r.org_id IN ['public', $org]
                RETURN r
                LIMIT 1
                """,
                edge_key=edge_key,
                org=str(org_id),
            ).single()
            if record is None:
                return None
            return _edge_from_rel(record["r"])


_store: Neo4jStore | None = None
_store_lock = threading.Lock()


def get_neo4j_store() -> Neo4jStore:
    global _store
    with _store_lock:
        if _store is None:
            _store = Neo4jStore()
        return _store


def reset_neo4j_store() -> None:
    global _store
    with _store_lock:
        store, _store = _store, None
    if store is not None:
        store.close()
