"""graph FastAPI app. Planner-owned: register routers here only (already done for M1)."""

from fastapi import FastAPI

from nexus_common.health import standard_checks
from nexus_common.http import create_service_app
from nexus_graph.routers import edges, entities, paths, subgraph


def create_app() -> FastAPI:
    return create_service_app(
        "graph",
        readiness_checks=standard_checks(),
        routers=[(subgraph.router, ""), (paths.router, ""), (edges.router, ""), (entities.router, "")],
    )


app = create_app()
