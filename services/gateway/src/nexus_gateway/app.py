"""gateway FastAPI app. Planner-owned: register routers here only (already done for M1)."""

from fastapi import APIRouter, FastAPI

from nexus_common.health import standard_checks
from nexus_common.http import create_service_app
from nexus_gateway.routers import candidates, documents, facts, flags, graph, issuers, me, projects

health_router = APIRouter(tags=["health"])


@health_router.get("/healthz", operation_id="healthz")
def healthz() -> dict[str, str]:
    """contracts/openapi.yaml#/paths/~1healthz under the /api/v1 server (the root /healthz is for compose)."""
    return {"status": "ok", "service": "gateway"}


def create_app() -> FastAPI:
    return create_service_app(
        "gateway",
        readiness_checks=standard_checks(),
        routers=[
            (health_router, "/api/v1"),
            (me.router, "/api/v1"),
            (issuers.router, "/api/v1"),
            (projects.router, "/api/v1"),
            (documents.router, "/api/v1"),
            (facts.router, "/api/v1"),
            (graph.router, "/api/v1"),
            (flags.router, "/api/v1"),
            (candidates.router, "/api/v1"),
        ],
    )


app = create_app()
