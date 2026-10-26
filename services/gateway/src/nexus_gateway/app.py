"""gateway FastAPI app. Planner-owned shell; T59 registers every M2–M4 router and the entry limiter."""

from fastapi import APIRouter, FastAPI

from nexus_common.health import standard_checks
from nexus_common.http import create_service_app
from nexus_gateway.middleware import RateLimitMiddleware, install_rate_limit_handler
from nexus_gateway.routers import (
    bank,
    candidates,
    documents,
    entities,
    exports,
    facts,
    flags,
    graph,
    issuers,
    kyb,
    me,
    org,
    projects,
    qa,
    system,
    templates,
    uploads,
)
from nexus_gateway.routers import (
    eval as eval_router,
)

health_router = APIRouter(tags=["health"])


@health_router.get("/healthz", operation_id="healthz")
def healthz() -> dict[str, str]:
    """contracts/openapi.yaml#/paths/~1healthz under the /api/v1 server (the root /healthz is for compose)."""
    return {"status": "ok", "service": "gateway"}


# ``crossIssuerLookup`` lives on the M1 graph router as a NOT_IMPLEMENTED stub. T59 owns the M2–M4
# implementation in ``routers.entities``; drop the stub so the contract operation is served exactly once.
graph.router.routes = [
    route for route in graph.router.routes if getattr(route, "operation_id", None) != "crossIssuerLookup"
]


def create_app() -> FastAPI:
    app = create_service_app(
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
            (entities.router, "/api/v1"),
            (flags.router, "/api/v1"),
            (candidates.router, "/api/v1"),
            (exports.router, "/api/v1"),
            (templates.router, "/api/v1"),
            (uploads.router, "/api/v1"),
            (bank.router, "/api/v1"),
            (qa.router, "/api/v1"),
            (kyb.router, "/api/v1"),
            (org.router, "/api/v1"),
            (system.router, "/api/v1"),
            (eval_router.router, "/api/v1"),
        ],
    )
    app.add_middleware(RateLimitMiddleware)
    install_rate_limit_handler(app)
    return app


app = create_app()
