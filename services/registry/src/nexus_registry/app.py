"""registry FastAPI app. Routers are registered here (M1 lookup + M2 search/quota)."""

from fastapi import FastAPI

from nexus_common.health import standard_checks
from nexus_common.http import create_service_app
from nexus_registry.routers import lookup, quota, search


def create_app() -> FastAPI:
    return create_service_app(
        "registry",
        readiness_checks=standard_checks(),
        routers=[
            (lookup.router, ""),
            (search.router, ""),
            (quota.router, ""),
        ],
    )


app = create_app()
