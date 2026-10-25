"""ingest FastAPI app. Planner-owned: register routers here only (already done for M1)."""

from fastapi import FastAPI

from nexus_common.health import standard_checks
from nexus_common.http import create_service_app
from nexus_ingest.routers import issuers


def create_app() -> FastAPI:
    return create_service_app(
        "ingest",
        readiness_checks=standard_checks(),
        routers=[(issuers.router, "")],
    )


app = create_app()
