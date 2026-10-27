"""graph.build_project: turn a project's facts + registry facts into nodes and edges.

The PG snapshot is always written first (idempotent upsert by edge_key); Neo4j is updated as a
second, best-effort step.  A Neo4j failure records degradation L3 and returns
``neo4j_written=false`` instead of failing the task (contracts/tasks.yaml).
"""

from __future__ import annotations

import uuid
from collections.abc import Iterable, Mapping, Sequence
from datetime import date
from typing import Any

from loguru import logger
from sqlalchemy.orm import Session

from nexus_common import degrade
from nexus_common.db import session_scope
from nexus_common.errors import NexusError
from nexus_common.models import Entity, Fact, Project, RegistryFact
from nexus_graph import repo
from nexus_graph.neo4j_store import get_neo4j_store
from nexus_graph.service.runtime import FALLBACK, call_neo4j
from nexus_graph.service.types import Edge, Node, edge_key, strength_for

TASK_VERSION = 1


def _value(value: Any) -> Any:
    """Unwrap the contract's {value, ...} decimal wrappers into a plain decimal string."""
    if isinstance(value, Mapping):
        return value.get("value")
    return value


def _as_decimal(value: Any) -> str | None:
    raw = _value(value)
    if raw is None:
        return None
    return str(raw)


def _as_date(value: Any) -> date | None:
    if value is None:
        return None
    if isinstance(value, date):
        return value
    try:
        return date.fromisoformat(str(value))
    except ValueError:
        return None


def _money_props(prefix: str, money: Any) -> dict[str, Any]:
    if not isinstance(money, Mapping):
        return {}
    result: dict[str, Any] = {}
    value = _value(money)
    if value is not None:
        result[prefix] = str(value)
    if money.get("currency") is not None:
        result[f"{prefix}_currency"] = money["currency"]
    return result


def _ratio(value: Any) -> str | None:
    return _as_decimal(value)


def _fact_scope(fact: Fact, entities: Mapping[uuid.UUID, Entity]) -> uuid.UUID | None:
    """Public facts with public entities stay public; anything private is org-scoped."""
    if fact.org_id is not None:
        return fact.org_id
    for entity_id in (fact.subject_entity_id, fact.object_entity_id):
        entity = entities.get(entity_id) if entity_id is not None else None
        if entity is not None and entity.org_id is not None:
            return entity.org_id
    return None


def _make_edge(
    *,
    scope: uuid.UUID | None,
    src: uuid.UUID,
    dst: uuid.UUID,
    rel_type: str,
    provider: str,
    props: dict[str, Any],
    fact_id: uuid.UUID | None = None,
    as_of: date | None = None,
    discriminator: str = "",
) -> Edge:
    return Edge(
        edge_key=edge_key(scope, src, dst, rel_type, discriminator),
        src=src,
        dst=dst,
        rel_type=rel_type,
        strength=strength_for(rel_type),
        provider=provider,
        props=props,
        fact_ids=(fact_id,) if fact_id is not None else (),
        as_of=as_of,
        org_id=scope,
    )


def _officer_relations(payload: Mapping[str, Any]) -> set[str]:
    positions = payload.get("positions") or ()
    position_text = str(payload.get("position_text") or "")
    relations: set[str] = set()
    if any(pos in {"chairman", "director", "independent_director"} for pos in positions):
        relations.add("DIRECTOR_OF")
    if "supervisor" in positions:
        relations.add("SUPERVISOR_OF")
    if any(pos in {"ceo", "cfo", "secretary", "core_technical", "other_officer"} for pos in positions):
        relations.add("EXECUTIVE_OF")
    if "法定代表人" in position_text or "法人代表" in position_text:
        relations.add("LEGAL_REP_OF")
    return relations or {"DIRECTOR_OF"}


