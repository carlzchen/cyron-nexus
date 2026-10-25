"""Graph service data access."""

from nexus_graph.repo.graph import (
    EntityRepo,
    FactRepo,
    GraphEdgeRepo,
    ProjectRepo,
    active_project_facts,
    edge_by_key,
    entities_by_ids,
    get_project,
    project_documents,
    project_entity_ids,
    project_facts,
    project_linked_edges,
    registry_facts_for_entities,
    resolve_entity,
    upsert_edge,
    visible_edges,
)

__all__ = [
    "EntityRepo",
    "FactRepo",
    "GraphEdgeRepo",
    "ProjectRepo",
    "active_project_facts",
    "edge_by_key",
    "entities_by_ids",
    "get_project",
    "project_documents",
    "project_entity_ids",
    "project_facts",
    "project_linked_edges",
    "registry_facts_for_entities",
    "resolve_entity",
    "upsert_edge",
    "visible_edges",
]
