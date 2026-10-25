"""``GraphPort`` over the graph service's internal HTTP API (contracts/internal.yaml).

The engine builds ``PathQuery`` / ``NeighborQuery`` objects with the ``NO_PROJECT_ID`` placeholder
(``nexus_rules.service.sets``): the engine is project-agnostic, the adapter binds the real project
id before the call. Every response is validated against the contract models, and the reported
``backend`` is remembered so ``rule_runs.graph_backend`` can record a Neo4j → PG fallback.
"""

from __future__ import annotations

from uuid import UUID

import httpx

from nexus_common import degrade
from nexus_contracts.generated.internal import (
    GraphBackend,
    NeighborQuery,
    NeighborResult,
    PathQuery,
    PathQueryResult,
)

PATHS_PATH = "/internal/graph/paths"
NEIGHBORS_PATH = "/internal/graph/neighbors"

#: L3 降级（spec 17.3）：图谱查询改用 Postgres 边表。
PG_SNAPSHOT_LEVEL = 3


class HttpGraphPort:
    """``GraphPort`` implementation backed by ``nexus_common.http.client("graph")``."""

    def __init__(self, project_id: UUID, http: httpx.Client) -> None:
        self._project_id = project_id
        self._http = http
        self._backend: GraphBackend = GraphBackend.model_validate("neo4j")
        self._noted_degrade = False

    @property
    def backend(self) -> GraphBackend:
        """Backend reported by the most recent call (``neo4j`` until one is made)."""
        return self._backend

    def find_paths(self, query: PathQuery) -> PathQueryResult:
        payload = query.model_dump(mode="json")
        payload["project_id"] = str(self._project_id)
        response = self._http.post(PATHS_PATH, json=payload)
        response.raise_for_status()
        result = PathQueryResult.model_validate(response.json())
        self._observe(result.backend)
        return result

    def neighbors(self, query: NeighborQuery) -> NeighborResult:
        payload = query.model_dump(mode="json")
        payload["project_id"] = str(self._project_id)
        response = self._http.post(NEIGHBORS_PATH, json=payload)
        response.raise_for_status()
        result = NeighborResult.model_validate(response.json())
        self._observe(result.backend)
        return result

    def _observe(self, backend: GraphBackend) -> None:
        self._backend = backend
        if backend.root == "pg_snapshot" and not self._noted_degrade:
            self._noted_degrade = True
            degrade.note(PG_SNAPSHOT_LEVEL, "graph: neo4j unavailable, using pg_snapshot")


__all__ = ["HttpGraphPort"]