def _relations_from_fact(
    fact: Fact,
    *,
    project: Project,
    entities: Mapping[uuid.UUID, Entity],
) -> list[tuple[uuid.UUID, uuid.UUID, str, dict[str, Any], date | None, str]]:
    """Return (src, dst, rel_type, props, as_of, discriminator) for one fact."""
    payload: Mapping[str, Any] = fact.payload or {}
    subject = fact.subject_entity_id
    obj = fact.object_entity_id
    issuer = project.issuer_entity_id
    kind = fact.kind
    out: list[tuple[uuid.UUID, uuid.UUID, str, dict[str, Any], date | None, str]] = []
    if subject is None:
        return out

    if kind == "shareholder" and obj is not None:
        as_of = _as_date(payload.get("as_of"))
        props: dict[str, Any] = {"direct": bool(payload.get("is_direct"))}
        ratio = _ratio(payload.get("ratio"))
        if ratio is not None:
            props["ratio"] = ratio
        if payload.get("shares") is not None:
            props["shares"] = str(payload["shares"])
        if as_of is not None:
            props["as_of"] = as_of.isoformat()
        out.append((subject, obj, "HOLDS", props, as_of, as_of.isoformat() if as_of else ""))
    elif kind == "officer" and obj is not None:
        props = {
            "positions": list(payload.get("positions") or ()),
            "position_text": payload.get("position_text"),
        }
        if payload.get("term_start") is not None:
            props["term_start"] = payload.get("term_start")
        if payload.get("term_end") is not None:
            props["term_end"] = payload.get("term_end")
        for rel_type in sorted(_officer_relations(payload)):
            out.append((subject, obj, rel_type, dict(props), None, ""))
    elif kind == "subsidiary" and obj is not None:
        ratio = _ratio(payload.get("ratio"))
        relation = str(payload.get("relation") or "")
        props = {"relation": relation}
        if ratio is not None:
            props["ratio"] = ratio
        if ratio is not None:
            out.append((subject, obj, "HOLDS", props, None, ""))
        if relation in {"wholly_owned", "controlled", "joint_venture"}:
            out.append((subject, obj, "CONTROLS", {"relation": relation}, None, ""))
    elif kind == "disclosed_related_party" and issuer is not None:
        category = str(payload.get("relation_category") or "")
        rel_type = {
            "controlling_shareholder": "HOLDS",
            "actual_controller": "CONTROLS",
            "shareholder_5pct": "HOLDS",
            "director_supervisor_officer": "DIRECTOR_OF",
            "family_member": "FAMILY_OF",
            "controlled_by_related": "CONTROLS",
        }.get(category, "CONTROLS")
        props = {"relation_category": category, "relation_text": payload.get("relation_text")}
        out.append((subject, issuer, rel_type, props, None, ""))
    elif kind in {"top_customer", "top_supplier"} and issuer is not None:
        rel_type = "CUSTOMER_OF" if kind == "top_customer" else "SUPPLIER_OF"
        year = payload.get("year")
        props = {"year": year} if year is not None else {}
        if payload.get("rank") is not None:
            props["rank"] = payload["rank"]
        props.update(_money_props("amount", payload.get("amount")))
        share = _ratio(payload.get("share"))
        if share is not None:
            props["share"] = share
        out.append((issuer, subject, rel_type, props, None, str(year) if year is not None else ""))
    elif kind == "related_transaction" and issuer is not None:
        transaction_type = str(payload.get("transaction_type") or "")
        txn_rel_type = {"sale": "CUSTOMER_OF", "purchase": "SUPPLIER_OF"}.get(transaction_type)
        if txn_rel_type is not None:
            year = payload.get("year")
            txn_props: dict[str, Any] = {"transaction_type": transaction_type}
            if year is not None:
                txn_props["year"] = year
            txn_props.update(_money_props("amount", payload.get("amount")))
            if payload.get("pricing_basis") is not None:
                txn_props["pricing_basis"] = payload.get("pricing_basis")
            out.append(
                (
                    issuer,
                    subject,
                    txn_rel_type,
                    txn_props,
                    None,
                    str(year) if year is not None else "",
                )
            )
    elif kind == "voting_proxy" and obj is not None:
        props = {"basis_text": payload.get("basis_text")}
        share = _ratio(payload.get("share_ratio"))
        if share is not None:
            props["share_ratio"] = share
        out.append((subject, obj, "VOTING_PROXY", props, None, ""))
    elif kind == "trust_or_platform" and obj is not None:
        ratio = _ratio(payload.get("ratio"))
        props = {"vehicle_type": payload.get("vehicle_type")}
        if ratio is not None:
            props["ratio"] = ratio
        out.append((subject, obj, "HOLDS" if ratio is not None else "CONTROLS", props, None, ""))
    elif kind == "cornerstone_investor" and issuer is not None:
        corner_props: dict[str, Any] = {}
        corner_props.update(_money_props("amount", payload.get("amount")))
        if payload.get("shares") is not None:
            corner_props["shares"] = str(payload["shares"])
        out.append((subject, issuer, "HOLDS", corner_props, None, ""))
    return out


def _edges_from_facts(
    facts: Sequence[Fact],
    *,
    project: Project,
    entities: Mapping[uuid.UUID, Entity],
) -> list[Edge]:
    edges: list[Edge] = []
    for fact in facts:
        scope = _fact_scope(fact, entities)
        for src, dst, rel_type, props, as_of, discriminator in _relations_from_fact(
            fact, project=project, entities=entities
        ):
            if src == dst:
                continue
            if src not in entities or dst not in entities:
                continue
            edges.append(
                _make_edge(
                    scope=scope,
                    src=src,
                    dst=dst,
                    rel_type=rel_type,
                    provider="document",
                    props=props,
                    fact_id=fact.id,
                    as_of=as_of,
                    discriminator=discriminator,
                )
            )
    return edges


def _registry_scope(registry: RegistryFact, entity: Entity, target: Entity) -> uuid.UUID | None:
    for candidate in (registry.org_id, entity.org_id, target.org_id):
        if candidate is not None:
            return candidate
    return None


def _registry_relation(
    registry: RegistryFact, entity: Entity, target: Entity
) -> tuple[str, dict[str, Any]] | None:
    payload: Mapping[str, Any] = registry.payload or {}
    kind = registry.fact_kind
    if kind == "shareholder":
        return "HOLDS", {}
    if kind == "officer":
        text = str(payload.get("position_text") or "")
        if "监事" in text or "supervisor" in text.lower():
            return "SUPERVISOR_OF", {"position_text": text}
        if "法定代表人" in text or "法人代表" in text:
            return "LEGAL_REP_OF", {"position_text": text}
        if any(word in text for word in ("董事", "chairman", "director")):
            return "DIRECTOR_OF", {"position_text": text}
        return "EXECUTIVE_OF", {"position_text": text}
    if kind == "investment":
        return "HOLDS", {}
    if kind == "parent":
        return "CONTROLS", {"relation": payload.get("relation")}
    if kind == "ubo":
        if payload.get("control_type"):
            return "CONTROLS", {"control_type": payload.get("control_type")}
        return "HOLDS", {}
    return None


def _edges_from_registry(
    session: Session,
    registry_facts: Sequence[RegistryFact],
    *,
    project: Project,
    entities: dict[uuid.UUID, Entity],
) -> list[Edge]:
    """Connect registry payload names to existing entities; latest rows win through upsert."""
    edges: list[Edge] = []
    for registry in registry_facts:
        entity = entities.get(registry.entity_id)
        if entity is None:
            continue
        payload: Mapping[str, Any] = registry.payload or {}
        entries: list[tuple[str, str | None, dict[str, Any]]] = []
        if registry.fact_kind == "shareholder":
            for holder in payload.get("holders") or ():
                entries.append(
                    (
                        str(holder.get("holder_name") or ""),
                        holder.get("holder_uscc"),
                        {
                            "ratio": _as_decimal(holder.get("ratio")),
                            "holder_uscc": holder.get("holder_uscc"),
                            "_holder_type": holder.get("holder_type"),
                        },
                    )
                )
        elif registry.fact_kind == "officer":
            for officer in payload.get("officers") or ():
                entries.append(
                    (
                        str(officer.get("person_name") or ""),
                        None,
                        {"position_text": officer.get("position_text")},
                    )
                )
        elif registry.fact_kind == "investment":
            for investee in payload.get("investees") or ():
                entries.append(
                    (
                        str(investee.get("investee_name") or ""),
                        investee.get("investee_uscc"),
                        {
                            "ratio": _as_decimal(investee.get("ratio")),
                            "investee_uscc": investee.get("investee_uscc"),
                        },
                    )
                )
        elif registry.fact_kind == "ubo":
            for owner in payload.get("owners") or ():
                entries.append(
                    (
                        str(owner.get("person_name") or ""),
                        None,
                        {
                            "ratio": _as_decimal(owner.get("ratio")),
                            "control_type": owner.get("control_type"),
                        },
                    )
                )
        elif registry.fact_kind == "parent":
            entries.append(
                (
                    str(payload.get("parent_name") or ""),
                    None,
                    {"relation": payload.get("relation"), "parent_lei": payload.get("parent_lei")},
                )
            )
        elif registry.fact_kind == "basic":
            legal_rep = payload.get("legal_rep")
            if legal_rep:
                entries.append((str(legal_rep), None, {}))

        for name, lookup_uscc, extra in entries:
            if not name:
                continue
            if project.scenario == "kyb" and registry.fact_kind == "shareholder":
                from nexus_graph.service.registry_shareholders import resolve_shareholder

                target = resolve_shareholder(
                    session,
                    project,
                    registry,
                    {
                        "holder_name": name,
                        "holder_uscc": lookup_uscc,
                        "holder_type": extra.pop("_holder_type", None),
                    },
                )
            else:
                extra.pop("_holder_type", None)
                target = repo.resolve_entity(session, name=name, uscc=lookup_uscc)
            if target is None or target.id == entity.id:
                continue
            entities[target.id] = target
            relation = _registry_relation(registry, entity, target)
            if relation is None:
                continue
            rel_type, props = relation
            props = {key: value for key, value in props.items() if value is not None}
            props.update({key: value for key, value in extra.items() if value is not None})
            # Registry payloads attach the other party (holder/officer/parent) to the queried
            # company.  HOLDS/investment/ubo point into the company; other relations point out.
            if registry.fact_kind in {"shareholder", "officer", "ubo"}:
                src, dst = target.id, entity.id
            elif registry.fact_kind == "basic":
                src, dst = target.id, entity.id
            else:
                src, dst = entity.id, target.id
            scope = _registry_scope(registry, entity, target)
            edges.append(
                _make_edge(
                    scope=scope,
                    src=src,
                    dst=dst,
                    rel_type=rel_type,
                    provider=registry.provider,
                    props=props,
                )
            )
    return edges


def _merge_edges(edges: Iterable[Edge]) -> list[Edge]:
    merged: dict[str, Edge] = {}
    for edge in edges:
        existing = merged.get(edge.edge_key)
        if existing is None:
            merged[edge.edge_key] = edge
            continue
        fact_ids = tuple(dict.fromkeys((*existing.fact_ids, *edge.fact_ids)))
        merged[edge.edge_key] = Edge(
            edge_key=existing.edge_key,
            src=existing.src,
            dst=existing.dst,
            rel_type=existing.rel_type,
            strength=existing.strength,
            provider=existing.provider,
            props=existing.props,
            fact_ids=fact_ids,
            as_of=existing.as_of or edge.as_of,
            org_id=existing.org_id,
        )
    return sorted(merged.values(), key=lambda edge: edge.edge_key)


def _nodes_for(
    entities: Mapping[uuid.UUID, Entity], edges: Sequence[Edge], issuer_id: uuid.UUID | None
) -> list[Node]:
    ids = {entity_id for edge in edges for entity_id in (edge.src, edge.dst)}
    ids.update(entities)
    if issuer_id is not None:
        ids.add(issuer_id)
    nodes = [
        Node(
            id=entity.id,
            kind=entity.kind,
            name=entity.name,
            uscc=entity.uscc,
            org_id=entity.org_id,
            is_issuer=entity.id == issuer_id,
        )
        for entity_id in ids
        if (entity := entities.get(entity_id)) is not None
    ]
    return sorted(nodes, key=lambda node: str(node.id))


def _write_pg(
    org_id: uuid.UUID, edges: Sequence[Edge], all_fact_ids: Sequence[uuid.UUID]
) -> tuple[int, list[str]]:
    retired = 0
    retired_keys: list[str] = []
    by_scope: dict[uuid.UUID | None, list[Edge]] = {None: [], org_id: []}
    for edge in edges:
        by_scope.setdefault(edge.org_id, []).append(edge)
    for scope, scope_edges in by_scope.items():
        if scope not in (None, org_id):
            continue
        with session_scope(scope) as session:
            keys = {edge.edge_key for edge in scope_edges}
            for edge in scope_edges:
                repo.upsert_edge(
                    session,
                    edge_key=edge.edge_key,
                    src=edge.src,
                    dst=edge.dst,
                    rel_type=edge.rel_type,
                    strength=edge.strength,
                    props=edge.props,
                    fact_ids=edge.fact_ids,
                    provider=edge.provider,
                    org_id=edge.org_id,
                    as_of=edge.as_of,
                )
            linked = repo.project_linked_edges(session, org_id=scope, fact_ids=all_fact_ids)
            for row in linked:
                if row.edge_key not in keys:
                    repo.GraphEdgeRepo(session).soft_delete(row.id)
                    retired += 1
                    retired_keys.append(row.edge_key)
    return retired, retired_keys


def build_project_graph(
    *,
    org_id: uuid.UUID,
    project_id: uuid.UUID,
    run_no: int,
    trace_id: str,
) -> dict[str, Any]:
    """Implementation behind the Celery task (kept importable for tests and agent wiring)."""
    del run_no, trace_id  # context already bound by the task wrapper
    with session_scope(org_id) as session:
        project = repo.get_project(session, project_id)
        if project is None:
            raise NexusError("PROJECT_NOT_FOUND", f"project {project_id} not found")
        facts = repo.active_project_facts(session, project_id)
        all_fact_ids = [fact.id for fact in repo.project_facts(session, project_id, include_deleted=True)]
        entity_ids: set[uuid.UUID] = set()
        if project.issuer_entity_id is not None:
            entity_ids.add(project.issuer_entity_id)
        for fact in facts:
            if fact.subject_entity_id is not None:
                entity_ids.add(fact.subject_entity_id)
            if fact.object_entity_id is not None:
                entity_ids.add(fact.object_entity_id)
        entities = repo.entities_by_ids(session, entity_ids)
        registry = repo.registry_facts_for_entities(session, entities)
        if project.scenario == "kyb":
            from nexus_graph.service.registry_shareholders import materialize_shareholders

            materialize_shareholders(project, registry)
        edges = _edges_from_facts(facts, project=project, entities=entities)
        initial_ids = set(entities)
        edges.extend(_edges_from_registry(session, registry, project=project, entities=entities))
        if project.scenario == "kyb":
            # Follow already-known company shareholder records up to the same ten-hop
            # limit as UBO traversal; provider queries are handled separately.
            seen = set(initial_ids)
            frontier = {
                entity.id
                for entity in entities.values()
                if entity.kind == "company" and entity.id not in seen
            }
            for _ in range(9):
                frontier -= seen
                if not frontier or len(entities) > 1000:
                    break
                seen.update(frontier)
                nested = [
                    fact
                    for fact in repo.registry_facts_for_entities(session, frontier)
                    if fact.fact_kind == "shareholder"
                ]
                materialize_shareholders(project, nested)
                previous = set(entities)
                edges.extend(_edges_from_registry(session, nested, project=project, entities=entities))
                frontier = {
                    entity.id
                    for entity in entities.values()
                    if entity.kind == "company" and entity.id not in previous
                }
        nodes = _nodes_for(entities, edges, project.issuer_entity_id)
        project_org = project.org_id

    edges = _merge_edges(edges)
    neighbors = [entity_id for edge in edges for entity_id in (edge.src, edge.dst)]
    with session_scope(project_org) as session:
        extra_entities = repo.entities_by_ids(
            session, [entity_id for entity_id in neighbors if entity_id not in entities]
        )
        entities.update(extra_entities)
    nodes = _nodes_for(entities, edges, project.issuer_entity_id)

    retired, retired_keys = _write_pg(project_org, edges, all_fact_ids)

    neo4j_written = False
    store = get_neo4j_store()

    def write_neo4j() -> None:
        store.upsert_graph(nodes, edges)
        if retired_keys:
            store.delete_edges(retired_keys)

    result = call_neo4j(write_neo4j)
    if result is not FALLBACK:
        neo4j_written = True
    else:
        logger.warning("graph: Neo4j write skipped; PG snapshot is authoritative (L3)")
        degrade.note(3, "neo4j unavailable while writing graph")

    return {
        "nodes_upserted": len(nodes),
        "edges_upserted": len(edges),
        "edges_retired": retired,
        "neo4j_written": neo4j_written,
        "pg_written": True,
        "degraded_level": degrade.noted_level(),
    }


__all__ = ["build_project_graph"]
